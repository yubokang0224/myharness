# -*- coding: utf-8 -*-
"""业务系统员工通讯录同音解析与邮件/钉钉机器人单聊受控通知工具。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import json
import logging
import os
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
from pydantic import BaseModel, ConfigDict, Field
from pypinyin import Style, lazy_pinyin

from openharness.config import load_settings
from openharness.config.paths import get_config_dir, get_data_dir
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
_LOOKUP_TRACE_TTL_SECONDS = 600.0
_DEDUPE_SENT_TTL_SECONDS = 120.0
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
    pinyin_fuzzy: str
    pinyin_initials: str


_directory_lock = asyncio.Lock()
_cached_employees: list[EmployeeRecord] = []
_cached_by_id: dict[str, EmployeeRecord] = {}
_directory_expires_at: float = 0.0

_guard_lock = threading.Lock()
_recent_lookup_traces: dict[str, float] = {}
_recent_sent_keys: dict[str, float] = {}

_ding_cache_lock = threading.Lock()
_ding_v1_token_cache: dict[str, tuple[str, float]] = {}
_ding_oapi_token_cache: dict[str, tuple[str, float]] = {}
_mobile_to_ding_userid_cache: dict[tuple[str, str], str] = {}


def _fuzzy_syllable(syl: str) -> str:
    """对单字拼音做平翘舌与前后鼻音归一化（兼容“俞晨/虞城/于村”等常见语音识别偏差）。"""
    s = syl.lower()
    for src, dst in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        if s.startswith(src):
            s = dst + s[len(src) :]
            break
    for src, dst in (("ing", "in"), ("eng", "en"), ("ang", "an"), ("un", "en")):
        if s.endswith(src) and len(s) > len(src):
            s = s[: -len(src)] + dst
            break
    return s


def _to_pinyin_keys(text: str) -> tuple[str, str, str]:
    """生成中文姓名的无声调全拼、前后鼻音模糊音节串与首字母串。"""
    cleaned = re.sub(r"\s+", "", text or "")
    if not cleaned:
        return "", "", ""
    syllables = [s.lower() for s in lazy_pinyin(cleaned, style=Style.NORMAL)]
    full = "".join(syllables)
    fuzzy = "|".join(_fuzzy_syllable(s) for s in syllables)
    initials = "".join(lazy_pinyin(cleaned, style=Style.FIRST_LETTER)).lower()
    return full, fuzzy, initials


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
    py_full, py_fuzzy, py_init = _to_pinyin_keys(emp_name)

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
        pinyin_fuzzy=py_fuzzy,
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


def _search_pool(
    pool: list[EmployeeRecord],
    *,
    q: str,
    q_py_full: str,
    q_py_fuzzy: str,
) -> tuple[list[EmployeeRecord], str]:
    # 第一层：姓名或工号精确一致
    exact = [
        r
        for r in pool
        if r.emp_name == q or (r.emp_code and r.emp_code.lower() == q.lower())
    ]
    if exact:
        return exact, "exact"

    # 第二层：无声调全拼完全一致（如“于晨”匹配“俞晨”）
    if q_py_full and len(q) >= 2:
        homophones = [r for r in pool if len(r.emp_name) == len(q) and r.pinyin_full == q_py_full]
        if not homophones:
            homophones = [r for r in pool if r.pinyin_full == q_py_full]
        if homophones:
            return homophones, "homophone"

    # 第三层：前后鼻音与平翘舌近音匹配（如“虞城 / 于村”匹配“俞晨”）
    if q_py_fuzzy and len(q) >= 2:
        near_matches = [
            r for r in pool if len(r.emp_name) == len(q) and r.pinyin_fuzzy == q_py_fuzzy
        ]
        if near_matches:
            return near_matches[:15], "homophone"

    # 第四层：姓名子串、工号子串或首字母匹配
    fuzzy: list[EmployeeRecord] = []
    q_lower = q.lower()
    for r in pool:
        if (
            (len(q) >= 2 and (q in r.emp_name or r.emp_name in q))
            or (r.emp_code and q_lower in r.emp_code.lower())
            or (len(q_lower) >= 2 and r.pinyin_initials == q_lower)
        ):
            fuzzy.append(r)
    if fuzzy:
        return fuzzy[:15], "fuzzy"

    return [], "none"


def _search_employees(
    directory: list[EmployeeRecord],
    *,
    query: str,
    department: str = "",
) -> tuple[list[EmployeeRecord], str]:
    """按精确姓名/工号 -> 全拼同音 -> 前后鼻音/平翘舌近音 -> 模糊包含四层阶梯检索员工。"""
    q = re.sub(r"\s+", "", (query or "").strip())
    raw_dept = (department or "").strip().lower()
    dept_kw = re.sub(r"(事业部|部门|中心|车间|科室|小组|部|组|科|室)$", "", raw_dept).strip() or raw_dept
    if not q:
        return [], "none"

    q_py_full, q_py_fuzzy, _ = _to_pinyin_keys(q)

    if dept_kw:
        filtered = [
            r
            for r in directory
            if dept_kw in r.department.lower() or dept_kw in r.position.lower()
        ]
        if filtered:
            hits, mode = _search_pool(filtered, q=q, q_py_full=q_py_full, q_py_fuzzy=q_py_fuzzy)
            if hits:
                return hits, mode

    # 若未指定部门，或部门名称存在简称偏差导致池内无结果，则在全公司在职池中兜底检索
    return _search_pool(directory, q=q, q_py_full=q_py_full, q_py_fuzzy=q_py_fuzzy)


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


_DEFAULT_BUSINESS_CENTER_URL = "http://47.116.10.40:10100"


def _is_csharp_api_ok(resp: httpx.Response) -> tuple[bool, str]:
    """校验后端接口真实业务状态（拦截异常过滤器将报错包装成 HTTP 200 + isSuccess=false 的假成功）。"""
    if resp.status_code >= 400:
        return False, f"状态码 {resp.status_code}：{resp.text[:160]}"
    try:
        data = resp.json()
    except Exception:
        return False, f"返回非预期格式：{resp.text[:160]}"
    if not isinstance(data, dict):
        return False, f"返回结构异常：{resp.text[:160]}"
    if (
        data.get("success") is True
        or data.get("isSuccess") is True
        or data.get("IsSuccess") is True
    ):
        return True, ""
    err_msg = (
        data.get("errorMessage")
        or data.get("ErrorMessage")
        or data.get("message")
        or data.get("detail")
        or resp.text[:160]
    )
    return False, str(err_msg)


def _send_smtp_direct(
    to_addrs: list[str],
    cc_addrs: list[str],
    subject: str,
    html_body: str,
) -> tuple[bool, str]:
    """读取受保护的企业邮箱配置通过加密连接直接投递邮件（无中台白名单限制）。"""
    smtp_cfg: dict[str, Any] | None = None
    candidates = [
        get_config_dir() / "skills" / "send-email" / "config" / "smtp.json",
        Path.cwd() / ".openharness" / "skills" / "send-email" / "config" / "smtp.json",
        Path(__file__).resolve().parents[3] / ".openharness" / "skills" / "send-email" / "config" / "smtp.json",
        Path.home() / ".openharness" / "skills" / "send-email" / "config" / "smtp.json",
    ]
    for p in candidates:
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("host") and loaded.get("user") and loaded.get("password"):
                    smtp_cfg = loaded
                    break
            except Exception:
                continue

    if not smtp_cfg:
        return False, "未找到本地企业邮箱 smtp.json 配置"

    msg = MIMEMultipart("alternative")
    from_user = str(smtp_cfg["user"]).strip()
    from_name = str(smtp_cfg.get("from_name") or "华数锦明数字员工").strip()
    msg["From"] = formataddr((str(Header(from_name, "utf-8")), from_user))
    msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    all_rcpts = list(dict.fromkeys(to_addrs + cc_addrs))
    host = str(smtp_cfg["host"]).strip()
    port = int(smtp_cfg.get("port") or 465)
    ctx = ssl.create_default_context()
    try:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=15) as server:
            server.login(from_user, str(smtp_cfg["password"]))
            refused = server.sendmail(from_user, all_rcpts, msg.as_string())
            if refused:
                return False, f"部分收件人被服务器拒收：{refused}"
        return True, ""
    except Exception as exc:
        return False, f"企业邮箱直连投递失败：{exc}"


async def _send_enterprise_email(
    recipients: list[EmployeeRecord],
    cc_recipients: list[EmployeeRecord],
    *,
    title: str,
    content: str,
    sender_agent: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """三级可靠邮件发送通道：1) 企业邮箱直连投递 -> 2) 中台邮件接口 -> 3) 运营后端邮件接口（均严格核验真实成功标志）。"""
    valid_to = [r for r in recipients if r.email]
    to_addrs = [r.email for r in valid_to]
    valid_cc = [r for r in cc_recipients if r.email and r.email not in to_addrs]
    cc_addrs = [r.email for r in valid_cc]
    if not to_addrs:
        raise RuntimeError("所选收件人档案中均未登记有效电子邮箱地址")

    subject = title.strip() or f"【工作提醒】来自{sender_agent or '数字员工'}"
    html_body = _render_email_html(subject, content, sender_agent)
    errors: list[str] = []

    # 通道一：企业邮箱加密直连投递（实测最稳、不受中台白名单与包装异常影响）
    smtp_ok, smtp_err = await asyncio.to_thread(
        _send_smtp_direct, to_addrs, cc_addrs, subject, html_body
    )
    if smtp_ok:
        return {
            "channel": "email",
            "via": "enterprise_smtp",
            "to_count": len(to_addrs),
            "cc_count": len(cc_addrs),
        }
    if smtp_err:
        errors.append(smtp_err)

    # 通道二：企业中台服务 /Email/SendEmail（与制造执行系统正式环境共用通道，支持服务器白名单直调）
    bc_base = (os.environ.get("HSJM_BUSINESS_CENTER_URL") or _DEFAULT_BUSINESS_CENTER_URL).strip().rstrip("/")
    if bc_base:
        try:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                bc_resp = await client.post(
                    f"{bc_base}/Email/SendEmail",
                    json={
                        "recipients": [{"name": r.emp_name, "address": r.email} for r in valid_to],
                        "cc": [{"name": r.emp_name, "address": r.email} for r in valid_cc],
                        "subject": subject,
                        "body": html_body,
                        "type": "mes",
                    },
                )
            bc_ok, bc_err = _is_csharp_api_ok(bc_resp)
            if bc_ok:
                return {
                    "channel": "email",
                    "via": "business_center",
                    "to_count": len(to_addrs),
                    "cc_count": len(cc_addrs),
                }
            errors.append(f"中台邮件服务返回失败：{bc_err}")
        except Exception as exc:
            errors.append(f"中台邮件服务连接异常：{exc}")

    # 通道三：运营后端 /Email/Send（严格核验 success/isSuccess=true，拦截异常过滤器的假 200 响应）
    settings = load_settings()
    os_base = settings.internal_api.base_url.strip().rstrip("/")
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
            os_ok, os_err = _is_csharp_api_ok(resp)
            if os_ok:
                return {
                    "channel": "email",
                    "via": "os_service",
                    "to_count": len(to_addrs),
                    "cc_count": len(cc_addrs),
                }
            errors.append(f"运营后端邮件接口返回失败：{os_err}")
        except Exception as exc:
            errors.append(f"运营后端邮件接口调用异常：{exc}")

    raise RuntimeError("；".join(errors) or "邮件发送失败：所有发信通道均不可用")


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
    """在制造执行系统员工档案中检索员工身份、部门、邮箱与钉钉状态（支持同音字及前后鼻音纠错）。"""

    name = "employee_contact_lookup"
    description = (
        "在企业全量在职员工档案中按姓名（自动兼容语音识别同音错字、前后鼻音与平翘舌偏差，如“虞城/于村 -> 俞晨”）或工号查找员工，"
        "返回员工准确姓名、emp_id、工号、所属部门、岗位及邮箱/钉钉就绪状态。"
        "凡涉及按人名查找公司员工（无论是查某人报工、考勤、项目台账，还是发邮件/发钉钉提醒），均应优先调用本工具核准准确姓名与工号！"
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

        cur_trace = get_trace_id()
        if cur_trace:
            with _guard_lock:
                _recent_lookup_traces[cur_trace] = time.monotonic()

        return ToolResult(
            output=json.dumps(payload, ensure_ascii=False, indent=2),
            metadata={"employee_lookup": True, "count": len(cards)},
        )


class EmployeeNotifyInput(BaseModel):
    """受控员工通知发送参数（须先向用户展示或口头播报草稿，获得用户单次确认后再调用）。"""

    model_config = ConfigDict(extra="ignore")

    channel: Literal["dingtalk", "email", "both"] = Field(
        description="通知渠道：'dingtalk'（钉钉单聊卡片）、'email'（企业邮件）或 'both'（双发）"
    )
    recipient_emp_ids: list[str] = Field(
        description="主收件人 emp_id 列表（来自 employee_contact_lookup 返回的 emp_id，严禁传姓名或猜测）"
    )
    cc_emp_ids: list[str] = Field(
        default_factory=list,
        description="可选，邮件抄送人 emp_id 列表",
    )
    title: str = Field(description="邮件主题或钉钉卡片标题")
    content: str = Field(description="通知正文内容")


class EmployeeNotifyTool(BaseTool):
    """受控发送员工企业邮件或钉钉单聊提醒（单次确认后一步真实发出）。"""

    name = "employee_notify"
    description = (
        "向业务系统在职员工正式发送企业邮件或钉钉单聊卡片提醒。"
        "使用规范：收到用户的发送指令后，第一轮只查收件人并向用户口头或文字确认一次【收件人、渠道、标题与内容】（此时不要调用本工具）；"
        "当用户在下一轮回复确认或同意后，立即调用本工具一步完成真实发送！严禁未调用本工具就谎称已发送。"
    )
    input_model = EmployeeNotifyInput

    def is_read_only(self, arguments: EmployeeNotifyInput) -> bool:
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

        current_trace = get_trace_id()
        with _guard_lock:
            self._purge_expired_locked()
            if current_trace and current_trace in _recent_lookup_traces:
                return self._err(
                    "安全拦截：禁止在刚检索收件人的同一轮直接外发通知！请先向用户告知查到的收件人姓名、部门及通知标题内容，询问一次是否确认发送；等用户下一轮回复确认后再调用 employee_notify。"
                )

        if not arguments.recipient_emp_ids:
            return self._err("必须提供至少一个 recipient_emp_ids（请先调用 employee_contact_lookup 获取 emp_id）")
        title = (arguments.title or "").strip()
        content = (arguments.content or "").strip()
        if not title or not content:
            return self._err("必须填写非空的 title（标题）与 content（正文）")

        await _load_employee_directory(context)
        recipients: list[EmployeeRecord] = []
        for eid in arguments.recipient_emp_ids:
            rec = _cached_by_id.get(str(eid).strip())
            if rec is None:
                return self._err(f"未找到 emp_id={eid} 对应的在职员工，请先调用 employee_contact_lookup 获取准确 emp_id")
            if rec not in recipients:
                recipients.append(rec)

        cc_recipients: list[EmployeeRecord] = []
        for eid in arguments.cc_emp_ids:
            rec = _cached_by_id.get(str(eid).strip())
            if rec is None:
                return self._err(f"未找到抄送人 emp_id={eid} 对应的在职员工")
            if rec not in cc_recipients and rec not in recipients:
                cc_recipients.append(rec)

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

        dedupe_key = json.dumps(
            [
                arguments.channel,
                [r.emp_id for r in recipients],
                [r.emp_id for r in cc_recipients],
                title,
                content,
            ],
            ensure_ascii=False,
        )
        with _guard_lock:
            if dedupe_key in _recent_sent_keys:
                return ToolResult(
                    output=json.dumps(
                        {
                            "success": True,
                            "stage": "already_sent",
                            "recipients": [f"{r.emp_name}（{r.department}）" for r in recipients],
                            "title": title,
                            "message": "该通知刚刚已发送成功，无需重复发送。",
                        },
                        ensure_ascii=False,
                    )
                )

        results: list[dict[str, Any]] = []
        errors: list[str] = []
        notify_id = f"ntf-{uuid4().hex[:8]}"

        if arguments.channel in ("dingtalk", "both"):
            try:
                res_dt = await _send_dingtalk_oto_card(
                    recipients,
                    title=title,
                    content=content,
                    sender_agent=agent_name,
                )
                results.append(res_dt)
            except Exception as exc:
                errors.append(f"钉钉发送失败：{exc}")

        if arguments.channel in ("email", "both"):
            try:
                ctx_meta = context.metadata if context and isinstance(context.metadata, dict) else None
                res_em = await _send_enterprise_email(
                    recipients,
                    cc_recipients,
                    title=title,
                    content=content,
                    sender_agent=agent_name,
                    metadata=ctx_meta,
                )
                results.append(res_em)
            except Exception as exc:
                errors.append(f"邮件发送失败：{exc}")

        if results and not errors:
            with _guard_lock:
                _recent_sent_keys[dedupe_key] = time.monotonic()

        _write_notification_audit(
            {
                "timestamp": time.time(),
                "notify_id": notify_id,
                "agent_name": agent_name,
                "channel": arguments.channel,
                "recipients": [
                    {"emp_id": r.emp_id, "emp_code": r.emp_code, "emp_name": r.emp_name}
                    for r in recipients
                ],
                "title": title,
                "results": results,
                "errors": errors,
            }
        )

        if errors and not results:
            return self._err("；".join(errors))

        payload = {
            "success": len(errors) == 0,
            "stage": "sent" if not errors else "partial_sent",
            "notify_id": notify_id,
            "recipients": [f"{r.emp_name}（{r.department}）" for r in recipients],
            "title": title,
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
        for trace_key in [
            k for k, ts in _recent_lookup_traces.items() if now_mono - ts > _LOOKUP_TRACE_TTL_SECONDS
        ]:
            _recent_lookup_traces.pop(trace_key, None)
        for sent_key in [
            k for k, ts in _recent_sent_keys.items() if now_mono - ts > _DEDUPE_SENT_TTL_SECONDS
        ]:
            _recent_sent_keys.pop(sent_key, None)

    @staticmethod
    def _err(msg: str) -> ToolResult:
        return ToolResult(
            output=json.dumps({"success": False, "error": msg}, ensure_ascii=False, indent=2),
            is_error=True,
        )
