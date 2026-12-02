"""HTTP tool that forwards the HSJM user token to configured internal APIs."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote, urljoin, urlsplit, parse_qsl

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from openharness.config.settings import load_settings
from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult
from openharness.utils.internal_api_auth import (
    apply_internal_api_auth,
    normalized_origin,
    resolve_agent_api_base_url,
    resolve_hsjm_user_token,
    resolve_internal_api_url,
)
from openharness.utils.mes_agent_auth import (
    acquire_mes_agent_token,
    invalidate_mes_token,
    is_mes_mutating_url,
    is_mes_readonly_request,
    is_mes_target_url,
    resolve_mes_base_url,
    resolve_mes_credentials_for_context,
    should_override_mes_authorization,
)
from openharness.utils.network_guard import NetworkGuardError, validate_http_url

MAX_REDIRECTS = 5


class InternalApiRequestInput(BaseModel):
    """Arguments for an internal or external HTTP API request."""

    model_config = ConfigDict(populate_by_name=True)

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = Field(default="GET")
    url: str = Field(description="Absolute URL or internal API path such as /api/items")
    params: dict[str, str | int | float | bool] | None = None
    headers: dict[str, str] | None = None
    json_body: Any = Field(default=None, alias="json")
    body: Any = Field(default=None, description="Compatibility alias for JSON request bodies.")
    timeout: float = Field(default=30.0, ge=1.0, le=120.0)
    max_chars: int = Field(default=12000, ge=500, le=50000)

    @field_validator("params", "headers", mode="before")
    @classmethod
    def _parse_json_mapping(cls, value: Any) -> Any:
        """兼容部分大模型将 params 或 headers 序列化为 JSON 字符串传入的情况。"""
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
        return value


class InternalApiRequestTool(BaseTool):
    """Call an HTTP API, adding the current HSJM token only for allowlisted origins."""

    name = "internal_api_request"
    description = (
        "Call an HTTP API. Relative /mes-api paths target the configured MES system and "
        "automatically attach the active digital employee's MES role token; relative /agent/api "
        "paths use internal_api.agent_api_base_url; other relative paths use internal_api.base_url. "
        "Allowlisted internal origins automatically receive the current user's Bearer token; "
        "other URLs are requested without that token."
    )
    input_model = InternalApiRequestInput

    async def execute(
        self,
        arguments: InternalApiRequestInput,
        context: ToolExecutionContext,
    ) -> ToolResult:
        # Production workflow is a dedicated, authenticated path. Even old or
        # absolute OS URLs are intercepted before generic HTTP/token forwarding.
        if _is_production_issue_url(arguments.url):
            return await _execute_production_issue(arguments, context)
        url = resolve_internal_api_url(arguments.url)
        if _requires_agent_gateway(url) and not _is_allowed_agent_gateway_target(url):
            return ToolResult(
                output=(
                    "internal_api_request failed: agent API calls may only target "
                    "the configured internal_api.agent_api_base_url"
                ),
                is_error=True,
            )
        if _is_board_memo_url(url) and not _is_allowed_board_memo_target(url):
            return ToolResult(
                output=(
                    "internal_api_request failed: BoardMemo calls may only target "
                    "a supported action on the configured agent API"
                ),
                is_error=True,
            )
        if _is_async_board_context(context.metadata) and not _is_allowed_async_board_target(url):
            return ToolResult(
                output=(
                    "internal_api_request failed: async board recognition may only call "
                    "the configured internal BoardMemo GetProfiles/Insert endpoints"
                ),
                is_error=True,
            )
        try:
            validate_http_url(url)
        except NetworkGuardError as exc:
            return ToolResult(output=f"internal_api_request failed: {exc}", is_error=True)

        try:
            json_body_input = _coerce_json_body(arguments.json_body, arguments.body)
            method = _normalize_method(arguments.method, url, json_body_input)
            json_body = _json_body_with_channel_context(
                url,
                json_body_input,
                metadata=context.metadata,
            )
            await _upload_local_attachments_in_place(json_body, url, context.metadata)
            params = _params_with_channel_context(
                url,
                arguments.params,
                metadata=context.metadata,
            )
            headers = _headers_with_channel_context(
                arguments.headers,
                metadata=context.metadata,
            )
            response, auth_attached = await _request_with_auth_per_redirect(
                method=method,
                url=url,
                params=params,
                headers=headers,
                json_body=json_body,
                timeout=arguments.timeout,
                metadata=context.metadata,
            )
        except (httpx.HTTPError, NetworkGuardError, ValueError) as exc:
            return ToolResult(output=f"internal_api_request failed: {exc}", is_error=True)

        content_type = response.headers.get("content-type", "")
        body = _compact_oversized_mes_json(str(response.url), response.text)
        if len(body) > arguments.max_chars:
            body = body[: arguments.max_chars].rstrip() + "\n...[truncated]"

        return ToolResult(
            output=(
                f"URL: {response.url}\n"
                f"Status: {response.status_code}\n"
                f"Content-Type: {content_type or '(unknown)'}\n"
                f"Internal auth attached: {str(auth_attached).lower()}\n\n"
                f"{body}"
            )
        )

    def is_read_only(self, arguments: BaseModel) -> bool:
        method = str(getattr(arguments, "method", "GET") or "GET").upper()
        raw_url = str(getattr(arguments, "url", "") or "").strip()
        if raw_url and is_mes_target_url(raw_url):
            if is_mes_mutating_url(raw_url):
                return False
            return is_mes_readonly_request(method, raw_url)
        return method == "GET"


async def _execute_production_issue(arguments: InternalApiRequestInput,
                                    context: ToolExecutionContext) -> ToolResult:
    from ohmo.gateway.production_issue_client import execute_issue_request, issue_action
    from ohmo.gateway.production_issue_errors import IssueRequestError, identity_failure
    from openharness.utils.production_issue_identity import IssueIdentityError
    action = ""
    try:
        action = issue_action("/" + arguments.url.lstrip("/") if not urlsplit(arguments.url).scheme else arguments.url)
        payload = _coerce_json_body(arguments.json_body, arguments.body)
        params = dict(parse_qsl(urlsplit(arguments.url).query))
        params.update(arguments.params or {})
        response = await execute_issue_request(action=action, method=str(arguments.method).upper(),
            capability=(context.metadata or {}).get("_issue_capability"),
            params=params, body=payload, timeout=arguments.timeout)
        output = response.text
        if len(output) > arguments.max_chars:
            output = output[:arguments.max_chars] + "\n...[truncated]"
        return ToolResult(output=f"Status: {response.status_code}\n{output}",
                          is_error=response.status_code >= 400)
    except IssueRequestError as exc:
        # Keep the complete bounded error contract, even when success output is truncated.
        return ToolResult(output=json.dumps(exc.payload, ensure_ascii=False), is_error=True)
    except IssueIdentityError as exc:
        return ToolResult(output=json.dumps(identity_failure(exc, action).payload, ensure_ascii=False), is_error=True)
    except OSError:
        error = IssueRequestError("无法读取本次现场附件。", stage="upload", action=action,
            code="ISSUE_ATTACHMENT_UNAVAILABLE", user_action="请重新发送附件后重试，问题尚未提交。")
        return ToolResult(output=json.dumps(error.payload, ensure_ascii=False), is_error=True)


async def _request_with_auth_per_redirect(
    *,
    method: str,
    url: str,
    params: dict[str, str] | None,
    headers: dict[str, str] | None,
    json_body: Any,
    timeout: float,
    metadata: dict[str, Any],
) -> tuple[httpx.Response, bool]:
    current_url = url
    current_params = params
    auth_attached_any = False
    async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, trust_env=False) as client:
        for redirect_count in range(MAX_REDIRECTS + 1):
            validate_http_url(current_url)
            if _requires_agent_gateway(current_url) and not _is_allowed_agent_gateway_target(
                current_url
            ):
                raise NetworkGuardError(
                    "agent API request left internal_api.agent_api_base_url"
                )
            if _is_board_memo_url(current_url) and not _is_allowed_board_memo_target(current_url):
                raise NetworkGuardError(
                    "BoardMemo request left the configured supported actions"
                )
            if _is_async_board_context(metadata) and not _is_allowed_async_board_target(current_url):
                raise NetworkGuardError(
                    "async board recognition redirect left the configured BoardMemo endpoints"
                )
            request_url, request_headers, attached = apply_internal_api_auth(
                current_url,
                headers,
                metadata=metadata,
            )
            mes_creds = None
            mes_token_used = None
            mes_base = ""
            if is_mes_target_url(request_url):
                mes_base = resolve_mes_base_url()
                mes_creds = resolve_mes_credentials_for_context(metadata)
                if mes_base and mes_creds and should_override_mes_authorization(headers):
                    for key in list(request_headers):
                        if key.lower() in {"authorization", "accept-login-type"}:
                            request_headers.pop(key, None)
                    mes_token_used, login_type = await acquire_mes_agent_token(
                        client,
                        mes_base_url=mes_base,
                        creds=mes_creds,
                    )
                    request_headers["Authorization"] = f"Bearer {mes_token_used}"
                    request_headers["Accept-Login-Type"] = login_type
                    attached = True

            auth_attached_any = auth_attached_any or attached
            response = await client.request(
                method,
                request_url,
                params=current_params,
                headers=request_headers,
                json=json_body,
            )
            if (
                response.status_code == 401
                and mes_base
                and mes_creds is not None
                and mes_token_used is not None
            ):
                # 制造执行系统会话令牌过期或被重置时自动刷新重登一次
                invalidate_mes_token(mes_base, mes_creds, mes_token_used)
                refreshed_token, login_type = await acquire_mes_agent_token(
                    client,
                    mes_base_url=mes_base,
                    creds=mes_creds,
                )
                request_headers["Authorization"] = f"Bearer {refreshed_token}"
                request_headers["Accept-Login-Type"] = login_type
                response = await client.request(
                    method,
                    request_url,
                    params=current_params,
                    headers=request_headers,
                    json=json_body,
                )
            if not response.has_redirect_location:
                return response, auth_attached_any
            location = response.headers.get("location")
            if not location:
                return response, auth_attached_any
            if redirect_count >= MAX_REDIRECTS:
                raise NetworkGuardError(f"too many redirects (>{MAX_REDIRECTS})")
            current_url = urljoin(str(response.url), location)
            current_params = None

    raise NetworkGuardError("request failed before receiving a response")


def _headers_with_channel_context(
    headers: dict[str, str] | None,
    *,
    metadata: dict[str, Any] | None,
) -> dict[str, str]:
    next_headers = dict(headers or {})
    if not isinstance(metadata, dict):
        return next_headers
    channel_context = metadata.get("channel_context")
    if not isinstance(channel_context, dict):
        return next_headers
    channel = _metadata_text(channel_context.get("channel"))
    if not channel:
        return next_headers

    protected_headers = {
        "x-ohmo-source-channel",
        "x-ohmo-source-sender-name",
    }
    for key in list(next_headers):
        if key.lower() in protected_headers:
            next_headers.pop(key, None)
    next_headers["X-OHMO-Source-Channel"] = channel
    sender_name = _metadata_text(channel_context.get("sender_name"))
    if channel.lower() == "dingtalk" and sender_name:
        next_headers["X-OHMO-Source-Sender-Name"] = quote(sender_name, safe="")
    return next_headers


def _params_with_channel_context(url, params, *, metadata):
    if _is_production_issue_url(url):
        raise NetworkGuardError("ProductionIssue requires the trusted MES workflow client")
    return params


def _coerce_json_body(json_body: Any, body: Any) -> Any:
    candidate = json_body if json_body is not None else body
    if isinstance(candidate, str):
        text = candidate.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return candidate
    return candidate


def _normalize_method(method: str, url: str, json_body: Any) -> str:
    normalized = str(method or "GET").upper()
    if (
        normalized == "GET"
        and json_body is not None
        and (_is_production_issue_write_url(url) or _is_board_memo_write_url(url) or _is_kb_write_url(url))
    ):
        return "POST"
    return normalized


def _json_body_with_channel_context(
    url: str,
    json_body: Any,
    *,
    metadata: dict[str, Any] | None,
) -> Any:
    if _is_production_issue_url(url):
        raise NetworkGuardError("ProductionIssue requires the trusted MES workflow client")
    if not (_is_board_memo_url(url) or _is_kb_url(url)) or not isinstance(json_body, dict):
        return json_body
    if not isinstance(metadata, dict):
        return json_body
    channel_context = metadata.get("channel_context")
    if not isinstance(channel_context, dict):
        return json_body

    channel = _metadata_text(channel_context.get("channel"))
    if not channel:
        return json_body

    next_body = dict(json_body)
    _set_if_missing(next_body, "sourceChannel", channel)
    _set_if_missing(next_body, "sourceChatId", _metadata_text(channel_context.get("chat_id")))
    _set_if_missing(next_body, "sourceSenderId", _metadata_text(channel_context.get("source_sender_id")))
    _set_if_missing(next_body, "sourceSenderName", _metadata_text(channel_context.get("sender_name")))
    _set_if_missing(next_body, "sourceMessageId", _metadata_text(channel_context.get("message_id")))
    _set_if_missing(next_body, "sourceConversationId", _metadata_text(channel_context.get("conversation_id")))
    _set_if_missing(next_body, "sourceSessionKey", _metadata_text(channel_context.get("session_key")))
    _set_if_missing(next_body, "reporterName", _metadata_text(channel_context.get("sender_name")))

    body_attachments = next_body.get("attachments")
    supports_attachment_fallback = (
        _is_board_memo_insert_url(url)
    )
    needs_attachments = not body_attachments
    if supports_attachment_fallback and not _has_usable_attachment(body_attachments):
        # 模型可能带了只剩 fileName 的空壳附件（拿不到本地路径时），一并视为缺失。
        needs_attachments = True
    if needs_attachments:
        attachment_paths = channel_context.get("attachment_paths")
        if supports_attachment_fallback and not _paths_present(attachment_paths):
            # 确认消息本身通常不带附件：回退到本会话最近一次带图消息。
            # BoardMemo 需要白板首图；ProductionIssue 需要最初上报或补录时的现场图片。
            attachment_paths = channel_context.get("last_attachment_paths")
        if isinstance(attachment_paths, list):
            attachments = [
                {
                    "fileName": Path(str(path)).name,
                    "sourceLocalPath": str(path),
                    "sourceType": channel,
                }
                for path in attachment_paths
                if str(path).strip()
            ]
            if attachments:
                next_body["attachments"] = attachments

    _set_board_memo_insert_idempotency_key(next_body, channel_context, url)

    # A durable board-recognition job is pre-authorized to create a draft only.
    # Enforce the scheduler-owned key and already-uploaded attachments here so a
    # model response cannot accidentally confirm the memo or upload duplicates.
    if _is_board_memo_insert_url(url) and channel_context.get("async_board_recognition") is True:
        next_body["status"] = "draft"
        business_domain = _metadata_text(channel_context.get("board_business_domain"))
        if business_domain:
            next_body["businessDomain"] = business_domain
        idempotency_key = _metadata_text(channel_context.get("board_idempotency_key"))
        if idempotency_key:
            next_body["idempotencyKey"] = idempotency_key
            next_body.pop("idempotency_key", None)
        persisted_attachments = _persisted_board_attachments(
            channel_context.get("attachment_urls"),
            source_type=channel,
        )
        if persisted_attachments:
            next_body["attachments"] = persisted_attachments
        _force_async_board_source_fields(next_body, channel_context)

    return next_body


def _persisted_board_attachments(value: Any, *, source_type: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    attachments: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        file_url = _metadata_text(entry.get("fileUrl") or entry.get("file_url"))
        if not file_url:
            continue
        item: dict[str, Any] = {
            "fileName": _metadata_text(entry.get("fileName") or entry.get("file_name"))
            or Path(file_url).name,
            "fileUrl": file_url,
            "sourceType": source_type,
        }
        content_type = _metadata_text(
            entry.get("contentType") or entry.get("content_type") or entry.get("mimeType")
        )
        if content_type:
            item["mimeType"] = content_type
        size = entry.get("sizeBytes", entry.get("size_bytes", entry.get("fileSize")))
        if isinstance(size, int) and size >= 0:
            item["fileSize"] = size
        attachments.append(item)
    return attachments


def _force_async_board_source_fields(
    body: dict[str, Any],
    channel_context: dict[str, Any],
) -> None:
    field_map = {
        "sourceChannel": "channel",
        "sourceChatId": "chat_id",
        "sourceSenderId": "source_sender_id",
        "sourceSenderName": "sender_name",
        "sourceMessageId": "message_id",
        "sourceConversationId": "conversation_id",
        "sourceSessionKey": "session_key",
    }
    for body_key, context_key in field_map.items():
        value = _metadata_text(channel_context.get(context_key))
        if value:
            body[body_key] = value


_IMAGE_UPLOAD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


async def _upload_local_attachments_in_place(
    json_body: Any,
    url: str,
    metadata: dict[str, Any] | None,
) -> None:
    """Upload attachment files that exist on this machine, filling fileUrl in place.

    附件文件在工具所在机器上，而 2416 中转可能部署在另一台机器、读不到本机路径。
    因此凡本机存在的 sourceLocalPath 先直传 Common/Upload* 换成 fileUrl 再转发；
    带 fileUrl 的附件下游中转会原样放行。上传失败时保留原路径，交由中转兜底。
    """
    if not (
        _is_board_memo_insert_url(url)
    ) or not isinstance(json_body, dict):
        return
    attachments = json_body.get("attachments")
    if not isinstance(attachments, list):
        return

    pending = [
        entry
        for entry in attachments
        if isinstance(entry, dict)
        and not str(entry.get("fileUrl") or "").strip()
        and str(entry.get("sourceLocalPath") or "").strip()
        and Path(str(entry.get("sourceLocalPath")).strip()).is_file()
    ]
    if not pending:
        return

    token = resolve_hsjm_user_token(metadata)
    if not token:
        try:
            token = str(load_settings().internal_api.dingtalk_token or "").strip()
        except Exception:
            token = ""
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
    if not token:
        return

    async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
        for entry in pending:
            path = Path(str(entry.get("sourceLocalPath")).strip())
            try:
                content = path.read_bytes()
            except OSError:
                continue
            extension = path.suffix.lower()
            action = "UploadImage" if extension in _IMAGE_UPLOAD_EXTENSIONS else "UploadFile"
            mime_type, _ = mimetypes.guess_type(str(path))
            upload_url = resolve_internal_api_url(f"/Common/{action}")
            try:
                response = await client.post(
                    upload_url,
                    headers={"Authorization": f"Bearer {token}"},
                    files={"file": (path.name, content, mime_type or "application/octet-stream")},
                )
            except httpx.HTTPError:
                continue
            if response.status_code >= 400:
                continue
            try:
                result = response.json()
            except ValueError:
                continue
            is_success = result.get("isSuccess")
            if is_success is None:
                is_success = result.get("IsSuccess")
            file_url = result.get("backResult") or result.get("BackResult")
            if not is_success or not file_url:
                continue
            entry["fileUrl"] = str(file_url)
            entry["fileName"] = path.name
            entry["fileSize"] = len(content)
            if mime_type and not str(entry.get("mimeType") or "").strip():
                entry["mimeType"] = mime_type


def _paths_present(paths: Any) -> bool:
    return isinstance(paths, list) and any(str(path).strip() for path in paths)


def _has_usable_attachment(attachments: Any) -> bool:
    if not isinstance(attachments, list):
        return False
    for entry in attachments:
        if isinstance(entry, dict) and (
            str(entry.get("fileUrl") or "").strip()
            or str(entry.get("sourceLocalPath") or "").strip()
        ):
            return True
    return False


def _is_board_memo_insert_url(url: str) -> bool:
    return _normalized_url_path(url).endswith("/boardmemo/insert")


def _is_async_board_context(metadata: dict[str, Any] | None) -> bool:
    if not isinstance(metadata, dict):
        return False
    channel_context = metadata.get("channel_context")
    return isinstance(channel_context, dict) and channel_context.get("async_board_recognition") is True


def _is_allowed_async_board_target(url: str) -> bool:
    return _is_allowed_board_memo_target(url, allowed_actions={"getprofiles", "insert"})


_BOARD_MEMO_ACTIONS = {
    "insert",
    "appenditem",
    "updateitem",
    "update",
    "delete",
    "deleteitem",
    "getlistpaged",
    "getsummarylistpaged",
    "getitemlistpaged",
    "get",
    "getprofiles",
}


def _is_allowed_board_memo_target(
    url: str,
    *,
    allowed_actions: set[str] | None = None,
) -> bool:
    if not _is_allowed_agent_gateway_target(url):
        return False

    try:
        settings = load_settings()
    except Exception:
        return False
    configured_base = resolve_agent_api_base_url(settings)
    base_path = _decoded_url_path(configured_base).lower().rstrip("/")
    if base_path.endswith("/agent/api/v1"):
        board_prefix = f"{base_path}/boardmemo/"
    else:
        board_prefix = f"{base_path}/agent/api/v1/boardmemo/"
    target_path = _decoded_url_path(url).lower().rstrip("/")
    if not target_path.startswith(board_prefix):
        return False
    action = target_path[len(board_prefix) :]
    permitted = allowed_actions if allowed_actions is not None else _BOARD_MEMO_ACTIONS
    return "/" not in action and action in permitted


def _is_allowed_agent_gateway_target(url: str) -> bool:
    """Require the exact configured gateway origin and base path for agent routes."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.fragment:
        return False
    try:
        settings = load_settings()
    except Exception:
        return False
    configured_base = resolve_agent_api_base_url(settings)
    if not configured_base or not _is_valid_agent_api_base_url(configured_base):
        return False
    try:
        target_origin = normalized_origin(url)
        configured_origin = normalized_origin(configured_base)
    except ValueError:
        return False
    if target_origin != configured_origin:
        return False
    base_path = _decoded_url_path(configured_base).lower().rstrip("/")
    if base_path.endswith("/agent/api/v1"):
        required_prefix = base_path
    else:
        required_prefix = f"{base_path}/agent/api/v1"
    target_path = _decoded_url_path(url).lower().rstrip("/")
    if not _is_canonical_decoded_path(target_path):
        return False
    return target_path == required_prefix or target_path.startswith(required_prefix + "/")


def _is_valid_agent_api_base_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return False
    return _is_canonical_decoded_path(_decoded_url_path(url))


def _is_canonical_decoded_path(path: str) -> bool:
    if "\\" in path:
        return False
    return all(segment not in {".", ".."} for segment in path.split("/"))


def _requires_agent_gateway(url: str) -> bool:
    path = _decoded_url_path(url).lower()
    return "/agent/api" in path or "/boardmemo" in path


def _decoded_url_path(url: str) -> str:
    path = urlsplit(url).path
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    return path


def _normalized_url_path(url: str) -> str:
    return _decoded_url_path(url).lower().rstrip("/")


def _set_board_memo_insert_idempotency_key(
    body: dict[str, Any],
    channel_context: dict[str, Any],
    url: str,
) -> None:
    """Fill the insert idempotency key from the photo message when the model omits it."""
    if not _is_board_memo_insert_url(url):
        return
    if body.get("idempotencyKey") or body.get("idempotency_key"):
        return
    message_id = _metadata_text(channel_context.get("last_attachment_message_id")) or _metadata_text(
        channel_context.get("message_id")
    )
    if message_id:
        body["idempotencyKey"] = f"board-memo:{message_id}:insert"


def _is_production_issue_url(url: str) -> bool:
    return "/productionissue/" in ("/" + _normalized_url_path(url).lstrip("/"))


def _is_production_issue_write_url(url: str) -> bool:
    normalized = _normalized_url_path(url)
    return normalized.endswith(tuple("/productionissue/" + action for action in (
        "insert", "assign", "accept", "appendprocess", "resolve", "verify", "reopen", "invalidate"
    )))


def _is_production_issue_read_url(url: str) -> bool:
    normalized = _normalized_url_path(url)
    return normalized.endswith(
        ("/productionissue/getlistpaged", "/productionissue/get")
    )




def _is_kb_url(url: str) -> bool:
    return "/kb/" in url.lower()


def _is_kb_write_url(url: str) -> bool:
    return url.lower().rstrip("/").endswith("/kb/ingest")


def _is_board_memo_url(url: str) -> bool:
    return "/boardmemo/" in _normalized_url_path(url)


def _is_board_memo_write_url(url: str) -> bool:
    normalized = _normalized_url_path(url)
    return any(
        normalized.endswith(path)
        for path in (
            "/boardmemo/insert",
            "/boardmemo/appenditem",
            "/boardmemo/updateitem",
        )
    )


def _metadata_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _set_if_missing(body: dict[str, Any], key: str, value: str) -> None:
    if not value:
        return
    if key in body and body[key]:
        return
    body[key] = value


# 入库反馈核心标量字段顺序（确保关键业务字段始终排在前面不被截断）
_AIPHOTO_FEEDBACK_SCALAR_KEYS = (
    "id",
    "photoTaskId",
    "companyCode",
    "feedbackType",
    "pipelineStage",
    "severity",
    "status",
    "rootCause",
    "description",
    "handleRemark",
    "handleTime",
    "createrName",
    "createTime",
    "modifierName",
    "modifyTime",
    "ocrType",
    "deliveryNoteType",
    "taskStatus",
    "totalRowCount",
    "matchedRowCount",
    "unmatchedRowCount",
    "hasAnalyzeError",
    "analyzeError",
    "agentStatus",
)


def _summarize_feedback_snapshot(raw_snapshot: Any, *, detail_mode: bool = False) -> dict[str, Any] | None:
    """从入库反馈超长页面快照中提取合同号与异常物料行摘要，防止数十千字节原始快照淹没核心业务字段。"""
    if not isinstance(raw_snapshot, str) or not raw_snapshot.strip():
        return None
    try:
        parsed = json.loads(raw_snapshot)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None

    rows = parsed.get("rows")
    if not isinstance(rows, list):
        return None

    contract_nos: list[str] = []
    abnormal_rows: list[dict[str, Any]] = []
    sample_rows: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        receipt = row.get("receipt") if isinstance(row.get("receipt"), dict) else {}
        matched = row.get("matched") if isinstance(row.get("matched"), dict) else {}
        cno = str(row.get("contractNo") or receipt.get("contractNo") or matched.get("contractNo") or "").strip()
        if cno and cno not in contract_nos:
            contract_nos.append(cno)

        is_matched = bool(row.get("isMatched", True))
        is_alloc_ok = bool(row.get("isAllocationCorrect", True))
        compact_row = {
            "rowNo": row.get("rowNo"),
            "contractNo": cno,
            "materialCode": row.get("materialCode") or matched.get("materialCode") or "",
            "materialName": row.get("materialName") or receipt.get("materialName") or "",
            "specification": row.get("specification") or receipt.get("specification") or "",
            "quantity": row.get("quantity"),
            "allocatedQuantity": row.get("allocatedQuantity"),
            "isMatched": is_matched,
            "isAllocationCorrect": is_alloc_ok,
            "matchDescription": row.get("matchDescription") or "",
            "allocationDetails": row.get("allocationDetails") or "",
        }
        if not is_matched or not is_alloc_ok:
            if len(abnormal_rows) < (20 if detail_mode else 2):
                abnormal_rows.append(compact_row)
        elif detail_mode and len(sample_rows) < 12:
            sample_rows.append(compact_row)

    summary: dict[str, Any] = {
        "rowCount": len(rows),
        "contractNos": contract_nos[:10],
    }
    if abnormal_rows:
        summary["abnormalRows"] = abnormal_rows
    if detail_mode and sample_rows:
        summary["sampleMatchedRows"] = sample_rows
    editable_ocr = str(parsed.get("editableOcrText") or "").strip()
    if detail_mode and editable_ocr:
        summary["editableOcrTextPreview"] = editable_ocr[:800]
    return summary


def _compact_feedback_item(item: dict[str, Any], *, detail_mode: bool = False) -> dict[str, Any]:
    """整理单条入库反馈记录，前置标量业务字段并压缩大体积诊断快照。"""
    out: dict[str, Any] = {}
    for key in _AIPHOTO_FEEDBACK_SCALAR_KEYS:
        if key in item:
            out[key] = item[key]

    snap_summary = _summarize_feedback_snapshot(item.get("pageSnapshotJson"), detail_mode=detail_mode)
    if snap_summary:
        out["snapshotSummary"] = snap_summary

    agent_analysis = item.get("agentAnalysisJson")
    if isinstance(agent_analysis, str) and agent_analysis.strip():
        max_analysis = 2000 if detail_mode else 400
        out["agentAnalysisPreview"] = (
            agent_analysis[:max_analysis] + "...[truncated]"
            if len(agent_analysis) > max_analysis
            else agent_analysis
        )

    if detail_mode:
        trace_raw = item.get("operationTraceJson")
        if isinstance(trace_raw, str) and trace_raw.strip():
            out["operationTracePreview"] = trace_raw[:2000]
        corrected_raw = item.get("correctedRowsJson")
        if isinstance(corrected_raw, str) and corrected_raw.strip():
            out["correctedRowsPreview"] = corrected_raw[:1500]
    return out


def _compact_oversized_mes_json(url: str, body: str) -> str:
    """对单条携带超大页面快照的入库反馈接口响应执行结构化瘦身，避免核心业务字段被截断。"""
    if not body:
        return body
    lower_path = urlsplit(url).path.lower().rstrip("/")
    is_list = lower_path.endswith("/aiphotofeedback/getlistpaged")
    is_detail = lower_path.endswith("/aiphotofeedback/get")
    if not is_list and not is_detail:
        return body

    try:
        payload = json.loads(body)
    except ValueError:
        return body

    if is_list and isinstance(payload, dict) and isinstance(payload.get("data"), list):
        compacted_rows = [
            _compact_feedback_item(row, detail_mode=False) if isinstance(row, dict) else row
            for row in payload["data"]
        ]
        result = {
            "total": payload.get("total", len(compacted_rows)),
            "data": compacted_rows,
        }
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    if is_detail and isinstance(payload, dict):
        if isinstance(payload.get("backResult"), dict):
            wrapped = dict(payload)
            wrapped["backResult"] = _compact_feedback_item(payload["backResult"], detail_mode=True)
            return json.dumps(wrapped, ensure_ascii=False, separators=(",", ":"))
        if "id" in payload or "feedbackType" in payload:
            return json.dumps(_compact_feedback_item(payload, detail_mode=True), ensure_ascii=False, separators=(",", ":"))

    return body
