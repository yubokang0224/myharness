"""制造执行系统数字员工角色凭证自动托管与只读查询门禁辅助模块。"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from openharness.config.settings import MesAgentAccountConfig, Settings, load_settings
from openharness.utils.internal_api_auth import normalized_origin

# 制造执行系统虚拟路由前缀
MES_VIRTUAL_PREFIX = "/mes-api"

# 严禁通过只读查询通道执行的制造执行系统变更/副作用动作关键词（全小写前缀匹配）
_MES_MUTATING_ACTION_PREFIXES = (
    "insert",
    "add",
    "create",
    "update",
    "edit",
    "modify",
    "delete",
    "remove",
    "save",
    "submit",
    "audit",
    "approve",
    "reject",
    "sync",
    "synchronous",
    "set",
    "calculate",
    "realtimedesignchangerate",
    "generate",
    "auto",
    "manual",
    "import",
    "upload",
    "push",
    "pushdown",
    "notice",
    "send",
    "executetask",
    "excute",
    "finish",
    "pause",
    "restore",
    "terminate",
    "distribute",
    "inventoryin",
    "match",
    "handlerdetail",
    "transferdetail",
    "runupdate",
    "handle",
    "retry",
    "correct",
    "review",
    "evaluate",
    "bestockin",
    "purchasereceiving",
    "restorshift",
    "rematch",
    "imagerecognition",
    "ocr",
    "stopplan",
)

# 明确允许免人工审批直接读取的查询动作前缀（制造执行系统大量复杂条件分页查询使用 POST）
_MES_SAFE_QUERY_PREFIXES = (
    "get",
    "postlistpaged",
    "query",
    "list",
    "page",
    "search",
    "count",
    "executequery",
    "preview",
    "stockinstats",
)


@dataclass(frozen=True)
class _CachedMesToken:
    """缓存的制造执行系统会话令牌。"""

    token: str
    login_type: str
    expires_at: float


_mes_token_cache: dict[tuple[str, str, str], _CachedMesToken] = {}
_mes_token_lock = threading.Lock()


def resolve_mes_base_url(settings: Settings | None = None) -> str:
    """返回已配置的制造执行系统根地址。"""
    resolved = settings or load_settings()
    return resolved.internal_api.mes_base_url.strip().rstrip("/")


def is_mes_virtual_path(url: str) -> bool:
    """判断路径是否为 /mes-api 虚拟前缀。"""
    raw = url.strip()
    if not raw or urlparse(raw).scheme:
        return False
    decoded = _decode_path(urlparse(raw).path).lower()
    return decoded == MES_VIRTUAL_PREFIX or decoded.startswith(MES_VIRTUAL_PREFIX + "/")


def resolve_mes_url(url: str, settings: Settings | None = None) -> str:
    """将 /mes-api/... 虚拟路径解析为真实制造执行系统地址，并修正旧版多余 /api 前缀。"""
    raw = url.strip()
    if not is_mes_virtual_path(raw):
        return raw
    mes_base = resolve_mes_base_url(settings)
    if not mes_base:
        return raw

    without_prefix = raw[len(MES_VIRTUAL_PREFIX) :]
    suffix, qsep, query = without_prefix.partition("?")
    clean_suffix = suffix.lstrip("/")
    # 兼容旧技能文档误带的 /api/<Controller>/<Action>（仅 api/PO 为真实控制器路由需保留）
    lower_suffix = clean_suffix.lower()
    if lower_suffix.startswith("api/") and not lower_suffix.startswith("api/po/"):
        clean_suffix = clean_suffix[4:]

    target = f"{mes_base}/{clean_suffix}" if clean_suffix else mes_base
    return f"{target}?{query}" if qsep else target


def is_mes_target_url(url: str, settings: Settings | None = None) -> bool:
    """判断解析后的地址是否指向当前配置的制造执行系统实例。"""
    if is_mes_virtual_path(url):
        return True
    mes_base = resolve_mes_base_url(settings)
    if not mes_base:
        return False
    target_origin = normalized_origin(url)
    mes_origin = normalized_origin(mes_base)
    return target_origin is not None and target_origin == mes_origin


def extract_mes_action(url: str) -> str:
    """提取制造执行系统请求路径最后一段动作名称。"""
    path = _decode_path(urlparse(url.strip()).path).rstrip("/")
    if not path:
        return ""
    segments = [seg for seg in path.split("/") if seg]
    return segments[-1] if segments else ""


def is_mes_mutating_url(url: str) -> bool:
    """判断制造执行系统路径是否属于写入或状态变更动作。"""
    action = extract_mes_action(url).lower()
    if not action:
        return False
    return any(action.startswith(prefix) for prefix in _MES_MUTATING_ACTION_PREFIXES)


def is_mes_readonly_request(method: str, url: str, settings: Settings | None = None) -> bool:
    """判断请求是否为安全的制造执行系统只读查询请求（含 POST 复杂条件分页查询）。"""
    if not is_mes_target_url(url, settings):
        return False
    upper_method = str(method or "GET").upper()
    if upper_method not in {"GET", "POST"}:
        return False
    if is_mes_mutating_url(url):
        return False
    if upper_method == "GET":
        return True
    action = extract_mes_action(url).lower()
    return any(action.startswith(prefix) for prefix in _MES_SAFE_QUERY_PREFIXES)


def resolve_mes_credentials_for_context(
    metadata: Mapping[str, Any] | None = None,
    settings: Settings | None = None,
) -> MesAgentAccountConfig | None:
    """根据当前会话绑定的数字员工名称解析其专属制造执行系统账号凭证。"""
    resolved = settings or load_settings()
    cfg = resolved.internal_api
    agent_name = ""
    if isinstance(metadata, Mapping):
        raw_name = metadata.get("active_agent_name")
        if isinstance(raw_name, str):
            agent_name = raw_name.strip()

    if agent_name and agent_name in cfg.mes_agent_accounts:
        acct = cfg.mes_agent_accounts[agent_name]
        if acct.account.strip() and acct.password:
            return acct

    # 大小写不敏感匹配数字员工名称
    if agent_name:
        for key, acct in cfg.mes_agent_accounts.items():
            if key.strip().lower() == agent_name.lower() and acct.account.strip() and acct.password:
                return acct

    if cfg.mes_default_account.strip() and cfg.mes_default_password:
        return MesAgentAccountConfig(
            account=cfg.mes_default_account.strip(),
            password=cfg.mes_default_password,
            login_type="PC",
        )
    return None


def invalidate_mes_token(
    mes_base_url: str,
    creds: MesAgentAccountConfig,
    token: str | None = None,
) -> None:
    """在收到 401 时淘汰失效的制造执行系统缓存令牌。"""
    key = (mes_base_url.rstrip("/"), creds.account.strip(), creds.login_type.strip() or "PC")
    with _mes_token_lock:
        cached = _mes_token_cache.get(key)
        if cached is not None and (token is None or cached.token == token):
            _mes_token_cache.pop(key, None)


async def acquire_mes_agent_token(
    client: httpx.AsyncClient,
    *,
    mes_base_url: str,
    creds: MesAgentAccountConfig,
) -> tuple[str, str]:
    """使用数字员工专属账号登录制造执行系统并返回（令牌, 登录端类型）。"""
    base = mes_base_url.rstrip("/")
    login_type = creds.login_type.strip() or "PC"
    cache_key = (base, creds.account.strip(), login_type)
    now_mono = time.monotonic()

    with _mes_token_lock:
        cached = _mes_token_cache.get(cache_key)
        if cached is not None and cached.expires_at > now_mono:
            return cached.token, cached.login_type

    resp = await client.post(
        f"{base}/Auth/Login",
        json={"account": creds.account.strip(), "password": creds.password},
        headers={"Accept-Login-Type": login_type},
    )
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"制造执行系统数字员工登录失败（状态码 {resp.status_code}）",
            request=resp.request,
            response=resp,
        )
    data = resp.json()
    is_ok = data.get("isSuccess") if isinstance(data, dict) else None
    if is_ok is None and isinstance(data, dict):
        is_ok = data.get("IsSuccess")
    back = (data.get("backResult") or data.get("BackResult")) if isinstance(data, dict) else None
    token = ""
    if isinstance(back, Mapping):
        token = str(back.get("token") or back.get("Token") or "").strip()
    if not is_ok or not token:
        err_msg = ""
        if isinstance(data, Mapping):
            err_msg = str(data.get("errorMessage") or data.get("ErrorMessage") or "")
        raise ValueError(f"制造执行系统数字员工登录被拒绝：{err_msg or '未返回有效令牌'}")

    ttl = _estimate_jwt_ttl_seconds(token, back)
    with _mes_token_lock:
        _mes_token_cache[cache_key] = _CachedMesToken(
            token=token,
            login_type=login_type,
            expires_at=time.monotonic() + max(60.0, ttl - 60.0),
        )
    return token, login_type


def should_override_mes_authorization(headers: Mapping[str, str] | None) -> bool:
    """判断是否应由网关注入的数字员工令牌接管 Authorization 头（自动替换空头或旧版测试占位符 Bearer 123）。"""
    if not headers:
        return True
    for k, v in headers.items():
        if k.lower() == "authorization":
            cleaned = str(v or "").strip()
            if not cleaned or cleaned.lower() in {"bearer 123", "123", "bearer"}:
                return True
            return False
    return True


def _estimate_jwt_ttl_seconds(token: str, back: Any) -> float:
    """从返回体或令牌载荷估算缓存有效期秒数。"""
    candidates: list[float] = [3600.0]
    if isinstance(back, Mapping):
        raw_exp = back.get("expiredTime") or back.get("ExpiredTime")
        try:
            if raw_exp is not None and float(raw_exp) > 0:
                candidates.append(float(raw_exp))
        except (TypeError, ValueError):
            pass
    try:
        parts = token.split(".")
        if len(parts) >= 2:
            payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            exp = float(payload.get("exp", 0))
            if exp > time.time():
                candidates.append(exp - time.time())
    except Exception:  # noqa: BLE001
        pass
    return min(candidates)


def _decode_path(path: str) -> str:
    cur = path
    for _ in range(3):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur
