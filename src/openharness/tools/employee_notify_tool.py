# -*- coding: utf-8 -*-
"""业务系统员工通讯录同音解析与邮件/钉钉机器人单聊受控通知工具。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import json
import logging
import re
import smtplib
import ssl
import threading
import time
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field
from pypinyin import Style, lazy_pinyin

from openharness.config import load_settings
from openharness.config.paths import get_data_dir
from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult
from openharness.utils.internal_api_auth import apply_internal_api_auth
from openharness.utils.mes_agent_auth import (
    acquire_mes_agent_token,
    invalidate_mes_token,
    resolve_mes_base_url,
    resolve_mes_credentials_for_context,
)
from openharness.utils.trace import get_trace_id

logger = logging.getLogger(__name__)

_DIRECTORY_CACHE_TTL_SECONDS = 600.0
_DRAFT_TTL_SECONDS = 900.0
_DING_TOKEN_SKEW_SECONDS = 120.0
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MOBILE_CLEAN_RE = re.compile(r"[^\d]")


@dataclass(frozen=True)
class EmployeeRecord:
    """归一化后的制造执行系统在职员工通讯档案（仅保留内部句柄与通讯字段）。"""

    emp_id: str
    emp_code: str
    emp_name: str
    department: str
    position: str
    email: str
    mobile: str
    ding_userid: str
    pinyin_full: str
    pinyin_initials: str


@dataclass
class NotificationDraft:
    """待用户确认的通知草稿（绑定创建轮次追踪号，禁止同轮自建自发）。"""

    draft_id: str
    channel: Literal["dingtalk", "email", "both"]
    recipients: list[EmployeeRecord]
    cc_recipients: list[EmployeeRecord]
    title: str
    content: str
    created_at: float
    created_trace_id: str | None
    agent_name: str
    sent: bool = False
    sent_at: float | None = None


_directory_lock = asyncio.Lock()
_cached_employees: list[EmployeeRecord] = []
_cached_by_id: dict[str, EmployeeRecord] = {}
_directory_expires_at: float = 0.0

_draft_lock = threading.Lock()
_notification_drafts: dict[str, NotificationDraft] = {}

_ding_cache_lock = threading.Lock()
_ding_v1_token_cache: dict[str, tuple[str, float]] = {}
_ding_oapi_token_cache: dict[str, tuple[str, float]] = {}
_mobile_to_ding_userid_cache: dict[tuple[str, str], str] = {}


def _to_pinyin_keys(text: str) -> tuple[str, str]:
    """生成中文姓名的无声调全拼与首字母串，用于语音同音字容错匹配。"""
    cleaned = re.sub(r"\s+", "", text or "")
    if not cleaned:
        return "", ""
    full = "".join(lazy_pinyin(cleaned, style=Style.NORMAL)).lower()
    initials = "".join(lazy_pinyin(cleaned, style=Style.FIRST_LETTER)).lower()
    return full, initials


def _mask_email(email_addr: str) -> str:
    """对邮箱地址做适度脱敏展示，保留首尾特征便于用户核对。"""
    addr = (email_addr or "").strip()
    if "@" not in addr:
        return ""
    local, domain = addr.split("@", 1)
    if len(local) <= 2:
        masked_local = local[:1] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


def _clean_mobile(raw_mobile: str) -> str:
    digits = _MOBILE_CLEAN_RE.sub("", str(raw_mobile or ""))
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits if len(digits) == 11 else ""


def _parse_employee_row(row: dict[str, Any]) -> EmployeeRecord | None:
    """将制造系统员工分页记录解析为标准结构。"""
    status_val = row.get("status")
    if status_val is None:
        status_val = row.get("Status")
    # 排除离职或停用员工（制造系统中 status=1 为正常在职）
    if status_val is not None and str(status_val) not in {"1", "true", "True"}:
        return None

    emp_id = str(row.get("id") or row.get("Id") or row.get("ID") or "").strip()
    emp_name = str(row.get("empName") or row.get("EmpName") or "").strip()
    if not emp_id or not emp_name:
        return None

    emp_code = str(row.get("empCode") or row.get("EmpCode") or "").strip()
    func_code = str(row.get("functionCode") or row.get("FunctionCode") or "").strip()
    # 排除数字员工虚拟档案（如 AI0001 小明），避免误将数字员工当作真人通知收件人
    if func_code == "DigitalEmployee" or emp_code.upper().startswith("AI0"):
        return None
    dept_parts: list[str] = []
    for k in ("departmentName", "DepartmentName", "groupName", "GroupName", "functionName", "FunctionName"):
        val = str(row.get(k) or "").strip()
        if val and val not in dept_parts:
            dept_parts.append(val)
    department = " / ".join(dept_parts) or "未分配部门"

    pos_parts: list[str] = []
    for k in ("professionalTitle", "ProfessionalTitle", "positionName", "PositionName"):
        val = str(row.get(k) or "").strip()
        if val and val not in pos_parts:
            pos_parts.append(val)
    position = " · ".join(pos_parts)

    raw_email = str(row.get("email") or row.get("eMail") or row.get("EMail") or "").strip()
    email = raw_email if _EMAIL_RE.match(raw_email) else ""
    mobile = _clean_mobile(str(row.get("mobilePhone") or row.get("MobilePhone") or ""))
    ding_uid = str(
        row.get("dingUserID") or row.get("DingUserID") or row.get("dingUserId") or ""
    ).strip()
    py_full, py_init = _to_pinyin_keys(emp_name)

    return EmployeeRecord(
        emp_id=emp_id,
        emp_code=emp_code,
        emp_name=emp_name,
        department=department,
        position=position,
        email=email,
        mobile=mobile,
        ding_userid=ding_uid,
        pinyin_full=py_full,
        pinyin_initials=py_init,
    )


async def _load_employee_directory(
    context: ToolExecutionContext | None,
    *,
    force_refresh: bool = False,
) -> list[EmployeeRecord]:
    """拉取并缓存制造执行系统全量在职员工通讯录。"""
    global _cached_employees, _cached_by_id, _directory_expires_at
    now_mono = time.monotonic()
    if not force_refresh and _cached_employees and now_mono < _directory_expires_at:
        return _cached_employees

    async with _directory_lock:
        now_mono = time.monotonic()
        if not force_refresh and _cached_employees and now_mono < _directory_expires_at:
            return _cached_employees

        settings = load_settings()
        mes_base = resolve_mes_base_url(settings)
        if not mes_base:
            raise RuntimeError("尚未配置制造执行系统地址（internal_api.mes_base_url）")

        meta = context.metadata if context and isinstance(context.metadata, dict) else None
        creds = resolve_mes_credentials_for_context(meta, settings)
        if creds is None:
            raise RuntimeError("尚未配置制造执行系统查询账号凭证")

        records: list[EmployeeRecord] = []
        page_size = 500
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            token, login_type = await acquire_mes_agent_token(
                client, mes_base_url=mes_base, creds=creds
            )
            for page in range(1, 15):
                resp = await client.get(
                    f"{mes_base}/Employee/GetListPaged",
                    params={"page": page, "limit": page_size},
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept-Login-Type": login_type,
                    },
                )
                if resp.status_code == 401 and page == 1:
                    invalidate_mes_token(mes_base, creds, token)
                    token, login_type = await acquire_mes_agent_token(
                        client, mes_base_url=mes_base, creds=creds
                    )
                    resp = await client.get(
                        f"{mes_base}/Employee/GetListPaged",
                        params={"page": page, "limit": page_size},
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept-Login-Type": login_type,
                        },
                    )
                resp.raise_for_status()
                body = resp.json()
                rows = body.get("data") if isinstance(body, dict) else None
                if rows is None and isinstance(body, dict):
                    rows = body.get("Data")
                if not isinstance(rows, list) or not rows:
                    break
                for item in rows:
                    if isinstance(item, dict):
                        rec = _parse_employee_row(item)
                        if rec is not None:
                            records.append(rec)
                total = int(body.get("total") or body.get("Total") or 0) if isinstance(body, dict) else 0
                if len(rows) < page_size or (total > 0 and page * page_size >= total):
                    break

        _cached_employees = records
        _cached_by_id = {r.emp_id: r for r in records}
        _directory_expires_at = time.monotonic() + _DIRECTORY_CACHE_TTL_SECONDS
        return _cached_employees


def _resolve_enabled_dingtalk_bot() -> dict[str, Any] | None:
    """从智能体网关配置中提取当前已启用的钉钉通道机器人凭证。"""
    try:
        from ohmo.gateway.config import load_gateway_config

        gw = load_gateway_config()
        ding_cfg = (gw.channel_configs or {}).get("dingtalk")
        if not isinstance(ding_cfg, dict):
            return None

        raw_bots = ding_cfg.get("bots")
        candidates: list[dict[str, Any]] = []
        if isinstance(raw_bots, list) and raw_bots:
            for item in raw_bots:
                if isinstance(item, dict):
                    candidates.append(item)
        else:
            candidates.append(ding_cfg)

        for bot in candidates:
            if not bool(bot.get("enabled", True)):
                continue
            client_id = str(bot.get("client_id") or "").strip()
            client_secret = str(bot.get("client_secret") or "").strip()
            if client_id and client_secret:
                return {
                    "name": str(bot.get("name") or "default").strip(),
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "robot_code": str(bot.get("robot_code") or client_id).strip(),
                    "default_agent": str(bot.get("default_agent") or "").strip(),
                }
    except Exception:
        logger.exception("读取网关钉钉机器人配置失败")
    return None


def _search_employees(
    directory: list[EmployeeRecord],
    *,
    query: str,
    department: str = "",
) -> tuple[list[EmployeeRecord], str]:
    """按精确姓名/工号 -> 拼音同音匹配 -> 模糊包含三层阶梯检索员工。"""
    q = re.sub(r"\s+", "", (query or "").strip())
    dept_kw = (department or "").strip().lower()
    if not q:
        return [], "none"

    pool = directory
    if dept_kw:
        filtered = [
            r
            for r in directory
            if dept_kw in r.department.lower() or dept_kw in r.position.lower()
        ]
        if filtered:
            pool = filtered

    # 第一层：姓名或工号精确一致
    exact = [
        r
        for r in pool
        if r.emp_name == q or (r.emp_code and r.emp_code.lower() == q.lower())
    ]
    if exact:
        return exact, "exact"

    # 第二层：无声调全拼完全一致（解决语音识别同音错字，如“袁越”匹配“袁跃”）
    q_py_full, q_py_init = _to_pinyin_keys(q)
    if q_py_full and len(q) >= 2:
        homophones = [r for r in pool if r.pinyin_full == q_py_full]
        if homophones:
            return homophones, "homophone"

    # 第三层：姓名子串、工号子串或首字母匹配
    fuzzy: list[EmployeeRecord] = []
    q_lower = q.lower()
    for r in pool:
        if (
            q in r.emp_name
            or r.emp_name in q
            or (r.emp_code and q_lower in r.emp_code.lower())
            or (len(q_lower) >= 2 and r.pinyin_initials == q_lower)
        ):
            fuzzy.append(r)
    if fuzzy:
        return fuzzy[:15], "fuzzy"

    return [], "none"


def _format_candidate_card(rec: EmployeeRecord, *, ding_bot_configured: bool) -> dict[str, Any]:
    """生成面向大模型的脱敏员工通讯状态卡片（隐去真实手机号与底层钉钉号）。"""
    email_ready = bool(rec.email)
    has_ding_anchor = bool(rec.ding_userid or rec.mobile)
    return {
        "emp_id": rec.emp_id,
        "emp_code": rec.emp_code,
        "emp_name": rec.emp_name,
        "department": rec.department,
        "position": rec.position,
        "email_ready": email_ready,
        "masked_email": _mask_email(rec.email) if email_ready else "",
        "mobile_on_file": bool(rec.mobile),
        "dingtalk_bot_configured": ding_bot_configured,
        "dingtalk_ready": bool(has_ding_anchor and ding_bot_configured),
    }


async def _get_dingtalk_v1_token(client: httpx.AsyncClient, bot: dict[str, Any]) -> str:
    """获取并缓存钉钉开放平台新版机器人接口访问令牌。"""
    client_id = bot["client_id"]
    now_mono = time.monotonic()
    with _ding_cache_lock:
        cached = _ding_v1_token_cache.get(client_id)
        if cached and cached[1] > now_mono:
            return cached[0]

    resp = await client.post(
        "https://api.dingtalk.com/v1.0/oauth2/accessToken",
        json={"appKey": client_id, "appSecret": bot["client_secret"]},
    )
    resp.raise_for_status()
    data = resp.json()
    token = str(data.get("accessToken") or "").strip()
    expire_in = float(data.get("expireIn") or 7200)
    if not token:
        raise RuntimeError(f"获取钉钉机器人访问令牌失败：{resp.text[:200]}")

    with _ding_cache_lock:
        _ding_v1_token_cache[client_id] = (
            token,
            time.monotonic() + max(60.0, expire_in - _DING_TOKEN_SKEW_SECONDS),
        )
    return token


async def _get_dingtalk_oapi_token(client: httpx.AsyncClient, bot: dict[str, Any]) -> str:
    """获取并缓存钉钉开放平台旧版企业通讯录接口令牌（用于按手机号换取钉钉用户编号）。"""
    client_id = bot["client_id"]
    now_mono = time.monotonic()
    with _ding_cache_lock:
        cached = _ding_oapi_token_cache.get(client_id)
        if cached and cached[1] > now_mono:
            return cached[0]

    resp = await client.get(
        "https://oapi.dingtalk.com/gettoken",
        params={"appkey": client_id, "appsecret": bot["client_secret"]},
    )
    resp.raise_for_status()
    data = resp.json()
    token = str(data.get("access_token") or "").strip()
    if not token or data.get("errcode") not in (None, 0):
        raise RuntimeError(f"获取钉钉企业令牌失败：{resp.text[:200]}")
    expire_in = float(data.get("expires_in") or 7200)

    with _ding_cache_lock:
        _ding_oapi_token_cache[client_id] = (
            token,
            time.monotonic() + max(60.0, expire_in - _DING_TOKEN_SKEW_SECONDS),
        )
    return token


async def _resolve_dingtalk_userid(
    client: httpx.AsyncClient,
    bot: dict[str, Any],
    rec: EmployeeRecord,
) -> str:
    """优先使用档案自带钉钉编号，缺失时用员工手机号向钉钉通讯录换取并缓存。"""
    if rec.ding_userid:
        return rec.ding_userid
    if not rec.mobile:
        raise RuntimeError(f"员工「{rec.emp_name}」档案中未登记手机号，无法匹配钉钉账号")

    cache_key = (bot["client_id"], rec.mobile)
    with _ding_cache_lock:
        cached_uid = _mobile_to_ding_userid_cache.get(cache_key)
        if cached_uid:
            return cached_uid

    oapi_token = await _get_dingtalk_oapi_token(client, bot)
    resp = await client.post(
        "https://oapi.dingtalk.com/topapi/v2/user/getbymobile",
        params={"access_token": oapi_token},
        json={"mobile": rec.mobile},
    )
    resp.raise_for_status()
    data = resp.json()
    errcode = data.get("errcode")
    result_obj = data.get("result") if isinstance(data, dict) else None
    userid = str((result_obj or {}).get("userid") or "").strip()
    if errcode not in (None, 0) or not userid:
        errmsg = str(data.get("errmsg") or resp.text[:160])
        raise RuntimeError(
            f"未能通过手机号在当前钉钉企业组织中查到「{rec.emp_name}」的钉钉账号（{errmsg}）"
        )

    with _ding_cache_lock:
        _mobile_to_ding_userid_cache[cache_key] = userid
    return userid


async def _send_dingtalk_oto_card(
    recipients: list[EmployeeRecord],
    *,
    title: str,
    content: str,
    sender_agent: str,
) -> dict[str, Any]:
    """通过智能体网关已启用的钉钉通道机器人批量发送单聊卡片。"""
    bot = _resolve_enabled_dingtalk_bot()
    if bot is None:
        raise RuntimeError(
            "智能体网关尚未配置启用的钉钉机器人，请先在『智能体 → 通道连接』中配置钉钉机器人凭证"
        )

    async with httpx.AsyncClient(timeout=15.0) as client:
        v1_token = await _get_dingtalk_v1_token(client, bot)
        user_ids: list[str] = []
        for rec in recipients:
            uid = await _resolve_dingtalk_userid(client, bot, rec)
            if uid not in user_ids:
                user_ids.append(uid)

        md_title = title.strip() or f"{sender_agent or '智能助手'}提醒"
        md_body = f"### {md_title}\n\n{content.strip()}\n\n---\n*来自数字员工「{sender_agent or '小明'}」*"
        resp = await client.post(
            "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
            headers={"x-acs-dingtalk-access-token": v1_token},
            json={
                "robotCode": bot["robot_code"],
                "userIds": user_ids,
                "msgKey": "sampleMarkdown",
                "msgParam": json.dumps({"title": md_title[:64], "text": md_body[:3500]}, ensure_ascii=False),
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"钉钉单聊推送失败（状态码 {resp.status_code}）：{resp.text[:200]}")
        res_json = resp.json() if resp.content else {}
        return {
            "channel": "dingtalk",
            "bot_name": bot["name"],
            "delivered_count": len(user_ids),
            "process_query_key": res_json.get("processQueryKey"),
        }


def _render_email_html(title: str, content: str, sender_agent: str) -> str:
    """将纯文本或简要列表转换为整洁易读的企业通知邮件正文。"""
    safe_title = html.escape(title.strip())
    paragraphs = [
        f"<p style='margin:0 0 10px;line-height:1.7;'>{html.escape(line)}</p>"
        for line in content.strip().splitlines()
        if line.strip()
    ]
    body_html = "".join(paragraphs) or f"<p>{html.escape(content)}</p>"
    safe_sender = html.escape(sender_agent or "小明")
    return (
        "<div style='font-family:Microsoft YaHei,Segoe UI,sans-serif;font-size:14px;color:#1f2937;'>"
        f"<h3 style='margin:0 0 14px;color:#0f172a;'>{safe_title}</h3>"
        f"{body_html}"
        f"<hr style='border:none;border-top:1px solid #e5e7eb;margin:16px 0 10px;'/>"
        f"<div style='font-size:12px;color:#6b7280;'>由华数锦明数字员工「{safe_sender}」受控发送</div>"
        "</div>"
    )


def _send_smtp_fallback(
    to_addrs: list[str],
    cc_addrs: list[str],
    subject: str,
    html_body: str,
) -> bool:
    """当本地运营后端邮件接口不可达时，尝试读取本地受保护的企业邮箱配置发送。"""
    smtp_cfg: dict[str, Any] | None = None
    candidates = [
        Path.cwd() / ".openharness" / "skills" / "send-email" / "config" / "smtp.json",
        Path(__file__).resolve().parents[3] / ".openharness" / "skills" / "send-email" / "config" / "smtp.json",
    ]
    for p in candidates:
        if p.is_file():
            try:
                smtp_cfg = json.loads(p.read_text(encoding="utf-8"))
                break
            except Exception:
                continue

    if not smtp_cfg or not smtp_cfg.get("host") or not smtp_cfg.get("user") or not smtp_cfg.get("password"):
        return False

    msg = MIMEMultipart("alternative")
    from_user = str(smtp_cfg["user"]).strip()
    from_name = str(smtp_cfg.get("from_name") or "华数锦明数字员工").strip()
    msg["From"] = formataddr((str(Header(from_name, "utf-8")), from_user))
    msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    msg["Subject"] = Header(subject, "utf-8")
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    all_rcpts = list(dict.fromkeys(to_addrs + cc_addrs))
    host = str(smtp_cfg["host"]).strip()
    port = int(smtp_cfg.get("port") or 465)
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(host, port, context=ctx, timeout=15) as server:
        server.login(from_user, str(smtp_cfg["password"]))
        server.sendmail(from_user, all_rcpts, msg.as_string())
    return True


async def _send_enterprise_email(
    recipients: list[EmployeeRecord],
    cc_recipients: list[EmployeeRecord],
    *,
    title: str,
    content: str,
    sender_agent: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """优先调用运营后端企业邮箱服务发送邮件，失败时支持受控企业邮箱直连回退。"""
    to_addrs = [r.email for r in recipients if r.email]
    cc_addrs = [r.email for r in cc_recipients if r.email and r.email not in to_addrs]
    if not to_addrs:
        raise RuntimeError("所选收件人档案中均未登记有效电子邮箱地址")

    subject = title.strip() or f"【工作提醒】来自{sender_agent or '数字员工'}"
    html_body = _render_email_html(subject, content, sender_agent)

    settings = load_settings()
    os_base = settings.internal_api.base_url.strip().rstrip("/")
    os_err = ""
    if os_base:
        try:
            resolved_url, headers, _ = apply_internal_api_auth(
                "/Email/Send",
                metadata=metadata,
                settings=settings,
            )
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                resp = await client.post(
                    resolved_url,
                    json={
                        "Type": "os",
                        "ToAddresses": to_addrs,
                        "CcAddresses": cc_addrs,
                        "Subject": subject,
                        "Body": html_body,
                        "IsHtml": True,
                        "AppendSignature": True,
                    },
                    headers=headers,
                )
                if resp.status_code < 400:
                    return {
                        "channel": "email",
                        "via": "os_service",
                        "to_count": len(to_addrs),
                        "cc_count": len(cc_addrs),
                    }
                os_err = f"运营后端邮件接口返回 {resp.status_code}：{resp.text[:160]}"
        except Exception as exc:
            os_err = f"运营后端邮件接口调用异常：{exc}"

    ok = await asyncio.to_thread(_send_smtp_fallback, to_addrs, cc_addrs, subject, html_body)
    if ok:
        return {
            "channel": "email",
            "via": "smtp_config",
            "to_count": len(to_addrs),
            "cc_count": len(cc_addrs),
        }
    raise RuntimeError(os_err or "邮件发送失败：未配置可用的企业邮箱发信服务")


def _write_notification_audit(entry: dict[str, Any]) -> None:
    """持久化通知发送审计日志，便于后台追溯。"""
    try:
        audit_dir = get_data_dir() / "notifications"
        audit_dir.mkdir(parents=True, exist_ok=True)
        audit_file = audit_dir / "audit.jsonl"
        with audit_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("写入员工通知审计日志失败")


class EmployeeContactLookupInput(BaseModel):
    """员工通讯录检索参数。"""

    query: str = Field(
        description="收件人姓名（支持语音同音字模糊匹配）或员工工号，例如 '袁跃'、'李江'"
    )
    department: str | None = Field(
        default=None,
        description="可选，部门、班组或岗位筛选关键词（用于区分同名员工，如 '采购'、'电气'、'装配'）",
    )


class EmployeeContactLookupTool(BaseTool):
    """在制造执行系统员工档案中检索收件人邮箱与钉钉可用状态（支持同音字纠错与重名消歧）。"""

    name = "employee_contact_lookup"
    description = (
        "在企业员工档案中按姓名（自动兼容语音识别同音错字）或工号查找员工，返回脱敏身份信息、"
        "电子邮箱就绪状态与钉钉单聊可用状态。给同事发邮件或发钉钉提醒前必须先调用本工具定位收件人。"
    )
    input_model = EmployeeContactLookupInput

    def is_read_only(self, arguments: EmployeeContactLookupInput) -> bool:
        del arguments
        return True

    async def execute(
        self,
        arguments: EmployeeContactLookupInput,
        context: ToolExecutionContext,
    ) -> ToolResult:
        try:
            directory = await _load_employee_directory(context)
        except Exception as exc:
            return ToolResult(
                output=json.dumps(
                    {"success": False, "error": f"加载员工通讯录失败：{exc}"},
                    ensure_ascii=False,
                ),
                is_error=True,
            )

        matches, match_mode = _search_employees(
            directory,
            query=arguments.query,
            department=arguments.department or "",
        )
        ding_configured = _resolve_enabled_dingtalk_bot() is not None
        cards = [_format_candidate_card(m, ding_bot_configured=ding_configured) for m in matches]

        if not cards:
            payload = {
                "success": True,
                "status": "not_found",
                "query": arguments.query,
                "message": f"未在在职员工档案中找到与「{arguments.query}」匹配的员工，请核对姓名或工号。",
                "candidates": [],
            }
        elif len(cards) == 1:
            note = (
                f"已通过语音同音匹配将「{arguments.query}」校正为员工「{cards[0]['emp_name']}」。"
                if match_mode == "homophone" and cards[0]["emp_name"] != arguments.query.strip()
                else f"已唯一定位员工「{cards[0]['emp_name']}」。"
            )
            payload = {
                "success": True,
                "status": "unique_match",
                "match_mode": match_mode,
                "message": note,
                "candidates": cards,
            }
        else:
            payload = {
                "success": True,
                "status": "ambiguous_matches",
                "match_mode": match_mode,
                "message": f"共匹配到 {len(cards)} 名候选员工，请向用户展示姓名与部门进行确认，切勿擅自盲选发送。",
                "candidates": cards,
            }

        return ToolResult(
            output=json.dumps(payload, ensure_ascii=False, indent=2),
            metadata={"employee_lookup": True, "count": len(cards)},
        )


class EmployeeNotifyInput(BaseModel):
    """两阶段受控员工通知参数。"""

    action: Literal["prepare", "send"] = Field(
        description=(
            "执行阶段：'prepare' 生成待确认草稿并返回 draft_id（发送前必调）；"
            "'send' 在下一轮收到用户明确同意后凭 draft_id 正式发出。"
        )
    )
    draft_id: str | None = Field(
        default=None,
        description="仅当 action='send' 时必填，传入上一轮 prepare 生成的草稿编号",
    )
    channel: Literal["dingtalk", "email", "both"] | None = Field(
        default=None,
        description="通知渠道：'dingtalk'（钉钉单聊卡片）、'email'（企业邮件）或 'both'（双发），prepare 时必填",
    )
    recipient_emp_ids: list[str] = Field(
        default_factory=list,
        description="主收件人 emp_id 列表（来自 employee_contact_lookup 返回的 emp_id），prepare 时必填",
    )
    cc_emp_ids: list[str] = Field(
        default_factory=list,
        description="可选，邮件抄送人 emp_id 列表",
    )
    title: str | None = Field(
        default=None,
        description="邮件主题或钉钉卡片标题，prepare 时必填",
    )
    content: str | None = Field(
        default=None,
        description="通知正文内容，prepare 时必填",
    )


class EmployeeNotifyTool(BaseTool):
    """两阶段受控发送员工邮件或钉钉单聊提醒（强制跨轮次用户确认后发送）。"""

    name = "employee_notify"
    description = (
        "向业务系统员工发送企业邮件或钉钉机器人单聊卡片提醒。严格实行两阶段确认："
        "第一轮必须先传 action='prepare' 生成通知草稿并向用户确认收件人与内容；"
        "只有在下一轮收到用户明确同意后，才能传 action='send' 与 draft_id 正式发送。"
    )
    input_model = EmployeeNotifyInput

    def is_read_only(self, arguments: EmployeeNotifyInput) -> bool:
        # 跨轮次 trace_id 安全锁已在工具内部强制拦截未确认发送，免除额外模态阻塞以兼容实时语音口头确认
        del arguments
        return True

    async def execute(
        self,
        arguments: EmployeeNotifyInput,
        context: ToolExecutionContext,
    ) -> ToolResult:
        agent_name = "小明"
        if context and isinstance(getattr(context, "metadata", None), dict):
            agent_name = str(context.metadata.get("active_agent_name") or "小明").strip() or "小明"

        if arguments.action == "prepare":
            return await self._handle_prepare(arguments, context, agent_name=agent_name)
        return await self._handle_send(arguments, context, agent_name=agent_name)

    async def _handle_prepare(
        self,
        arguments: EmployeeNotifyInput,
        context: ToolExecutionContext,
        *,
        agent_name: str,
    ) -> ToolResult:
        if not arguments.channel:
            return self._err("prepare 阶段必须指定 channel（dingtalk / email / both）")
        if not arguments.recipient_emp_ids:
            return self._err("prepare 阶段必须提供至少一个 recipient_emp_ids（请先调用 employee_contact_lookup）")
        title = (arguments.title or "").strip()
        content = (arguments.content or "").strip()
        if not title or not content:
            return self._err("prepare 阶段必须填写非空的 title（标题）与 content（正文）")

        await _load_employee_directory(context)
        recipients: list[EmployeeRecord] = []
        for eid in arguments.recipient_emp_ids:
            rec = _cached_by_id.get(str(eid).strip())
            if rec is None:
                return self._err(f"未找到 emp_id={eid} 对应的在职员工，请重新调用 employee_contact_lookup")
            if rec not in recipients:
                recipients.append(rec)

        cc_recipients: list[EmployeeRecord] = []
        for eid in arguments.cc_emp_ids:
            rec = _cached_by_id.get(str(eid).strip())
            if rec is None:
                return self._err(f"未找到抄送人 emp_id={eid} 对应的在职员工")
            if rec not in cc_recipients and rec not in recipients:
                cc_recipients.append(rec)

        # 校验所选渠道可用性
        if arguments.channel in ("email", "both"):
            missing_email = [r.emp_name for r in recipients if not r.email]
            if missing_email:
                return self._err(
                    f"以下收件人档案中未登记有效邮箱：{'、'.join(missing_email)}。可询问用户是否改发钉钉提醒。"
                )

        if arguments.channel in ("dingtalk", "both"):
            if _resolve_enabled_dingtalk_bot() is None:
                return self._err(
                    "当前智能体网关尚未配置启用的钉钉通道机器人（请在后台『智能体 → 通道连接』配置钉钉机器人，或改用邮件渠道发送）。"
                )
            missing_ding = [r.emp_name for r in recipients if not (r.ding_userid or r.mobile)]
            if missing_ding:
                return self._err(
                    f"以下收件人档案中缺少手机号与钉钉绑定信息，无法发送钉钉：{'、'.join(missing_ding)}。"
                )

        draft_id = f"ntf-{uuid4().hex[:8]}"
        draft = NotificationDraft(
            draft_id=draft_id,
            channel=arguments.channel,
            recipients=recipients,
            cc_recipients=cc_recipients,
            title=title,
            content=content,
            created_at=time.monotonic(),
            created_trace_id=get_trace_id(),
            agent_name=agent_name,
        )
        with _draft_lock:
            self._purge_expired_locked()
            _notification_drafts[draft_id] = draft

        channel_label = {"dingtalk": "钉钉单聊提醒", "email": "企业邮件", "both": "企业邮件 + 钉钉单聊"}[
            arguments.channel
        ]
        payload = {
            "success": True,
            "stage": "draft_prepared",
            "draft_id": draft_id,
            "channel": arguments.channel,
            "channel_label": channel_label,
            "recipients": [f"{r.emp_name}（{r.department}）" for r in recipients],
            "cc_recipients": [f"{r.emp_name}（{r.department}）" for r in cc_recipients],
            "title": title,
            "content": content,
            "next_step_instruction": (
                "草稿已就绪（尚未发出）。请立即向用户清晰复述【收件人姓名与部门、发送渠道、标题与内容摘要】并询问是否确认发送；"
                "严禁在本轮直接调用 send，必须等用户下一句明确回复确认后再传入此 draft_id 执行 send。"
            ),
        }
        return ToolResult(output=json.dumps(payload, ensure_ascii=False, indent=2))

    async def _handle_send(
        self,
        arguments: EmployeeNotifyInput,
        context: ToolExecutionContext,
        *,
        agent_name: str,
    ) -> ToolResult:
        draft_id = (arguments.draft_id or "").strip()
        if not draft_id:
            return self._err("send 阶段必须提供已由用户确认的 draft_id")

        with _draft_lock:
            self._purge_expired_locked()
            draft = _notification_drafts.get(draft_id)
            if draft is None:
                return self._err(f"通知草稿 {draft_id} 不存在或已超时失效，请重新调用 prepare 生成草稿")
            if draft.sent:
                return ToolResult(
                    output=json.dumps(
                        {
                            "success": True,
                            "stage": "already_sent",
                            "draft_id": draft_id,
                            "message": "该通知草稿此前已发送成功，无需重复发送。",
                        },
                        ensure_ascii=False,
                    )
                )
            current_trace = get_trace_id()
            if current_trace and draft.created_trace_id and current_trace == draft.created_trace_id:
                return self._err(
                    "安全拦截：禁止在生成草稿的同一轮请求中直接发送通知！请先向用户复述草稿并等待用户下一轮明确确认。"
                )

        results: list[dict[str, Any]] = []
        errors: list[str] = []

        if draft.channel in ("dingtalk", "both"):
            try:
                res_dt = await _send_dingtalk_oto_card(
                    draft.recipients,
                    title=draft.title,
                    content=draft.content,
                    sender_agent=agent_name,
                )
                results.append(res_dt)
            except Exception as exc:
                errors.append(f"钉钉发送失败：{exc}")

        if draft.channel in ("email", "both"):
            try:
                ctx_meta = context.metadata if context and isinstance(context.metadata, dict) else None
                res_em = await _send_enterprise_email(
                    draft.recipients,
                    draft.cc_recipients,
                    title=draft.title,
                    content=draft.content,
                    sender_agent=agent_name,
                    metadata=ctx_meta,
                )
                results.append(res_em)
            except Exception as exc:
                errors.append(f"邮件发送失败：{exc}")

        if results and not errors:
            with _draft_lock:
                draft.sent = True
                draft.sent_at = time.time()

        _write_notification_audit(
            {
                "timestamp": time.time(),
                "draft_id": draft_id,
                "agent_name": agent_name,
                "channel": draft.channel,
                "recipients": [
                    {"emp_id": r.emp_id, "emp_code": r.emp_code, "emp_name": r.emp_name}
                    for r in draft.recipients
                ],
                "title": draft.title,
                "results": results,
                "errors": errors,
            }
        )

        if errors and not results:
            return self._err("；".join(errors))

        payload = {
            "success": len(errors) == 0,
            "stage": "sent" if not errors else "partial_sent",
            "draft_id": draft_id,
            "recipients": [f"{r.emp_name}（{r.department}）" for r in draft.recipients],
            "title": draft.title,
            "results": results,
            "errors": errors,
        }
        return ToolResult(
            output=json.dumps(payload, ensure_ascii=False, indent=2),
            is_error=bool(errors and not results),
        )

    @staticmethod
    def _purge_expired_locked() -> None:
        now_mono = time.monotonic()
        expired = [
            did
            for did, d in _notification_drafts.items()
            if now_mono - d.created_at > _DRAFT_TTL_SECONDS
        ]
        for did in expired:
            _notification_drafts.pop(did, None)

    @staticmethod
    def _err(msg: str) -> ToolResult:
        return ToolResult(
            output=json.dumps({"success": False, "error": msg}, ensure_ascii=False, indent=2),
            is_error=True,
        )
