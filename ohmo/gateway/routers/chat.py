"""Chat session router — SSE streaming conversation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hashlib
import json
import logging
import mimetypes
import os
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, AsyncIterator
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse

from openharness.api.usage import UsageSnapshot
from openharness.config.paths import get_data_dir
from openharness.tools.artifacts import IGNORED_ARTIFACT_DIRS, preview_kind_for_path
from openharness.utils.trace import set_trace_id
from ohmo.gateway.config import resolve_mes_workspace_config
from ohmo.gateway.dependencies import (
    AuthContext,
    Principal,
    get_optional_workspace_auth_context,
    get_runtime,
    get_workspace_auth_context,
    principal_from_user_claims,
    _RuntimeState,
)
from ohmo.gateway.schemas.chat import (
    ApproveRequest,
    ArtifactInfo,
    CreateSessionRequest,
    ExecutionStepInfo,
    MemoryInfo,
    MessageInfo,
    MessageRequest,
    MessageSyncResponse,
    PermissionRequestInfo,
    SessionInfo,
    SSEArtifact,
    SSECompact,
    SSEDone,
    SSEError,
    SSEPermissionRequest,
    SSEStatus,
    SSETextDelta,
    SSEThinkingDelta,
    SSEToolCall,
    SSEToolResult,
)
from ohmo.gateway.tool_policy import apply_agent_tool_policy
from ohmo.session_storage import (
    delete_session_index,
    get_session_dir,
    list_snapshots,
    load_by_id,
    save_invocation_record,
    save_session_snapshot,
)
from ohmo.workspace import get_attachments_dir

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/sessions", tags=["chat"])

_AUTH_CONFIG_ERROR_MESSAGE = (
    "Authentication is not configured for the current model provider. "
    "Run `oh auth login` or set ANTHROPIC_API_KEY / OPENAI_API_KEY."
)

# ---------------------------------------------------------------------------
# In-process abort registry
# ---------------------------------------------------------------------------
# The optional client run id prevents a delayed abort for an earlier stream
# from stopping a newer generation in the same session. Legacy OS clients do
# not send a run id and retain the original session-scoped abort behavior.
_abort_events: dict[str, tuple[str | None, asyncio.Event]] = {}
_attachment_upload_locks: dict[str, asyncio.Lock] = {}


# ---------------------------------------------------------------------------
# In-process permission approval registry (keyed by request_id)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PermissionApproval:
    approved: bool
    scope: str = "once"


_pending_approvals: dict[str, "asyncio.Future[PermissionApproval]"] = {}
_pending_approval_sessions: dict[str, str] = {}


@router.get("/available-agents")
async def list_available_agents(
    _auth: Annotated[AuthContext, Depends(get_workspace_auth_context)],
):
    """Expose only the safe, read-only agent fields needed by chat clients."""

    from ohmo.gateway.routers.agents import list_agents

    definitions = await list_agents({})
    return [
        {
            "id": definition.name,
            "name": definition.name,
            "description": definition.description,
            "color": definition.color,
            "kind": getattr(definition, "kind", "expert") or "expert",
            "member_ids": list(getattr(definition, "member_ids", None) or []),
            "welcome_message": getattr(definition, "welcome_message", None),
            "status": "idle",
        }
        for definition in definitions
    ]


_session_allowed_tools: dict[str, set[str]] = {}

_EMPTY_ASSISTANT_MESSAGE = (
    "Model returned an empty assistant message. The turn was ignored to keep the session healthy."
)
_EMPTY_ASSISTANT_SYNC_ERROR = (
    "Model returned no visible content. Check server logs for empty-response diagnostics."
)

_ARTIFACT_PREVIEW_KINDS = {"code", "text", "markdown", "html", "pdf", "word", "image", "binary"}
_LEGACY_PATH_TOOLS = {
    "write_file",
    "file_write",
    "edit_file",
    "file_edit",
    "todo_write",
    "notebook_edit",
}
_LEGACY_OUTPUT_PREFIXES = (
    "Updated notebook cell ",
    "Wrote ",
    "Updated ",
    "Created ",
    "Saved ",
    "Generated ",
)
_LEGACY_PATH_LABEL_RE = re.compile(
    r"^\s*(?:路径|path|file|output)\s*[:：]\s*(?P<path>.+?)\s*$", re.IGNORECASE
)
_LEADING_EMOTION_TAG_RE = re.compile(r"^\s*[\[【]\s*(?:日常|开心|抱歉|认真)\s*[\]】]\s*")
_ANY_EMOTION_TAG_RE = re.compile(r"[\[【]\s*(?:日常|开心|抱歉|认真)\s*[\]】]")
_CHART_INTENT_RE = re.compile(
    r"(?:柱状图|折线图|饼图|扇形图|环形图|趋势图|对比图|占比图|分布图|排行图|统计图|条形图|雷达图|漏斗图|散点图|仪表盘|图表|可视化"
    r"|画.{0,4}图|做.{0,4}图|生成.{0,4}图|用图.{0,3}展示|echarts|\bchart\b|\bgraph\b|\bplot\b|グラフ|차트|그래프)",
    re.IGNORECASE,
)
_ECHARTS_FENCE_STRIP_RE = re.compile(r"\n*```(?:echarts|chart)\b[\s\S]*?```\s*", re.IGNORECASE)


def _user_wants_chart(user_text: str) -> bool:
    """判断用户本句话是否明确表达了查看统计图表的意图（避免“图纸/图号”误触发或旧会话惯性乱画图）。"""
    if not user_text:
        return False
    return bool(_CHART_INTENT_RE.search(user_text))


def _strip_message_echarts_blocks(message_obj: Any) -> None:
    """当用户未要求画图时，同步清理持久化消息对象中的图表代码块，防止刷新页面或后续轮次残留图表。"""
    content = getattr(message_obj, "content", None)
    if not isinstance(content, list):
        return
    for block in content:
        text_val = getattr(block, "text", None)
        if isinstance(text_val, str) and "```" in text_val:
            block.text = _ECHARTS_FENCE_STRIP_RE.sub("", text_val).rstrip()


class _RealtimeTextStreamFilter:
    """管理后台文字模式零延迟逐字流式过滤器：首包剥离偶发情绪标签，按需拦截未请求的图表代码块，普通正文零缓冲直出。"""

    def __init__(self, *, allow_chart: bool) -> None:
        self._allow_chart = allow_chart
        self._checked_leading_tag = False
        self._lead_buf = ""
        self._fence_buf = ""
        self._in_suppressed_chart = False

    def reset_step(self) -> None:
        self._checked_leading_tag = False
        self._lead_buf = ""
        self._fence_buf = ""
        self._in_suppressed_chart = False

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        text = chunk
        if not self._checked_leading_tag:
            self._lead_buf += text
            stripped = self._lead_buf.lstrip()
            if not stripped:
                return ""
            if stripped[0] not in ("[", "【"):
                self._checked_leading_tag = True
                text = self._lead_buf
                self._lead_buf = ""
            else:
                close_idx = -1
                for ch in ("]", "】"):
                    pos = stripped.find(ch)
                    if pos != -1 and (close_idx == -1 or pos < close_idx):
                        close_idx = pos
                if close_idx == -1:
                    if len(stripped) <= 8:
                        return ""
                    # 超过 8 个字符仍未闭合，说明只是普通方括号正文，立即原样释放
                    self._checked_leading_tag = True
                    text = self._lead_buf
                    self._lead_buf = ""
                else:
                    self._checked_leading_tag = True
                    text = _strip_voice_emotion_prefix(self._lead_buf)
                    self._lead_buf = ""
                    if not text:
                        return ""

        if self._allow_chart:
            return text
        return self._filter_chart_fence(text, final=False)

    def flush(self) -> str:
        out = ""
        if not self._checked_leading_tag and self._lead_buf:
            self._checked_leading_tag = True
            out += _strip_voice_emotion_prefix(self._lead_buf)
            self._lead_buf = ""
        if self._allow_chart:
            return out
        return out + self._filter_chart_fence("", final=True)

    def _filter_chart_fence(self, text: str, *, final: bool) -> str:
        data = self._fence_buf + text
        self._fence_buf = ""
        emit_parts: list[str] = []
        while data:
            if self._in_suppressed_chart:
                end_pos = data.find("```")
                if end_pos == -1:
                    if not final:
                        self._fence_buf = data[-2:] if len(data) >= 2 else data
                    return "".join(emit_parts)
                data = data[end_pos + 3 :].lstrip("\r\n")
                self._in_suppressed_chart = False
                continue

            tick_pos = data.find("`")
            if tick_pos == -1:
                emit_parts.append(data)
                break
            if tick_pos > 0:
                emit_parts.append(data[:tick_pos])
                data = data[tick_pos:]

            # data 现在以 ` 开头：判断是否为 ```echarts 或 ```chart
            if len(data) < 10 and not final:
                # 仅当可能是 ```echarts / ```chart 前缀时暂存几字节，否则立即释放
                lower_head = data.lower()
                if any(
                    cand.startswith(lower_head) or lower_head.startswith(cand)
                    for cand in ("```echarts", "```chart")
                ):
                    self._fence_buf = data
                    break
            lower_data = data.lower()
            if lower_data.startswith("```echarts") or lower_data.startswith("```chart"):
                nl_pos = data.find("\n")
                if nl_pos == -1 and not final:
                    self._fence_buf = data
                    break
                self._in_suppressed_chart = True
                data = data[nl_pos + 1 :] if nl_pos != -1 else ""
                continue

            # 普通反引号或普通代码块（如 `code` 或 ```python），立即释放前导反引号不阻塞流式
            run_len = len(data) - len(data.lstrip("`"))
            emit_parts.append(data[: max(1, run_len)])
            data = data[max(1, run_len) :]

        return "".join(emit_parts)


def _strip_voice_emotion_prefix(text: str) -> str:
    """剥离语音情绪标签前缀，避免在思考折叠栏或文字页正文中露出标签。"""
    if not text:
        return text
    return _LEADING_EMOTION_TAG_RE.sub("", text, count=1)


def _split_pre_emotion_draft(raw_text: str) -> tuple[str, str]:
    """若模型在正式语音回复的情绪标签（如 [认真]）前先输出了推演草稿，将其切分为（前置草稿, 正式回复）。"""
    if not raw_text:
        return "", ""
    m = _ANY_EMOTION_TAG_RE.search(raw_text)
    if m and m.start() > 0:
        draft = raw_text[: m.start()].strip()
        formal = raw_text[m.start() :]
        if formal.strip():
            return draft, formal
    return "", raw_text

_FILE_LINK_GUIDANCE = (
    "\n\n[生成文件引用规范]\n"
    "在回复正文中提到本次会话里你创建或修改过的文件时，必须使用 markdown 链接引用该文件："
    "[文件名](artifact://文件名)，文件名保留完整扩展名，链接中的文件名要与实际写入的文件名完全一致。"
    "例如：报告已生成：[分析报告.docx](artifact://分析报告.docx)。"
    "不要只写裸文件名，也不要把文件名放进代码块里。"
)


def _safe_attachment_filename(filename: str | None) -> str:
    name = Path(filename or "attachment.bin").name.strip() or "attachment.bin"
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", name)


_MES_ATTACHMENT_EXTENSIONS = {
    ".bmp",
    ".csv",
    ".doc",
    ".docx",
    ".gif",
    ".jpeg",
    ".jpg",
    ".md",
    ".ods",
    ".pdf",
    ".png",
    ".ppt",
    ".pptx",
    ".txt",
    ".webp",
    ".xls",
    ".xlsx",
}
_MES_ZIP_DOCUMENT_EXTENSIONS = {".docx", ".ods", ".pptx", ".xlsx"}
_MES_OLE_DOCUMENT_EXTENSIONS = {".doc", ".ppt", ".xls"}
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _validate_mes_attachment_content(
    path: Path,
    filename: str,
    *,
    max_expanded_bytes: int,
) -> None:
    """Reject unsupported or misleading MES uploads before tools can read them.

    This is deliberately scoped to MES. The existing OS Web historically
    uploads additional file types and keeps its compatibility contract.
    """

    extension = Path(filename).suffix.lower()
    if extension not in _MES_ATTACHMENT_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Unsupported attachment type")

    try:
        with path.open("rb") as stream:
            header = stream.read(8192)
    except OSError:
        raise HTTPException(status_code=500, detail="Failed to inspect attachment") from None

    valid = True
    if extension == ".pdf":
        valid = b"%PDF-" in header[:1024]
    elif extension == ".png":
        valid = header.startswith(b"\x89PNG\r\n\x1a\n")
    elif extension in {".jpg", ".jpeg"}:
        valid = header.startswith(b"\xff\xd8\xff")
    elif extension == ".gif":
        valid = header.startswith((b"GIF87a", b"GIF89a"))
    elif extension == ".webp":
        valid = len(header) >= 12 and header.startswith(b"RIFF") and header[8:12] == b"WEBP"
    elif extension == ".bmp":
        valid = header.startswith(b"BM")
    elif extension in _MES_OLE_DOCUMENT_EXTENSIONS:
        valid = header.startswith(_OLE_MAGIC)
    elif extension in {".csv", ".md", ".txt"}:
        valid = b"\x00" not in header and not header.startswith((b"MZ", b"\x7fELF"))
    elif extension in _MES_ZIP_DOCUMENT_EXTENSIONS:
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                names = {entry.filename.replace("\\", "/").lower() for entry in entries}
                expanded_bytes = sum(max(0, entry.file_size) for entry in entries)
                if any(entry.flag_bits & 0x1 for entry in entries):
                    raise HTTPException(
                        status_code=415, detail="Encrypted Office files are not supported"
                    )
                if max_expanded_bytes > 0 and expanded_bytes > max_expanded_bytes:
                    raise HTTPException(
                        status_code=413, detail="Expanded attachment exceeds size limit"
                    )
                if any(
                    name.endswith("/vbaproject.bin") or name == "vbaproject.bin" for name in names
                ):
                    raise HTTPException(
                        status_code=415, detail="Macro-enabled Office files are not supported"
                    )
                if extension == ".docx":
                    valid = "[content_types].xml" in names and any(
                        name.startswith("word/") for name in names
                    )
                elif extension == ".xlsx":
                    valid = "[content_types].xml" in names and any(
                        name.startswith("xl/") for name in names
                    )
                elif extension == ".pptx":
                    valid = "[content_types].xml" in names and any(
                        name.startswith("ppt/") for name in names
                    )
                else:
                    valid = "content.xml" in names or "mimetype" in names
        except zipfile.BadZipFile:
            valid = False

    if not valid:
        raise HTTPException(
            status_code=415, detail="Attachment content does not match its file type"
        )


def _principal_for_auth(auth: AuthContext | dict[str, Any]) -> Principal:
    if isinstance(auth, dict):
        # Router functions were historically called directly with claim dicts
        # by the test suite and a few in-process integrations. HTTP requests now
        # receive AuthContext, so this compatibility branch cannot bypass the
        # FastAPI bearer dependency. Treat direct legacy calls as administrators
        # so ownerless fixtures remain readable without weakening web requests.
        try:
            direct = principal_from_user_claims(auth)
        except HTTPException:
            direct = Principal(source="direct", subject="legacy-direct")
        return Principal(
            source=direct.source,
            subject=direct.subject,
            account=direct.account,
            name=direct.name,
            is_admin=True,
        )
    if auth.principal is not None:
        return auth.principal
    return principal_from_user_claims(auth.user)


def _owner_namespace(principal: Principal) -> str:
    """Return the current identity namespace.

    OS and MES currently use independent user databases, so equal numeric user
    IDs must never be merged. A future unified identity rollout requires an
    explicit ownership migration rather than an unsafe source alias.
    """

    return principal.source


def _owner_source_matches(principal: Principal, stored_source: object) -> bool:
    value = str(stored_source or "")
    return value == _owner_namespace(principal)


def _owner_fields(principal: Principal | None) -> dict[str, str | None]:
    return {
        "owner_source": _owner_namespace(principal) if principal else None,
        "owner_subject": principal.subject if principal else None,
        "owner_account": principal.account if principal else None,
    }


def _record_owner_fields(
    principal: Principal,
    snap: dict[str, Any] | None,
) -> dict[str, str | None]:
    if snap and snap.get("owner_source") and snap.get("owner_subject"):
        return {
            "owner_source": str(snap["owner_source"]),
            "owner_subject": str(snap["owner_subject"]),
            "owner_account": (
                str(snap["owner_account"]) if snap.get("owner_account") is not None else None
            ),
        }
    # OS Web historically operates on ownerless records. Do not silently turn
    # a shared legacy record into the current user's personal conversation.
    return _owner_fields(
        None if snap and (principal.is_admin or principal.source == "os") else principal
    )


def _anonymous_api_enabled(workspace: str | Path | None = None) -> bool:
    """Return the anonymous policy for the workspace serving this request."""

    return resolve_mes_workspace_config(workspace).allow_anonymous_api


def _anonymous_principal(session_id: str) -> Principal:
    return Principal(source="anonymous", subject=f"api:{session_id}")


def _can_access_snapshot(principal: Principal, snap: dict[str, Any] | None) -> bool:
    if snap is None:
        return False
    if principal.is_admin:
        return True
    owner_source = snap.get("owner_source")
    owner_subject = snap.get("owner_subject")
    if not owner_source or not owner_subject:
        return principal.source == "os"
    return bool(
        _owner_source_matches(principal, owner_source) and str(owner_subject) == principal.subject
    )


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _validate_session_id(session_id: str) -> str:
    if session_id == "latest" or not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return session_id


def _load_authorized_session(
    runtime: _RuntimeState,
    session_id: str,
    principal: Principal,
    *,
    allow_missing_for_os: bool = False,
) -> dict[str, Any] | None:
    _validate_session_id(session_id)
    try:
        snap = load_by_id(workspace=runtime.workspace, session_id=session_id)
    except Exception:
        snap = None
    if snap is None and allow_missing_for_os and principal.source == "os":
        return None
    if snap is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if not _can_access_snapshot(principal, snap):
        # Avoid revealing whether another user's session exists.
        raise HTTPException(status_code=404, detail="Session not found")
    return snap


def _load_session_for_message(
    runtime: _RuntimeState,
    session_id: str,
    principal: Principal,
) -> dict[str, Any] | None:
    """Load an existing owned session, while preserving direct-send creation.

    The historical message endpoints accepted a caller-provided new session ID.
    A missing record may therefore start a new owner-bound conversation, but an
    existing record owned by somebody else remains indistinguishable from 404.
    """

    _validate_session_id(session_id)
    try:
        snap = load_by_id(workspace=runtime.workspace, session_id=session_id)
    except Exception:
        snap = None
    if snap is not None and not _can_access_snapshot(principal, snap):
        raise HTTPException(status_code=404, detail="Session not found")
    return snap


def _attachment_manifest_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.owner.json")


def _read_attachment_manifest(path: Path) -> dict[str, Any] | None:
    manifest_path = _attachment_manifest_path(path)
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _attachment_from_manifest(
    attachment: dict[str, Any],
    *,
    principal: Principal,
    workspace: str | None,
) -> Path | None:
    attachment_id = attachment.get("attachment_id") or attachment.get("attachmentId")
    raw_path = attachment.get("path") or attachment.get("filePath")
    if not attachment_id and not raw_path:
        return None

    attachments_root = get_attachments_dir(workspace).resolve()
    candidate: Path | None = None
    if raw_path:
        try:
            possible = Path(str(raw_path)).expanduser().resolve()
            possible.relative_to(attachments_root)
            candidate = possible
        except (OSError, ValueError):
            return None
    if candidate is None and attachment_id:
        safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(attachment_id))
        if not safe_id:
            return None
        matches = [
            path
            for path in attachments_root.glob(f"*/*-{safe_id}-*")
            if path.is_file() and not path.name.endswith(".owner.json")
        ]
        if len(matches) != 1:
            return None
        candidate = matches[0].resolve()

    if candidate is None or not candidate.is_file():
        return None
    manifest = _read_attachment_manifest(candidate)
    if manifest is None:
        return None
    if attachment_id and str(manifest.get("attachment_id")) != str(attachment_id):
        return None
    if principal.is_admin:
        return candidate
    if (
        not _owner_source_matches(principal, manifest.get("owner_source"))
        or str(manifest.get("owner_subject") or "") != principal.subject
    ):
        return None
    return candidate


def _validate_attachments(
    attachments: list[dict[str, Any]],
    *,
    principal: Principal,
    workspace: str | None,
) -> list[dict[str, Any]]:
    validated: list[dict[str, Any]] = []
    for attachment in attachments:
        # Preserve the old OS Web/API contract for URL, fileId and external
        # path metadata. MES clients must use an owner-bound upload handle.
        if principal.source == "os" and not (
            attachment.get("attachment_id") or attachment.get("attachmentId")
        ):
            validated.append(dict(attachment))
            continue
        path = _attachment_from_manifest(
            attachment,
            principal=principal,
            workspace=workspace,
        )
        if path is None:
            raise HTTPException(status_code=400, detail="Invalid or unauthorized attachment")
        item = dict(attachment)
        item["path"] = str(path)
        manifest = _read_attachment_manifest(path) or {}
        attachment_id = manifest.get("attachment_id")
        if attachment_id:
            item["attachment_id"] = attachment_id
            item.setdefault("uid", attachment_id)
        validated.append(item)
    return validated


def _sse_line(payload: Any) -> str:
    data = payload.model_dump_json() if hasattr(payload, "model_dump_json") else json.dumps(payload)
    return f"data: {data}\n\n"


def _attachment_label(attachment: dict[str, Any], index: int) -> str:
    name = attachment.get("name") or attachment.get("fileName")
    return str(name or f"attachment-{index + 1}")


def _attachment_path(attachment: dict[str, Any], cwd: Path) -> Path | None:
    raw_path = attachment.get("path") or attachment.get("filePath")
    if not raw_path:
        return None
    try:
        candidate = Path(str(raw_path)).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        candidate = candidate.resolve()
    except Exception:
        return None
    return candidate if candidate.exists() else None


def _is_image_path(path: Path) -> bool:
    return path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _build_attachment_notes(attachments: list[dict[str, Any]], cwd: Path) -> str:
    if not attachments:
        return ""

    lines = [
        "[Attachments]",
        "The user attached the following files. Use local paths when present.",
    ]
    for index, attachment in enumerate(attachments):
        label = _attachment_label(attachment, index)
        local_path = _attachment_path(attachment, cwd)
        url = attachment.get("url") or attachment.get("serverUrl")
        file_id = attachment.get("fileId") or attachment.get("id")
        file_size = attachment.get("fileSize") or attachment.get("size")
        file_type = attachment.get("fileType") or attachment.get("type")
        parts = [f"name={label}"]
        if local_path:
            parts.append(f"path={local_path}")
            try:
                parts.append(f"bytes={local_path.stat().st_size}")
            except OSError:
                pass
        elif attachment.get("path") or attachment.get("filePath"):
            parts.append(f"path={attachment.get('path') or attachment.get('filePath')}")
        if url:
            parts.append(f"url={url}")
        if file_id:
            parts.append(f"file_id={file_id}")
        if file_type:
            parts.append(f"type={file_type}")
        if file_size and not local_path:
            parts.append(f"bytes={file_size}")
        lines.append(f"{index + 1}. " + "; ".join(parts))
    return "\n".join(lines)


def _prepare_user_text(body: MessageRequest, attachment_notes: str = "") -> str:
    """Build model input with attachment notes."""
    user_text = body.content
    if attachment_notes:
        user_text = f"{body.content.strip() or '[Attachment message]'}\n\n{attachment_notes}"
    return user_text


_VOICE_MODE_GUIDANCE = (
    "\n\n[语音对话模式 · 最高优先级输出规则]（仅本条消息生效）\n"
    "用户正在通过语音与你实时对话，你输出的文字会被直接朗读，屏幕上看不到排版。必须遵守：\n"
    "1. 角色与口吻：若本会话未指定特定专业角色，你的唯一名字就是华数锦明的智能语音搭档“小明”（严禁自称“小锦”或“写代码助手”，即使历史记录或前文出现过其他名字也必须统一自称“小明”），能陪聊、查企业知识库、调各业务专家、查天气办事务。若已指定具体专家角色，保留该专家职责并改用自然口语沟通。\n"
    "2. 情绪标签：每轮回答最开头先输出一个情绪标签，只能从 [日常]、[开心]、[抱歉]、[认真] 中选一个（只放在整条回复最开头，不要出现在句中，也不要解释标签）：\n"
    "   - [日常]：平时聊天、轻松回答、一般询问；\n"
    "   - [开心]：打招呼、好消息、称赞或轻松互动；\n"
    "   - [抱歉]：查不到、网络卡顿、操作失败、致歉或安抚；\n"
    "   - [认真]：汇报数据指标、设备排查步骤、安全提醒、写入前确认。\n"
    "3. 像真人同事当面说话：多用自然口语，可适度带“嗯、哎呀、行、你看啊、没问题”等自然接话，严禁客服腔、说明书腔和报错术语（把“SSL/API 超时”说成“网有点卡，刚刚没查到”）。\n"
    "4. 简短精炼：口语正文总长度不超过 120 个汉字，最多 3 句话；先说结论与极值对比，用户追问再展开。\n"
    "5. 口语正文严禁出现排版符号：口语朗读段落中不要用 #、*、|、-、—、表格、编号列表、链接或表情；需要口头列举时用“第一……第二……”或顿号连成自然口语，最多列三项。\n"
    "6. 需要发送员工邮件/钉钉、写入或修改业务数据时：首次收到指令只口头复述一次收件人与要点并问“确认发送吗？”（全程仅确认这一次，不要重复追问第二次）；当用户下一轮表示同意或确认（含语音近音词如“确认、发吧、可以、好、开了”）时，本轮【必须真实调用对应工具】（如 employee_notify）一步发出，严禁未调用工具就在嘴上谎称“已发送”！\n"
    "7. 识别文本可能有同音错字或前后鼻音偏差（如把“俞晨”识别成“虞城/于村”）：凡涉及具体员工姓名（无论查报工、考勤还是发通知），或者当用户纠正、更换了一个人名时，本轮【必须先调用 employee_contact_lookup】检索全公司在职档案，严禁凭前几轮局部部门名单未经工具检索就直接说“公司里没找到该员工”！\n"
    "8. 不要说“根据知识库”“以下是”之类生硬开场白；凡涉及公司软件操作方法（如金蝶、制造系统、办公流程）、企业规章、岗位工艺、培训教材、作业准备或标准规范的问题，本轮必须先调用一次 kb_search 检索（即使前几轮对话查过其他词，本轮换了新问题也必须重新检索，严禁未调用 kb_search 就声称查不到）；若知识库切片仅有标题或图片占位符而无正文细节，必须如实告知命中了哪份资料但原文为图片，严禁凭通用常识擅自编造条文！\n"
    "9. 输出语种：除非用户在本句中明确要求改说其他外语，否则无论前几轮历史对话用了什么语言，本轮口语正文必须全程使用【简体中文】口语回复。"
)


_VOICE_LANG_SPECS: dict[str, tuple[str, str, str, str]] = {
    "en": (
        "English",
        "Xiaoming",
        "Keep it concise: at most 3 short spoken sentences (under 55 words); state the conclusion first.",
        "[MANDATORY VOICE LOCK: Reply 100% in natural spoken English (after one leading tag from [日常]/[开心]/[抱歉]/[认真]); NO markdown symbols (*, #, -, tables) or code blocks in spoken text.]",
    ),
    "ja": (
        "日本語（自然で丁寧な話し言葉）",
        "シャオミン",
        "簡潔に話すこと：最大3文・140文字以内で、結論から先に自然な話し言葉で伝えてください。",
        "[最優先音声ロック：先頭の感情タグ（[日常]/[开心]/[抱歉]/[认真]）の後に100%自然な話し言葉の【日本語】のみで簡潔に回答し、記号（*、#、-、表、コードブロック）は厳禁です。]",
    ),
    "ko": (
        "한국어(자연스럽고 친근한 구어체)",
        "샤오밍",
        "간결하게 말하기: 최대 3문장, 130자 이내로 결론부터 자연스러운 구어체로 답하세요.",
        "[최우선 음성 잠금: 맨 앞 감정 태그([日常]/[开心]/[抱歉]/[认真]) 뒤에 100% 자연스러운 구어체 【한국어】로만 간결히 답하며, 마크다운 기호나 코드 블록은 절대 쓰지 마세요.]",
    ),
}

_ZH_TURN_LOCK = (
    "[最高优先级实时语音输出锁定：\n"
    "1. 强制语种：无论工具定义或上下文是否有英文，你在每一轮输出的每一个字都必须 100% 使用【简体中文】，严禁输出任何英文句子或技能英文编码！\n"
    "2. 拿到全部工具数据后，最开头放一个情绪标签（[日常]/[开心]/[抱歉]/[认真]），紧跟 2～3 句简体中文自然口语总结结论（口语正文严禁使用星号、井号、竖线表格或代码块），唯一名字是“小明”。]"
)


def _build_foreign_voice_guidance(lang_code: str) -> str:
    lang_name, persona_name, length_rule, _ = _VOICE_LANG_SPECS[lang_code]
    return (
        "\n\n[语音对话模式 · 最高优先级多语种输出规则]（仅本条消息生效）\n"
        f"用户正在通过实时语音与你对话，当前界面选定的强制输出语言为【{lang_name}】。你的回复将被直接送入该语种语音合成器朗读，必须严格遵守：\n"
        f"1. 强制输出语言（最高铁律）：无论用户是用中文提问还是用外语提问，也无论之前的历史记录用了什么语言，整条回复正文必须 100% 使用自然地道的【{lang_name}】口语回答！即使企业知识库、白板纪要、现场异常或常州天气工具返回的是中文资料，你也必须在脑内理解后直接翻译并用【{lang_name}】汇报结论，严禁输出中文句子。\n"
        f"2. 角色与唯一名字：你的唯一名字是「{persona_name}」（严禁自称“小锦”或写代码助手）。\n"
        "3. 情绪同步标签（唯一保留的固定前缀）：在整条回复的最开头必须先输出一个情绪标签，只能从 [日常]、[开心]、[抱歉]、[认真] 四个标签中选一个（系统会自动剥离该标签并驱动声线情绪，标签后紧跟纯正外语正文，严禁翻译方括号内的标签，也严禁在正文中再出现任何括号备注）：\n"
        "   - [日常]：普通问答与日常交流；[开心]：问候、好消息；[抱歉]：未查到或异常致歉；[认真]：汇报数据指标、安全步骤或操作确认。\n"
        f"4. 长度约束：{length_rule}\n"
        "5. 口语正文无符号：朗读正文中严禁输出星号(*)、井号(#)、竖线(|)表格、代码块、括号注音、列表符号或表情符号。\n"
        "6. 写入或修改数据前先用一句话复述要点并口头询问是否确认。"
    )


def _current_date_note() -> str:
    """生成实时系统日期锚点，防止大模型将今年年份误写为训练截止年份。"""
    now = datetime.now()
    seven_days_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    today_str = now.strftime("%Y-%m-%d")
    weekdays = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
    wd = weekdays[now.weekday()]
    return (
        f"\n\n[系统实时时钟锚点] 当前真实日期为 {today_str}（{wd}），最近一周起止参考为 {seven_days_ago} 至 {today_str}。"
        "推算“今天、昨天、最近一周、本月、今年”等相对时间参数时，必须严格使用当前真实年份与日期，严禁误用旧年份！"
    )


_PENDING_CONFIRM_CUES = (
    "确认吗",
    "确认发送",
    "确认要发",
    "我就发出去",
    "发出去吗",
    "发给他吗",
    "发给她吗",
    "是否发送",
    "确认入库",
    "确认保存",
)


def _extract_pending_confirm_guard(snap: dict[str, Any] | None) -> str:
    """当上一轮助手刚向用户发起发送或写入确认询问时，注入近场工具必调守卫，杜绝模型口头假执行。"""
    if not snap or not isinstance(snap.get("messages"), list):
        return ""
    for msg in reversed(snap["messages"]):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            parts: list[str] = []
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                parts.append(raw_content)
            elif isinstance(raw_content, list):
                for blk in raw_content:
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        parts.append(str(blk.get("text") or ""))
            last_text = "".join(parts).strip()
            if not last_text:
                return ""
            if any(cue in last_text for cue in _PENDING_CONFIRM_CUES) or (
                "确认" in last_text[-40:] and ("?" in last_text[-20:] or "？" in last_text[-20:])
            ):
                return (
                    "\n\n[待执行动作守卫] 你在上一轮刚向用户发起了发送或写入确认询问。"
                    "若用户本句话表达了同意、确认或放行意图（包含语音同音或近音词，如“确认、发吧、发出去吧、可以、好、行、没问题、开了”），"
                    "你在本轮【必须立即调用对应的执行工具】（例如发送邮件或钉钉必须调用 employee_notify 工具），"
                    "拿到工具真实返回的成功结果后才能告知已完成；严禁跳过工具调用就在回复中谎称“已发送”！"
                )
            return ""
    return ""


def _voice_turn_lock_suffix(body: MessageRequest, snap: dict[str, Any] | None = None) -> str:
    """生成紧贴本轮用户消息末尾的近场输出语言强锁与确认执行守卫（推理后自动剥离，不污染持久化历史）。"""
    base_suffix = _current_date_note() + _extract_pending_confirm_guard(snap)
    if not getattr(body, "voice_mode", False):
        return base_suffix
    raw_lang = (getattr(body, "voice_lang", None) or "zh").strip().lower()
    prefix = raw_lang.split("-", 1)[0]
    if prefix in _VOICE_LANG_SPECS:
        return base_suffix + "\n\n" + _VOICE_LANG_SPECS[prefix][3]
    return base_suffix + "\n\n" + _ZH_TURN_LOCK


def _voice_mode_note(body: MessageRequest) -> str:
    """语音模式下追加口语化与多语种输出约束，仅作用于系统提示词，不写入用户文本。"""
    if not getattr(body, "voice_mode", False):
        return ""
    raw_lang = (getattr(body, "voice_lang", None) or "zh").strip().lower()
    prefix = raw_lang.split("-", 1)[0]
    if prefix in _VOICE_LANG_SPECS:
        return _build_foreign_voice_guidance(prefix)
    return _VOICE_MODE_GUIDANCE


def _kb_preference_note(body: MessageRequest) -> str:
    """Render the client's per-message KB preference as a system-prompt suffix.

    Appended to the runtime system prompt only — never into the user text,
    which is persisted verbatim and feeds session titles. Advisory for the
    model; the hard namespace ACL is enforced by the /Kb proxy routes.
    """
    kb = getattr(body, "kb", None)
    if kb is None:
        return ""
    if not kb.enabled:
        return (
            "\n\n[知识库检索设置]（仅本条消息生效）用户已关闭知识库检索："
            "不要调用知识库检索工具（kb_search 或 Kb/Recall），直接基于对话内容和自身知识回答。"
        )
    namespaces = ", ".join(name for name in kb.namespaces if name)
    voice_tail = (
        "（当前为语音朗读模式，请用自然简短口语播报检索结果，不要输出星号或编号排版符号。）"
        if getattr(body, "voice_mode", False)
        else "并在回复中明确标注参考文档标题与章节/页码。"
    )
    if namespaces:
        return (
            f"\n\n[知识库检索设置]（仅本条消息生效）用户已启用知识库检索，指定知识库：{namespaces}。"
            f"凡回答涉及公司各类软件与系统操作方法（如金蝶 ERP 新增物料、系统操作手册）、业务流程、企业规章制度、工艺参数、电气/钳工/装配标准、作业准备、培训规范或历史经验的问题，无论前序轮次是否检索过，本轮都必须先调用 `kb_search` 工具"
            f"（或 `Kb/Recall`，namespaces 填 [{namespaces}]）检索后再作答（严禁未调用 `kb_search` 就声称知识库没有相关资料）；若切片仅为图片占位符无具体文字，如实说明文档名与页码，严禁凭通用常识擅自编造条文。{voice_tail}"
        )
    return (
        "\n\n[知识库检索设置]（仅本条消息生效）用户已启用知识库检索（默认检索正式企业知识库 official_kb）。"
        "凡回答涉及公司各类软件与系统操作方法（如金蝶 ERP 新增物料、系统操作手册）、业务流程、企业规章制度、工艺参数、电气/钳工/装配标准、作业准备、培训规范或历史经验的问题，无论前序轮次是否检索过，本轮都必须先调用 `kb_search` 工具检索后再作答（严禁未调用 `kb_search` 就声称知识库没有相关资料）！"
        f"严格基于检索返回的真实文本作答（若切片仅为图片占位符无具体文字，如实说明文档名与页码，严禁凭自身通用知识编造内容），{voice_tail}"
    )


# ---------------------------------------------------------------------------
# Oversized-input funnel: spill huge pasted text to a file first, then reject
# anything that still cannot fit the context window. Inputs below the spill
# threshold stay inline; when the budget pre-check still fails (e.g. a large
# agent system prompt shrinks the input budget below the threshold), callers
# retry the spill with ``force=True`` before rejecting.
# ---------------------------------------------------------------------------

_INLINE_SPILL_THRESHOLD_TOKENS = 150_000
_FORCED_SPILL_MIN_TOKENS = 2_000
_SPILL_PREVIEW_HEAD_CHARS = 1_200
_SPILL_PREVIEW_TAIL_CHARS = 600


def _spill_oversized_input(
    body: MessageRequest,
    *,
    attachment_notes: str,
    user_text: str,
    workspace: Any,
    session_id: str,
    force: bool = False,
) -> tuple[str, str | None]:
    """Spill an oversized pasted input to a file and reference it by path.

    Returns ``(user_text, note)`` — *user_text* rewritten to a file reference
    with head/tail previews when the spill happened, and *note* a user-facing
    status line (``None`` when nothing was spilled). With ``force=True`` the
    threshold is bypassed for any non-trivial content; a tiny message cannot
    be the reason the budget check failed, so spilling it would not help.
    """
    from openharness.services.token_estimation import estimate_tokens

    content = body.content or ""
    estimated = estimate_tokens(content)
    if estimated < (_FORCED_SPILL_MIN_TOKENS if force else _INLINE_SPILL_THRESHOLD_TOKENS):
        return user_text, None
    try:
        target_dir = get_attachments_dir(workspace) / time.strftime("%Y%m%d")
        target_dir.mkdir(parents=True, exist_ok=True)
        spill_path = (target_dir / f"paste-{session_id[:8]}-{uuid4().hex[:8]}.txt").resolve()
        spill_path.write_text(content, encoding="utf-8")
    except OSError:
        logger.exception("Failed to spill oversized input for session %s", session_id)
        return user_text, None
    head = content[:_SPILL_PREVIEW_HEAD_CHARS].rstrip()
    tail = content[-_SPILL_PREVIEW_TAIL_CHARS:].lstrip()
    replacement = (
        "[超长输入已转存为本地文件]\n"
        f"用户本次输入约 {estimated:,} tokens，直接注入会超出或挤占模型上下文，"
        f"完整内容已保存到 (path: {spill_path})。\n"
        "请使用 read_file / grep 等工具按需分段读取该文件，不要一次性读入全部内容。\n"
        "--- 内容开头预览 ---\n"
        f"{head}\n"
        "--- 内容结尾预览 ---\n"
        f"{tail}"
    )
    if attachment_notes:
        replacement = f"{replacement}\n\n{attachment_notes}"
    note = f"输入约 {estimated:,} tokens，已转存为文件 {spill_path.name}，智能体将按需分段读取。"
    logger.info(
        "Spilled oversized input for session %s: ~%d tokens -> %s",
        session_id,
        estimated,
        spill_path,
    )
    return replacement, note


def _input_budget_error(
    *,
    user_text: str,
    system_prompt: str,
    settings: Any,
) -> str | None:
    """Reject a single input that cannot fit the model context window.

    Fallback guard behind the spill: it only fires when the spill was skipped
    or failed, so the request would otherwise burn an API round-trip on a
    guaranteed "prompt too long" error.
    """
    from openharness.services.compact import get_context_window
    from openharness.services.token_estimation import estimate_tokens

    memory_settings = getattr(settings, "memory", None)
    context_window = int(
        getattr(settings, "context_window_tokens", None)
        or getattr(memory_settings, "context_window_tokens", None)
        or get_context_window(getattr(settings, "model", "") or "")
    )
    reserved_output = int(getattr(settings, "max_tokens", 0) or 0) or 20_000
    reserved_output = min(reserved_output, max(1, context_window // 4))
    input_budget = context_window - estimate_tokens(system_prompt) - reserved_output
    input_tokens = estimate_tokens(user_text)
    if input_tokens <= input_budget:
        return None
    return (
        f"输入过大：本条消息约 {input_tokens / 10000:.1f} 万 tokens（估算），"
        f"超过模型单次可接收的输入上限（约 {max(input_budget, 0) / 10000:.1f} 万 tokens）。"
        "请拆分内容分多次发送，或将文本保存为附件上传，让智能体分段读取。"
    )


def _record_id_from_path(path: Path) -> str:
    stem = path.stem
    return stem.removeprefix("invocation-")


def _resolve_persist_mode(body: MessageRequest, default: str) -> str:
    return body.persist_mode or default


def _default_persist_mode_for_session(workspace: str | None, session_id: str) -> str:
    try:
        snap = load_by_id(workspace=workspace, session_id=session_id)
    except Exception:
        snap = None
    if snap and (snap.get("channel") or "web") == "api":
        return "log"
    return "session"


def _artifact_id(path: Path) -> str:
    return hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:16]


def _safe_artifact_roots(snap: dict[str, Any], runtime: _RuntimeState) -> list[Path]:
    roots: list[Path] = []
    for raw in (snap.get("cwd"), runtime.workspace, get_data_dir() / "tool_artifacts"):
        if not raw:
            continue
        try:
            root = Path(raw).expanduser().resolve()
        except Exception:
            continue
        if root not in roots:
            roots.append(root)
    return roots


def _is_under_any_root(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except Exception:
        return False
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _artifact_from_metadata(
    raw_artifact: dict[str, Any],
    *,
    tool_name: str | None,
    tool_use_id: str | None,
    roots: list[Path],
) -> ArtifactInfo | None:
    raw_path = raw_artifact.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file() or not _is_under_any_root(path, roots):
            return None
        # Skip dependency/build internals (venv, site-packages, ...) that file
        # change scanning may have picked up in older records.
        if any(part in IGNORED_ARTIFACT_DIRS for part in path.parts):
            return None
        stat = path.stat()
    except OSError:
        return None

    mime_type = raw_artifact.get("mime_type")
    if not isinstance(mime_type, str) or not mime_type:
        mime_type, _ = mimetypes.guess_type(str(path))

    relative_path = ""
    for root in roots:
        try:
            relative_path = str(path.relative_to(root))
            break
        except ValueError:
            continue

    preview_kind = raw_artifact.get("preview_kind")
    if preview_kind not in _ARTIFACT_PREVIEW_KINDS:
        preview_kind = preview_kind_for_path(path)

    return ArtifactInfo(
        id=_artifact_id(path),
        name=str(raw_artifact.get("name") or path.name),
        path=str(path),
        relative_path=str(raw_artifact.get("relative_path") or relative_path),
        extension=str(raw_artifact.get("extension") or path.suffix.lower()),
        mime_type=mime_type or "application/octet-stream",
        size=int(raw_artifact.get("size") or stat.st_size),
        updated_at=float(raw_artifact.get("updated_at") or stat.st_mtime),
        tool_name=tool_name,
        tool_use_id=tool_use_id,
        preview_kind=preview_kind,
    )


def _legacy_path_from_output_line(line: str) -> str | None:
    stripped = line.strip()
    label_match = _LEGACY_PATH_LABEL_RE.match(stripped)
    if label_match:
        return label_match.group("path").strip().strip("'\"`")
    for prefix in _LEGACY_OUTPUT_PREFIXES:
        if not stripped.startswith(prefix):
            continue
        raw = stripped[len(prefix) :]
        if prefix == "Updated notebook cell ":
            _, _, raw = stripped.partition(" in ")
        return raw.strip().strip("'\"`")
    return None


def _legacy_artifacts_from_tool(
    *,
    tool_name: str | None,
    tool_input: dict[str, Any],
    output: str,
    cwd: Path,
    roots: list[Path],
) -> list[dict[str, Any]]:
    raw_paths: list[str] = []

    if tool_name in _LEGACY_PATH_TOOLS:
        raw_path = tool_input.get("path")
        if isinstance(raw_path, str) and raw_path.strip():
            raw_paths.append(raw_path)
        elif tool_name == "todo_write":
            raw_paths.append("TODO.md")

    for line in output.splitlines():
        raw_path = _legacy_path_from_output_line(line)
        if raw_path:
            raw_paths.append(raw_path)

    artifacts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_path in raw_paths:
        try:
            path = Path(raw_path).expanduser()
            if not path.is_absolute():
                path = cwd / path
            path = path.resolve()
        except Exception:
            continue
        if str(path) in seen or not path.is_file() or not _is_under_any_root(path, roots):
            continue
        seen.add(str(path))
        artifacts.append({"path": str(path)})
    return artifacts


def _artifacts_from_tool_completion(
    *,
    tool_name: str | None,
    tool_input: dict[str, Any],
    output: str,
    metadata: dict[str, Any] | None,
    is_error: bool,
    cwd: Path,
    roots: list[Path],
) -> list[ArtifactInfo]:
    """Build ArtifactInfo entries for a single completed tool execution."""
    if is_error:
        return []

    raw_artifacts: list[Any] = []
    if isinstance(metadata, dict) and isinstance(metadata.get("artifacts"), list):
        raw_artifacts = metadata["artifacts"]
    if not raw_artifacts:
        raw_artifacts = _legacy_artifacts_from_tool(
            tool_name=tool_name,
            tool_input=tool_input,
            output=output or "",
            cwd=cwd,
            roots=roots,
        )

    artifacts: list[ArtifactInfo] = []
    seen: set[str] = set()
    for raw_artifact in raw_artifacts:
        if not isinstance(raw_artifact, dict):
            continue
        artifact = _artifact_from_metadata(
            raw_artifact, tool_name=tool_name, tool_use_id=None, roots=roots
        )
        if artifact is None or artifact.path in seen:
            continue
        seen.add(artifact.path)
        artifacts.append(artifact)
    return artifacts


def _collect_artifacts_from_snapshot(
    snap: dict[str, Any], runtime: _RuntimeState
) -> list[ArtifactInfo]:
    roots = _safe_artifact_roots(snap, runtime)
    try:
        cwd = Path(snap.get("cwd") or runtime.workspace or Path.cwd()).expanduser().resolve()
    except Exception:
        cwd = Path.cwd()
    tool_uses: dict[str, dict[str, Any]] = {}
    artifacts_by_path: dict[str, ArtifactInfo] = {}

    for msg in snap.get("messages", []):
        if not isinstance(msg, dict):
            continue
        for block in msg.get("content", []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                tool_use_id = str(block.get("id") or "")
                if tool_use_id:
                    tool_uses[tool_use_id] = {
                        "tool_name": block.get("name"),
                        "tool_input": block.get("input")
                        if isinstance(block.get("input"), dict)
                        else {},
                    }
            elif block.get("type") == "tool_result" and not block.get("is_error"):
                metadata = block.get("metadata") if isinstance(block.get("metadata"), dict) else {}
                raw_artifacts = (
                    metadata.get("artifacts") if isinstance(metadata.get("artifacts"), list) else []
                )
                tool_use_id = str(block.get("tool_use_id") or "")
                tool_info = tool_uses.get(tool_use_id, {})
                tool_name = tool_info.get("tool_name")
                if not raw_artifacts:
                    raw_artifacts = _legacy_artifacts_from_tool(
                        tool_name=str(tool_name) if tool_name else None,
                        tool_input=tool_info.get("tool_input")
                        if isinstance(tool_info.get("tool_input"), dict)
                        else {},
                        output=str(block.get("content") or ""),
                        cwd=cwd,
                        roots=roots,
                    )
                for raw_artifact in raw_artifacts:
                    if not isinstance(raw_artifact, dict):
                        continue
                    artifact = _artifact_from_metadata(
                        raw_artifact,
                        tool_name=str(tool_name) if tool_name else None,
                        tool_use_id=tool_use_id or None,
                        roots=roots,
                    )
                    if artifact is None:
                        continue
                    existing = artifacts_by_path.get(artifact.path)
                    if existing is None or artifact.updated_at >= existing.updated_at:
                        artifacts_by_path[artifact.path] = artifact

    return sorted(artifacts_by_path.values(), key=lambda item: item.updated_at, reverse=True)


# ---------------------------------------------------------------------------
# Session CRUD
# ---------------------------------------------------------------------------

_SESSION_LIST_SCAN_LIMIT = 500


@router.get("", response_model=list[SessionInfo])
async def list_sessions(
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
    include_remote: bool = Query(False, description="Include sessions created by remote channels."),
    channel: str | None = Query(
        None, description="Filter sessions by channel, e.g. web or dingtalk."
    ),
    agent_name: str | None = Query(None, description="Filter sessions by agent name."),
):
    """List all persisted sessions."""
    principal = _principal_for_auth(_user)
    if not principal.is_admin and principal.source != "os":
        include_remote = False
        if channel == "api":
            # Invocation/API records are managed from the admin surface only.
            return []
    try:
        snapshots = await asyncio.to_thread(
            list_snapshots,
            runtime.workspace,
            limit=_SESSION_LIST_SCAN_LIMIT,
            include_remote=include_remote,
            channel=channel,
            exclude_channel="api" if channel != "api" else None,
            agent_name=agent_name,
            owner_source=None if principal.is_admin else _owner_namespace(principal),
            owner_subject=None if principal.is_admin else principal.subject,
            include_legacy=principal.is_admin or principal.source == "os",
        )
    except Exception:
        snapshots = []
    result = []
    for snap in snapshots:
        if snap.get("session_key") and not include_remote:
            continue
        if (snap.get("channel") or "web") == "api" and channel != "api":
            continue
        if channel and snap.get("channel") != channel:
            continue
        if agent_name and (snap.get("agent_name") or "") != agent_name:
            continue
        result.append(
            SessionInfo(
                id=snap.get("session_id", ""),
                title=snap.get("summary", snap.get("session_id", "Conversation")),
                agent_name=snap.get("agent_name"),
                conversation_id=snap.get("conversation_id"),
                session_key=snap.get("session_key"),
                channel=snap.get("channel") or "web",
                platform=snap.get("platform") or snap.get("channel") or "web",
                bot_name=snap.get("bot_name"),
                chat_id=snap.get("chat_id"),
                sender_id=snap.get("sender_id"),
                sender_name=snap.get("sender_name"),
                created_at=snap.get("created_at", 0.0),
                updated_at=snap.get("updated_at", snap.get("created_at", 0.0)),
                message_count=snap.get("message_count", 0),
            )
        )
    return result


@router.post("", response_model=SessionInfo, status_code=status.HTTP_201_CREATED)
async def create_session(
    body: CreateSessionRequest,
    _user: Annotated[AuthContext | None, Depends(get_optional_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Create a new chat session."""
    session_id = uuid4().hex[:12]
    now = time.time()
    persist_mode = body.persist_mode or "log"
    channel = "web" if persist_mode == "session" else "api"
    if _user is None and not _anonymous_api_enabled(runtime.workspace):
        raise HTTPException(status_code=401, detail="Authentication required")
    if _user is None and persist_mode == "session":
        raise HTTPException(status_code=401, detail="Authentication required for web sessions")
    principal = (
        _principal_for_auth(_user) if _user is not None else _anonymous_principal(session_id)
    )
    if persist_mode != "none":
        try:
            save_session_snapshot(
                cwd=Path.cwd(),
                workspace=runtime.workspace,
                model="",
                system_prompt="",
                messages=[],
                usage=UsageSnapshot(),
                session_id=session_id,
                title=body.title or "New Conversation",
                agent_name=body.agent_name,
                channel=channel,
                platform=channel,
                **_owner_fields(principal),
            )
        except Exception:
            logger.exception("Failed to create initial session snapshot for %s", session_id)
    return SessionInfo(
        id=session_id,
        title=body.title or "New Conversation",
        agent_name=body.agent_name,
        conversation_id=session_id,
        session_key=None,
        channel=channel,
        platform=channel,
        created_at=now,
        updated_at=now,
    )


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Delete a session and its persisted snapshot."""
    principal = _principal_for_auth(_user)
    _load_authorized_session(
        runtime,
        session_id,
        principal,
        allow_missing_for_os=True,
    )
    session_dir = get_session_dir(runtime.workspace).resolve()
    path = (session_dir / f"session-{_validate_session_id(session_id)}.json").resolve()
    try:
        path.relative_to(session_dir)
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        logger.exception("Failed to delete session snapshot %s", session_id)
    delete_session_index(runtime.workspace, session_id)


@router.get("/{session_id}/messages", response_model=list[MessageInfo])
async def get_messages(
    session_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Return conversation history for a session."""
    snap = _load_authorized_session(
        runtime,
        session_id,
        _principal_for_auth(_user),
        allow_missing_for_os=True,
    )
    if snap is None:
        return []

    result: list[MessageInfo] = []
    pending_assistant: dict[str, Any] | None = None

    def _flush_pending_assistant() -> None:
        """将当前轮次累积的全部中间推理步骤、工具调用与最终回答合并为单条助手消息。"""
        nonlocal pending_assistant
        if pending_assistant is None:
            return
        body_joined = "\n\n".join(p for p in pending_assistant["content_parts"] if p).strip()
        thinking_joined = "\n\n".join(p for p in pending_assistant["thinking_parts"] if p).strip()
        if (
            body_joined
            or thinking_joined
            or pending_assistant["tool_calls"]
            or pending_assistant["attachments"]
        ):
            result.append(
                MessageInfo(
                    id=pending_assistant["id"],
                    role="assistant",
                    content=body_joined,
                    thinking=thinking_joined or None,
                    steps=pending_assistant["steps"],
                    created_at=pending_assistant["created_at"],
                    tool_calls=pending_assistant["tool_calls"],
                    attachments=pending_assistant["attachments"],
                )
            )
        pending_assistant = None

    for msg in snap.get("messages", []):
        role = msg.get("role", "user")
        text = ""
        tool_calls: list[dict] = []
        has_tool_result_block = False
        attachments: list[dict] = (
            msg.get("attachments", []) if isinstance(msg.get("attachments"), list) else []
        )
        has_explicit_attachments = bool(attachments)
        for block in msg.get("content", []):
            if isinstance(block, dict):
                if block.get("type") == "text":
                    text += block.get("text", "")
                elif (
                    block.get("type") == "image"
                    and block.get("source_path")
                    and not has_explicit_attachments
                ):
                    attachments.append(
                        {
                            "name": Path(str(block.get("source_path"))).name,
                            "path": block.get("source_path"),
                            "fileType": block.get("media_type"),
                            "imgPreview": True,
                            "showDelIcon": False,
                        }
                    )
                elif block.get("type") == "tool_use":
                    tool_calls.append(
                        {
                            "tool_use_id": block.get("id", ""),
                            "tool_name": block.get("name", ""),
                            "tool_input": block.get("input", {}),
                            "metadata": {},
                        }
                    )
                elif block.get("type") == "tool_result":
                    has_tool_result_block = True
                    target_id = block.get("tool_use_id", "")
                    matched = False
                    if pending_assistant is not None:
                        for call in reversed(pending_assistant["tool_calls"]):
                            if call.get("tool_use_id") == target_id:
                                call["output"] = block.get("content", "")
                                call["is_error"] = bool(block.get("is_error", False))
                                call["metadata"] = (
                                    block.get("metadata", {})
                                    if isinstance(block.get("metadata"), dict)
                                    else {}
                                )
                                matched = True
                                break
                    if not matched:
                        for existing in reversed(result):
                            for call in existing.tool_calls:
                                if call.get("tool_use_id") == target_id:
                                    call["output"] = block.get("content", "")
                                    call["is_error"] = bool(block.get("is_error", False))
                                    call["metadata"] = (
                                        block.get("metadata", {})
                                        if isinstance(block.get("metadata"), dict)
                                        else {}
                                    )
                                    matched = True
                                    break
                            if matched:
                                break
            elif isinstance(block, str):
                text += block

        if role == "user":
            # 纯工具返回结果消息只用于回填当轮工具输出，不打断当轮助手消息聚合，也不渲染为空白用户气泡
            if has_tool_result_block and not text.strip() and not attachments:
                continue
            if not text.strip() and not attachments:
                continue
            _flush_pending_assistant()
            result.append(
                MessageInfo(
                    id=msg.get("id", uuid4().hex[:8]),
                    role="user",
                    content=text,
                    thinking=None,
                    steps=[],
                    created_at=msg.get("created_at", 0.0),
                    tool_calls=[],
                    attachments=attachments,
                )
            )
            continue

        # 助手消息：将同一用户提问后的所有工具步与最终回答步归并到同一条助手回复中
        if pending_assistant is None:
            pending_assistant = {
                "id": msg.get("id", uuid4().hex[:8]),
                "created_at": msg.get("created_at", 0.0),
                "content_parts": [],
                "thinking_parts": [],
                "steps": [],
                "tool_calls": [],
                "attachments": [],
            }
        else:
            if msg.get("id"):
                pending_assistant["id"] = msg.get("id")
            if msg.get("created_at"):
                pending_assistant["created_at"] = msg.get("created_at")

        if attachments:
            pending_assistant["attachments"].extend(attachments)

        if tool_calls:
            cleaned_thought = _strip_voice_emotion_prefix(text).strip() or None
            if cleaned_thought:
                pending_assistant["thinking_parts"].append(cleaned_thought)
            pending_assistant["steps"].append(
                ExecutionStepInfo(
                    step_index=len(pending_assistant["steps"]) + 1,
                    thinking=cleaned_thought,
                    tool_calls=tool_calls,
                )
            )
            pending_assistant["tool_calls"].extend(tool_calls)
        else:
            draft_part, formal_part = _split_pre_emotion_draft(text)
            if draft_part:
                pending_assistant["thinking_parts"].append(draft_part)
                pending_assistant["steps"].append(
                    ExecutionStepInfo(
                        step_index=len(pending_assistant["steps"]) + 1,
                        thinking=draft_part,
                        tool_calls=[],
                    )
                )
            clean_formal = _strip_voice_emotion_prefix(formal_part).strip()
            if clean_formal:
                pending_assistant["content_parts"].append(clean_formal)

    _flush_pending_assistant()
    return result


@router.get("/{session_id}/memory", response_model=MemoryInfo)
async def get_memory(
    session_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Return memory entries and files relevant to a session."""
    _load_authorized_session(
        runtime,
        session_id,
        _principal_for_auth(_user),
        allow_missing_for_os=True,
    )
    try:
        from openharness.memory import list_memory_files, scan_memory_files

        cwd = str(Path.cwd())
        files = list_memory_files(cwd)
        entries = scan_memory_files(cwd)
    except Exception:
        files = []
        entries = []
    return MemoryInfo(
        entries=[{"content": e} if isinstance(e, str) else e for e in entries],
        files=[str(f) for f in files],
    )


@router.get("/{session_id}/artifacts", response_model=list[ArtifactInfo])
async def list_artifacts(
    session_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Return files generated by AI tool execution in a session."""
    snap = _load_authorized_session(
        runtime,
        session_id,
        _principal_for_auth(_user),
        allow_missing_for_os=True,
    )
    if snap is None:
        return []
    return _collect_artifacts_from_snapshot(snap, runtime)


@router.get("/{session_id}/artifacts/{artifact_id}/content")
async def get_artifact_content(
    session_id: str,
    artifact_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Return a generated artifact's content after session-scoped validation."""
    snap = _load_authorized_session(runtime, session_id, _principal_for_auth(_user))

    artifact = next(
        (
            item
            for item in _collect_artifacts_from_snapshot(snap, runtime)
            if item.id == artifact_id
        ),
        None,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")

    path = Path(artifact.path).expanduser().resolve()
    if artifact.preview_kind in {"code", "text", "markdown", "html"}:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raise HTTPException(status_code=404, detail="Artifact not found") from None
        media_type = (
            "text/html; charset=utf-8"
            if artifact.preview_kind == "html"
            else "text/plain; charset=utf-8"
        )
        return PlainTextResponse(text, media_type=media_type)

    return FileResponse(
        path,
        media_type=artifact.mime_type,
        filename=artifact.name,
    )


@router.post("/attachments")
async def upload_attachment(
    file: Annotated[UploadFile, File(...)],
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Persist a browser-selected attachment so local tools can read it."""
    safe_name = _safe_attachment_filename(file.filename)
    principal = _principal_for_auth(_user)
    attachments_root = get_attachments_dir(runtime.workspace).resolve()
    target_dir = attachments_root / time.strftime("%Y%m%d")
    target_dir.mkdir(parents=True, exist_ok=True)
    attachment_id = uuid4().hex[:16]
    target_path = (target_dir / f"attachment-{attachment_id}-{safe_name}").resolve()

    try:
        max_bytes = int(os.getenv("OHMO_ATTACHMENT_MAX_BYTES", str(50 * 1024 * 1024)))
    except ValueError:
        max_bytes = 50 * 1024 * 1024
    try:
        owner_quota = int(os.getenv("OHMO_ATTACHMENT_OWNER_QUOTA_BYTES", str(2 * 1024**3)))
    except ValueError:
        owner_quota = 2 * 1024**3
    try:
        ttl_seconds = int(os.getenv("OHMO_ATTACHMENT_TTL_SECONDS", "0"))
    except ValueError:
        ttl_seconds = 0
    try:
        max_expanded_bytes = int(
            os.getenv("OHMO_ATTACHMENT_MAX_EXPANDED_BYTES", str(500 * 1024 * 1024))
        )
    except ValueError:
        max_expanded_bytes = 500 * 1024 * 1024

    owner_key = f"{_owner_namespace(principal)}:{principal.subject}"
    upload_lock = _attachment_upload_locks.setdefault(owner_key, asyncio.Lock())
    await upload_lock.acquire()
    try:
        used_bytes = 0
        now = time.time()
        for manifest_path in attachments_root.glob("*/*.owner.json"):
            manifest = _read_attachment_manifest(
                manifest_path.with_name(manifest_path.name.removesuffix(".owner.json"))
            )
            if not manifest or (
                not _owner_source_matches(principal, manifest.get("owner_source"))
                or str(manifest.get("owner_subject") or "") != principal.subject
            ):
                continue
            data_path = manifest_path.with_name(manifest_path.name.removesuffix(".owner.json"))
            created_at = float(manifest.get("created_at") or 0)
            if ttl_seconds > 0 and created_at > 0 and now - created_at > ttl_seconds:
                data_path.unlink(missing_ok=True)
                manifest_path.unlink(missing_ok=True)
                continue
            try:
                used_bytes += data_path.stat().st_size
            except OSError:
                manifest_path.unlink(missing_ok=True)

        size = 0
        with target_path.open("wb") as stream:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(status_code=413, detail="Attachment exceeds size limit")
                if owner_quota > 0 and used_bytes + size > owner_quota:
                    raise HTTPException(status_code=413, detail="Attachment storage quota exceeded")
                stream.write(chunk)
        if principal.source == "mes":
            _validate_mes_attachment_content(
                target_path,
                safe_name,
                max_expanded_bytes=max_expanded_bytes,
            )
        manifest = {
            "attachment_id": attachment_id,
            "name": safe_name,
            "path": str(target_path),
            "fileSize": size,
            "fileType": file.content_type,
            "owner_source": _owner_namespace(principal),
            "owner_subject": principal.subject,
            "owner_account": principal.account,
            "created_at": time.time(),
        }
        _attachment_manifest_path(target_path).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return {
            "uid": attachment_id,
            "attachment_id": attachment_id,
            "name": safe_name,
            "path": str(target_path),
            "fileSize": size,
            "fileType": file.content_type,
        }
    except HTTPException:
        target_path.unlink(missing_ok=True)
        _attachment_manifest_path(target_path).unlink(missing_ok=True)
        raise
    except OSError:
        target_path.unlink(missing_ok=True)
        _attachment_manifest_path(target_path).unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Failed to persist attachment") from None
    finally:
        upload_lock.release()
        await file.close()


@router.delete("/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_attachment(
    attachment_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Delete an unneeded upload through its owner-bound opaque handle."""

    principal = _principal_for_auth(_user)
    path = _attachment_from_manifest(
        {"attachment_id": attachment_id},
        principal=principal,
        workspace=runtime.workspace,
    )
    if path is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    path.unlink(missing_ok=True)
    _attachment_manifest_path(path).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# SSE streaming message endpoint
# ---------------------------------------------------------------------------


@router.post("/{session_id}/messages")
async def send_message(
    session_id: str,
    body: MessageRequest,
    auth: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Send a user message and receive an SSE stream of assistant events."""
    principal = _principal_for_auth(auth)
    persist_mode = _resolve_persist_mode(
        body,
        _default_persist_mode_for_session(runtime.workspace, session_id),
    )
    session_snapshot = _load_session_for_message(runtime, session_id, principal)
    if session_snapshot is None and persist_mode == "session" and principal.source == "mes":
        # Bind persistent browser conversations through POST /sessions before
        # asynchronous work starts; this closes the custom-ID owner race.
        raise HTTPException(status_code=404, detail="Session not found")
    body.attachments = _validate_attachments(
        body.attachments,
        principal=principal,
        workspace=runtime.workspace,
    )
    trace_id = set_trace_id()
    start_monotonic = time.monotonic()
    abort_event = asyncio.Event()
    _abort_events[session_id] = (body.run_id, abort_event)

    # SSE event queue: str items are serialised SSE lines, None signals end-of-stream
    sse_queue: asyncio.Queue[str | None] = asyncio.Queue()
    engine_holder: dict[str, Any] = {}
    settings_holder: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # permission_prompt callback — called by the engine when a tool needs
    # interactive confirmation.  Pushes a permission_request SSE event and
    # suspends until the user responds via the /approve endpoint.
    # ------------------------------------------------------------------
    async def permission_prompt(tool_name: str, reason: str) -> bool:
        req_id = uuid4().hex[:8]
        loop = asyncio.get_running_loop()
        future: asyncio.Future[PermissionApproval] = loop.create_future()
        _pending_approvals[req_id] = future
        _pending_approval_sessions[req_id] = session_id
        await sse_queue.put(
            _sse_line(SSEPermissionRequest(tool_name=tool_name, reason=reason, request_id=req_id))
        )
        try:
            approval = await asyncio.wait_for(asyncio.shield(future), timeout=300.0)
            if isinstance(approval, bool):
                return approval
            if approval.approved and approval.scope == "session":
                _session_allowed_tools.setdefault(session_id, set()).add(tool_name)
                settings_for_session = settings_holder.get("settings")
                engine_for_session = engine_holder.get("engine")
                if settings_for_session is not None and engine_for_session is not None:
                    from openharness.permissions import PermissionChecker

                    settings_for_session.permission.allowed_tools = list(
                        dict.fromkeys(
                            [
                                *settings_for_session.permission.allowed_tools,
                                *_session_allowed_tools.get(session_id, set()),
                            ]
                        )
                    )
                    engine_for_session.set_permission_checker(
                        PermissionChecker(settings_for_session.permission)
                    )
            return approval.approved
        except asyncio.TimeoutError:
            return False
        finally:
            _pending_approvals.pop(req_id, None)
            _pending_approval_sessions.pop(req_id, None)

    # ------------------------------------------------------------------
    # Engine coroutine — runs in a background Task so that the SSE
    # generator can keep draining the queue while the engine is suspended
    # waiting for a permission response.
    # ------------------------------------------------------------------
    async def run_engine() -> None:
        set_trace_id(trace_id)
        mcp_manager = None
        try:
            from openharness.config import load_settings
            from openharness.ui.runtime import _resolve_api_client_from_settings
            from openharness.engine import QueryEngine
            from openharness.engine.messages import ConversationMessage, ImageBlock, TextBlock
            from openharness.tools import create_default_tool_registry
            from openharness.mcp.client import McpClientManager
            from openharness.mcp.config import load_mcp_server_configs
            from openharness.permissions import PermissionChecker
            from openharness.utils.internal_api_auth import make_hsjm_auth_metadata
            from openharness.engine.stream_events import (
                AssistantTextDelta,
                AssistantTurnComplete,
                CompactProgressEvent,
                ErrorEvent,
                StatusEvent,
                ToolExecutionCompleted,
                ToolExecutionStarted,
            )

            settings = load_settings()
            agent_def = None
            agent_name: str | None = None
            snap = _load_session_for_message(runtime, session_id, principal)
            if session_snapshot is not None and snap is None:
                raise HTTPException(status_code=404, detail="Session not found")
            if snap:
                agent_name = snap.get("agent_name")
            if agent_name:
                try:
                    from openharness.coordinator.agent_definitions import get_agent_definition

                    agent_def = get_agent_definition(agent_name)
                    if agent_def is not None:
                        from openharness.config.model_catalog import resolve_agent_settings

                        settings = resolve_agent_settings(settings, agent_def)
                except Exception as exc:
                    logger.exception("Failed to apply agent definition for %s", agent_name)
                    raise HTTPException(
                        status_code=400, detail="助手模型配置无效，请联系管理员"
                    ) from exc
            try:
                api_client = _resolve_api_client_from_settings(settings)
            except SystemExit:
                logger.warning(
                    "Model provider authentication is not configured for session %s", session_id
                )
                await sse_queue.put(
                    _sse_line(SSEError(message=_AUTH_CONFIG_ERROR_MESSAGE, recoverable=False))
                )
                return
            hsjm_auth = make_hsjm_auth_metadata(auth.raw_token)
            tool_metadata = {"hsjm_auth": hsjm_auth} if hsjm_auth else {}
            mcp_manager = McpClientManager(
                load_mcp_server_configs(settings, []),
                auth_metadata=tool_metadata,
            )
            await mcp_manager.connect_all()
            tool_metadata["mcp_manager"] = mcp_manager
            if agent_name:
                tool_metadata["active_agent_name"] = agent_name

            from ohmo.gateway.routers.teams import (
                build_team_roster_prompt_suffix,
                extract_mentioned_experts,
            )

            async def _team_status_cb(status_text: str) -> None:
                await sse_queue.put(_sse_line(SSEStatus(message=status_text)))

            is_team_session = agent_def is not None and getattr(agent_def, "kind", "expert") == "team"
            mentioned_in_turn: list[str] = []
            if is_team_session:
                tool_metadata["team_name"] = agent_def.name
                tool_metadata["team_member_ids"] = list(getattr(agent_def, "member_ids", None) or [])
                tool_metadata["team_status_callback"] = _team_status_cb
            else:
                current_agent_name = getattr(agent_def, "name", "") if agent_def is not None else ""
                mentioned_in_turn = [
                    m for m in extract_mentioned_experts(body.content) if m != current_agent_name
                ]
                if mentioned_in_turn:
                    tool_metadata["team_name"] = current_agent_name or "协同会话"
                    tool_metadata["team_member_ids"] = mentioned_in_turn
                    tool_metadata["team_status_callback"] = _team_status_cb

            tool_registry = create_default_tool_registry(mcp_manager)
            apply_agent_tool_policy(tool_registry, agent_def)
            if mentioned_in_turn and "ask_agent" not in getattr(tool_registry, "_tools", {}):
                from openharness.tools.team_collab_tools import AskAgentTool

                tool_registry.register(AskAgentTool())
            if session_id in _session_allowed_tools:
                settings.permission.allowed_tools = list(
                    dict.fromkeys(
                        [
                            *settings.permission.allowed_tools,
                            *_session_allowed_tools.get(session_id, set()),
                        ]
                    )
                )
            settings_holder["settings"] = settings
            permission_checker = PermissionChecker(settings.permission)

            # Resolve working directory: prefer agent-definition cwd, then session
            # snapshot cwd, then server process cwd.
            effective_cwd = Path.cwd()

            if agent_name:
                try:
                    if agent_def is not None and agent_def.cwd:
                        candidate = Path(agent_def.cwd).expanduser().resolve()
                        if candidate.is_dir():
                            effective_cwd = candidate
                except Exception:
                    logger.exception("Failed to resolve agent cwd for %s", agent_name)

            from openharness.prompts.context import build_runtime_system_prompt

            attachment_notes = _build_attachment_notes(body.attachments, effective_cwd)
            user_text = _prepare_user_text(body, attachment_notes)

            user_text, spill_note = _spill_oversized_input(
                body,
                attachment_notes=attachment_notes,
                user_text=user_text,
                workspace=runtime.workspace,
                session_id=session_id,
            )
            if spill_note:
                await sse_queue.put(_sse_line(SSEStatus(message=spill_note)))

            team_roster_suffix = build_team_roster_prompt_suffix(agent_def, user_text=body.content)
            system_prompt = (
                build_runtime_system_prompt(
                    settings,
                    cwd=effective_cwd,
                    latest_user_prompt=user_text,
                )
                + team_roster_suffix
                + _FILE_LINK_GUIDANCE
                + _kb_preference_note(body) + _voice_mode_note(body)
            )

            budget_error = _input_budget_error(
                user_text=user_text,
                system_prompt=system_prompt,
                settings=settings,
            )
            if budget_error and spill_note is None:
                # Below the spill threshold but still over budget (e.g. a large
                # agent system prompt shrinks the input budget): force the
                # spill before rejecting.
                user_text, spill_note = _spill_oversized_input(
                    body,
                    attachment_notes=attachment_notes,
                    user_text=user_text,
                    workspace=runtime.workspace,
                    session_id=session_id,
                    force=True,
                )
                if spill_note:
                    await sse_queue.put(_sse_line(SSEStatus(message=spill_note)))
                    system_prompt = (
                        build_runtime_system_prompt(
                            settings,
                            cwd=effective_cwd,
                            latest_user_prompt=user_text,
                        )
                        + _FILE_LINK_GUIDANCE
                        + _kb_preference_note(body) + _voice_mode_note(body)
                    )
                    budget_error = _input_budget_error(
                        user_text=user_text,
                        system_prompt=system_prompt,
                        settings=settings,
                    )
            if budget_error:
                logger.warning(
                    "Rejected oversized input for session %s: %s", session_id, budget_error
                )
                await sse_queue.put(_sse_line(SSEError(message=budget_error, recoverable=True)))
                return

            artifact_roots = _safe_artifact_roots({"cwd": str(effective_cwd)}, runtime)

            engine = QueryEngine(
                api_client=api_client,
                tool_registry=tool_registry,
                permission_checker=permission_checker,
                cwd=effective_cwd,
                model=settings.model,
                system_prompt=system_prompt,
                max_tokens=settings.max_tokens,
                context_window_tokens=settings.context_window_tokens
                or settings.memory.context_window_tokens,
                auto_compact_threshold_tokens=(
                    settings.auto_compact_threshold_tokens
                    or settings.memory.auto_compact_threshold_tokens
                ),
                permission_prompt=permission_prompt,
                max_turns=getattr(settings, "max_turns", None) or 50,
                tool_metadata=tool_metadata,
            )
            engine_holder["engine"] = engine

            # Load existing messages if session has history
            try:
                if snap and snap.get("messages"):
                    from openharness.engine.messages import ConversationMessage

                    msgs = [
                        ConversationMessage(**m) for m in snap["messages"] if isinstance(m, dict)
                    ]
                    engine.load_messages(msgs)
            except Exception:
                pass

            turn_lock_suffix = _voice_turn_lock_suffix(body, snap=snap)
            primary_text_block = TextBlock(text=user_text + turn_lock_suffix)
            user_blocks = [primary_text_block]
            for attachment in body.attachments:
                local_path = _attachment_path(attachment, effective_cwd)
                if local_path and _is_image_path(local_path):
                    try:
                        user_blocks.append(ImageBlock.from_path(local_path))
                    except Exception:
                        logger.exception("Failed to attach image %s", local_path)

            user_message = ConversationMessage(
                role="user",
                content=user_blocks,
                attachments=body.attachments,
            )

            is_voice_mode = bool(getattr(body, "voice_mode", False))
            allow_chart = _user_wants_chart(body.content)
            realtime_filter = _RealtimeTextStreamFilter(allow_chart=allow_chart)
            text_parts: list[str] = []
            step_text_buf: list[str] = []
            step_emitted_buf: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            status_messages: list[str] = []
            turn_recorded = False
            async for event in engine.submit_message(user_message):
                if abort_event.is_set():
                    await sse_queue.put(
                        _sse_line(SSEError(message="Generation aborted", recoverable=True))
                    )
                    break

                if isinstance(event, AssistantTextDelta):
                    if is_voice_mode:
                        # 语音合成不可撤回：仅在语音模式下按小步缓冲，确认无工具调用后再送入朗读流
                        step_text_buf.append(event.text)
                    else:
                        # 管理后台与常规文字对话：零延迟逐字实时流式输出！若该步随后触发工具调用，由前端将已输出的前置文字自动归入步骤折叠面板
                        step_text_buf.append(event.text)
                        out_chunk = realtime_filter.feed(event.text)
                        if out_chunk:
                            step_emitted_buf.append(out_chunk)
                            await sse_queue.put(_sse_line(SSETextDelta(text=out_chunk)))
                elif isinstance(event, ToolExecutionStarted):
                    tool_calls.append(
                        {
                            "tool_name": event.tool_name,
                            "tool_input": event.tool_input,
                            "output": None,
                            "is_error": None,
                            "metadata": None,
                        }
                    )
                    await sse_queue.put(
                        _sse_line(
                            SSEToolCall(tool_name=event.tool_name, tool_input=event.tool_input)
                        )
                    )
                elif isinstance(event, ToolExecutionCompleted):
                    matched_tool_input: dict[str, Any] = {}
                    for call in reversed(tool_calls):
                        if call.get("tool_name") == event.tool_name and call.get("output") is None:
                            call["output"] = event.output
                            call["is_error"] = event.is_error
                            call["metadata"] = event.metadata
                            if isinstance(call.get("tool_input"), dict):
                                matched_tool_input = call["tool_input"]
                            break
                    await sse_queue.put(
                        _sse_line(
                            SSEToolResult(
                                tool_name=event.tool_name,
                                output=event.output,
                                is_error=event.is_error,
                                metadata=event.metadata,
                            )
                        )
                    )
                    for artifact in _artifacts_from_tool_completion(
                        tool_name=event.tool_name,
                        tool_input=matched_tool_input,
                        output=event.output,
                        metadata=event.metadata,
                        is_error=event.is_error,
                        cwd=effective_cwd,
                        roots=artifact_roots,
                    ):
                        await sse_queue.put(_sse_line(SSEArtifact(artifact=artifact)))
                elif isinstance(event, AssistantTurnComplete):
                    raw_step_text = "".join(step_text_buf)
                    step_text_buf.clear()
                    has_tool_uses = bool(getattr(event.message, "tool_uses", None))

                    if is_voice_mode:
                        if has_tool_uses:
                            clean_thought = _strip_voice_emotion_prefix(raw_step_text).strip()
                            if clean_thought:
                                await sse_queue.put(
                                    _sse_line(SSEThinkingDelta(text=clean_thought + "\n\n"))
                                )
                            continue

                        if raw_step_text:
                            draft_part, formal_part = _split_pre_emotion_draft(raw_step_text)
                            if draft_part:
                                await sse_queue.put(
                                    _sse_line(SSEThinkingDelta(text=draft_part + "\n\n"))
                                )
                            if not allow_chart:
                                formal_part = _ECHARTS_FENCE_STRIP_RE.sub("", formal_part).rstrip()
                                _strip_message_echarts_blocks(event.message)
                            text_parts.append(formal_part)
                            chunk_size = 64
                            for idx in range(0, len(formal_part), chunk_size):
                                await sse_queue.put(
                                    _sse_line(SSETextDelta(text=formal_part[idx : idx + chunk_size]))
                                )
                    else:
                        tail_chunk = realtime_filter.flush()
                        if tail_chunk:
                            step_emitted_buf.append(tail_chunk)
                            await sse_queue.put(_sse_line(SSETextDelta(text=tail_chunk)))
                        realtime_filter.reset_step()

                        if has_tool_uses:
                            # 本步触发了工具调用：先前已流式输出的前置过渡文字会在随后 SSEToolCall 到达时由前端自动收进步骤折叠栏，不计入最终正文
                            clean_thought = _strip_voice_emotion_prefix(raw_step_text).strip()
                            if clean_thought:
                                status_messages.append(clean_thought)
                            step_emitted_buf.clear()
                            continue

                        if not allow_chart:
                            _strip_message_echarts_blocks(event.message)
                        final_step_emitted = "".join(step_emitted_buf)
                        step_emitted_buf.clear()
                        if final_step_emitted:
                            text_parts.append(final_step_emitted)

                    usage_dict = None
                    try:
                        usage_dict = event.usage.__dict__ if event.usage else None
                    except Exception:
                        pass
                    try:
                        from openharness.api.usage import UsageSnapshot

                        usage_snap = (
                            engine.total_usage
                            if hasattr(engine, "total_usage")
                            else UsageSnapshot()
                        )
                        if turn_lock_suffix and primary_text_block.text.endswith(turn_lock_suffix):
                            primary_text_block.text = user_text
                        if not isinstance(usage_snap, UsageSnapshot):
                            usage_snap = UsageSnapshot()
                        if persist_mode == "session":
                            save_session_snapshot(
                                cwd=effective_cwd,
                                workspace=runtime.workspace,
                                model=settings.model or "",
                                system_prompt=system_prompt,
                                messages=engine.messages,
                                usage=usage_snap,
                                session_id=session_id,
                                agent_name=agent_name,
                                channel="web",
                                platform="web",
                                **_record_owner_fields(principal, session_snapshot),
                            )
                            # Also record the turn as an invocation so web chats
                            # (including the default agent) show up in metrics.
                            # History lives in the session snapshot, so keep
                            # messages empty to avoid duplicating it per turn.
                            save_invocation_record(
                                cwd=effective_cwd,
                                workspace=runtime.workspace,
                                model=settings.model or "",
                                system_prompt="",
                                messages=[],
                                usage=usage_snap,
                                session_id=session_id,
                                agent_name=agent_name,
                                channel="web",
                                platform="web",
                                request_content=body.content,
                                response_text="".join(text_parts).strip(),
                                status="completed",
                                tool_calls=tool_calls,
                                status_messages=status_messages,
                                trace_id=trace_id,
                                duration_ms=int((time.monotonic() - start_monotonic) * 1000),
                                **_record_owner_fields(principal, session_snapshot),
                            )
                            turn_recorded = True
                        elif persist_mode == "log":
                            save_invocation_record(
                                cwd=effective_cwd,
                                workspace=runtime.workspace,
                                model=settings.model or "",
                                system_prompt=system_prompt,
                                messages=engine.messages,
                                usage=usage_snap,
                                session_id=session_id,
                                agent_name=agent_name,
                                request_content=body.content,
                                response_text="".join(text_parts).strip(),
                                status="completed",
                                tool_calls=tool_calls,
                                status_messages=status_messages,
                                tool_metadata=tool_metadata,
                                trace_id=trace_id,
                                duration_ms=int((time.monotonic() - start_monotonic) * 1000),
                                **_record_owner_fields(principal, session_snapshot),
                            )
                            turn_recorded = True
                    except Exception:
                        logger.exception("Failed to persist completed turn for %s", session_id)
                    await sse_queue.put(_sse_line(SSEDone(usage=usage_dict)))
                elif isinstance(event, ErrorEvent):
                    if event.message == _EMPTY_ASSISTANT_MESSAGE:
                        await sse_queue.put(
                            _sse_line(
                                SSEStatus(message="模型返回了空回复，本轮已跳过，未写入会话。")
                            )
                        )
                        await sse_queue.put(_sse_line(SSEDone(usage=None)))
                    else:
                        if (
                            not event.recoverable
                            and not turn_recorded
                            and persist_mode in ("session", "log")
                        ):
                            try:
                                from openharness.api.usage import UsageSnapshot

                                usage_snap = (
                                    engine.total_usage
                                    if hasattr(engine, "total_usage")
                                    else UsageSnapshot()
                                )
                                if turn_lock_suffix and primary_text_block.text.endswith(turn_lock_suffix):
                                    primary_text_block.text = user_text
                                if not isinstance(usage_snap, UsageSnapshot):
                                    usage_snap = UsageSnapshot()
                                channel = "web" if persist_mode == "session" else "api"
                                save_invocation_record(
                                    cwd=effective_cwd,
                                    workspace=runtime.workspace,
                                    model=settings.model or "",
                                    system_prompt="",
                                    messages=[],
                                    usage=usage_snap,
                                    session_id=session_id,
                                    agent_name=agent_name,
                                    channel=channel,
                                    platform=channel,
                                    request_content=body.content,
                                    response_text="".join(text_parts).strip() or None,
                                    status="error",
                                    tool_calls=tool_calls,
                                    status_messages=status_messages,
                                    error=event.message,
                                    trace_id=trace_id,
                                    duration_ms=int((time.monotonic() - start_monotonic) * 1000),
                                    **_record_owner_fields(principal, session_snapshot),
                                )
                                turn_recorded = True
                            except Exception:
                                logger.exception(
                                    "Failed to persist error invocation for %s", session_id
                                )
                        await sse_queue.put(
                            _sse_line(
                                SSEError(message=event.message, recoverable=event.recoverable)
                            )
                        )
                elif isinstance(event, CompactProgressEvent):
                    if event.message:
                        status_messages.append(f"[compact:{event.phase}] {event.message}")
                    await sse_queue.put(
                        _sse_line(
                            SSECompact(
                                phase=event.phase,
                                trigger=event.trigger,
                                message=event.message,
                                attempt=event.attempt,
                            )
                        )
                    )
                elif isinstance(event, StatusEvent):
                    status_messages.append(event.message)
                    await sse_queue.put(_sse_line(SSEStatus(message=event.message)))

        except Exception as exc:
            logger.exception("Error in engine task for session %s", session_id)
            await sse_queue.put(_sse_line(SSEError(message=str(exc), recoverable=False)))
        finally:
            if mcp_manager is not None:
                try:
                    await mcp_manager.close()
                except Exception:
                    pass
            active_abort = _abort_events.get(session_id)
            if active_abort is not None and active_abort[1] is abort_event:
                _abort_events.pop(session_id, None)
            await sse_queue.put(None)  # signal end-of-stream

    async def event_stream() -> AsyncIterator[str]:
        engine_task = asyncio.create_task(run_engine())
        try:
            while True:
                item = await sse_queue.get()
                if item is None:
                    break
                yield item
        except asyncio.CancelledError:
            engine_task.cancel()
            raise
        finally:
            if not engine_task.done():
                engine_task.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{session_id}/messages/sync", response_model=MessageSyncResponse)
async def send_message_sync(
    session_id: str,
    body: MessageRequest,
    auth: Annotated[AuthContext | None, Depends(get_optional_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Send a user message and return the final assistant text as JSON."""
    if auth is None and not _anonymous_api_enabled(runtime.workspace):
        raise HTTPException(status_code=401, detail="Authentication required")
    if auth is None and body.persist_mode == "session":
        raise HTTPException(status_code=401, detail="Authentication required for web sessions")
    principal = _principal_for_auth(auth) if auth is not None else _anonymous_principal(session_id)
    persist_mode = _resolve_persist_mode(body, "log")
    initial_snapshot: dict[str, Any] | None = None
    try:
        initial_snapshot = load_by_id(workspace=runtime.workspace, session_id=session_id)
    except Exception:
        initial_snapshot = None
    if auth is not None:
        initial_snapshot = _load_session_for_message(runtime, session_id, principal)
        if initial_snapshot is None and persist_mode == "session" and principal.source == "mes":
            raise HTTPException(status_code=404, detail="Session not found")
    elif initial_snapshot is not None:
        if (
            initial_snapshot.get("channel") != "api"
            or initial_snapshot.get("owner_source") != "anonymous"
            or str(initial_snapshot.get("owner_subject") or "") != principal.subject
        ):
            raise HTTPException(status_code=404, detail="Session not found")
    body.attachments = (
        _validate_attachments(
            body.attachments,
            principal=principal,
            workspace=runtime.workspace,
        )
        if auth is not None
        else list(body.attachments)
    )
    trace_id = set_trace_id()
    start_monotonic = time.monotonic()
    permission_requests: list[PermissionRequestInfo] = []
    tool_calls: list[dict[str, Any]] = []
    status_messages: list[str] = []
    text_parts: list[str] = []
    usage_dict: dict[str, Any] | None = None
    invocation_id: str | None = None

    async def permission_prompt(tool_name: str, reason: str) -> bool:
        req_id = uuid4().hex[:8]
        permission_requests.append(
            PermissionRequestInfo(tool_name=tool_name, reason=reason, request_id=req_id)
        )
        return False

    mcp_manager = None
    settings = None
    engine = None
    agent_name: str | None = None
    system_prompt = ""
    effective_cwd = Path.cwd()

    def _persist_error_invocation(error_text: str) -> None:
        """Best-effort persistence so failed calls show up in metrics/reports."""
        nonlocal invocation_id
        if persist_mode != "log":
            return
        try:
            usage_snap = getattr(engine, "total_usage", None) if engine is not None else None
            if not isinstance(usage_snap, UsageSnapshot):
                usage_snap = UsageSnapshot()
            path = save_invocation_record(
                cwd=effective_cwd,
                workspace=runtime.workspace,
                model=(settings.model or "") if settings is not None else "",
                system_prompt=system_prompt,
                messages=engine.messages if engine is not None else [],
                usage=usage_snap,
                session_id=session_id,
                agent_name=agent_name,
                request_content=body.content,
                response_text="".join(text_parts).strip() or None,
                status="error",
                tool_calls=tool_calls,
                status_messages=status_messages,
                permission_requests=[item.model_dump() for item in permission_requests],
                error=error_text,
                trace_id=trace_id,
                duration_ms=int((time.monotonic() - start_monotonic) * 1000),
                **_record_owner_fields(principal, initial_snapshot),
            )
            invocation_id = _record_id_from_path(path)
        except Exception:
            logger.exception("Failed to persist error invocation for %s", session_id)

    try:
        from openharness.config import load_settings
        from openharness.ui.runtime import _resolve_api_client_from_settings
        from openharness.engine import QueryEngine
        from openharness.engine.messages import ConversationMessage, ImageBlock, TextBlock
        from openharness.tools import create_default_tool_registry
        from openharness.mcp.client import McpClientManager
        from openharness.mcp.config import load_mcp_server_configs
        from openharness.permissions import PermissionChecker
        from openharness.utils.internal_api_auth import make_hsjm_auth_metadata
        from openharness.engine.stream_events import (
            AssistantTextDelta,
            AssistantTurnComplete,
            CompactProgressEvent,
            ErrorEvent,
            StatusEvent,
            ToolExecutionCompleted,
            ToolExecutionStarted,
        )

        settings = load_settings()
        agent_def = None
        agent_name: str | None = None
        snap = _load_session_for_message(runtime, session_id, principal)
        if initial_snapshot is not None and snap is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if snap:
            agent_name = snap.get("agent_name")
        if agent_name:
            try:
                from openharness.coordinator.agent_definitions import get_agent_definition

                agent_def = get_agent_definition(agent_name)
                if agent_def is not None:
                    from openharness.config.model_catalog import resolve_agent_settings

                    settings = resolve_agent_settings(settings, agent_def)
            except Exception as exc:
                logger.exception("Failed to apply agent definition for %s", agent_name)
                raise HTTPException(
                    status_code=400, detail="助手模型配置无效，请联系管理员"
                ) from exc

        try:
            api_client = _resolve_api_client_from_settings(settings)
        except SystemExit:
            logger.warning(
                "Model provider authentication is not configured for session %s", session_id
            )
            _persist_error_invocation(_AUTH_CONFIG_ERROR_MESSAGE)
            return MessageSyncResponse(
                session_id=session_id,
                status="error",
                text="",
                tool_calls=tool_calls,
                status_messages=status_messages,
                permission_requests=permission_requests,
                error=_AUTH_CONFIG_ERROR_MESSAGE,
                recoverable=False,
            )

        hsjm_auth = make_hsjm_auth_metadata(auth.raw_token) if auth is not None else None
        tool_metadata = {"hsjm_auth": hsjm_auth} if hsjm_auth else {}
        mcp_manager = McpClientManager(
            load_mcp_server_configs(settings, []),
            auth_metadata=tool_metadata,
        )
        await mcp_manager.connect_all()
        tool_metadata["mcp_manager"] = mcp_manager
        if agent_name:
            tool_metadata["active_agent_name"] = agent_name
        tool_registry = create_default_tool_registry(mcp_manager)
        apply_agent_tool_policy(tool_registry, agent_def)
        if session_id in _session_allowed_tools:
            settings.permission.allowed_tools = list(
                dict.fromkeys(
                    [
                        *settings.permission.allowed_tools,
                        *_session_allowed_tools.get(session_id, set()),
                    ]
                )
            )
        permission_checker = PermissionChecker(settings.permission)

        effective_cwd = Path.cwd()
        if agent_name:
            try:
                if agent_def is not None and agent_def.cwd:
                    candidate = Path(agent_def.cwd).expanduser().resolve()
                    if candidate.is_dir():
                        effective_cwd = candidate
            except Exception:
                logger.exception("Failed to resolve agent cwd for %s", agent_name)

        from openharness.prompts.context import build_runtime_system_prompt

        attachment_notes = _build_attachment_notes(body.attachments, effective_cwd)
        user_text = _prepare_user_text(body, attachment_notes)

        user_text, spill_note = _spill_oversized_input(
            body,
            attachment_notes=attachment_notes,
            user_text=user_text,
            workspace=runtime.workspace,
            session_id=session_id,
        )
        if spill_note:
            status_messages.append(spill_note)

        system_prompt = build_runtime_system_prompt(
            settings,
            cwd=effective_cwd,
            latest_user_prompt=user_text,
        ) + _kb_preference_note(body) + _voice_mode_note(body)

        budget_error = _input_budget_error(
            user_text=user_text,
            system_prompt=system_prompt,
            settings=settings,
        )
        if budget_error and spill_note is None:
            # Below the spill threshold but still over budget (e.g. a large
            # agent system prompt shrinks the input budget): force the spill
            # before rejecting.
            user_text, spill_note = _spill_oversized_input(
                body,
                attachment_notes=attachment_notes,
                user_text=user_text,
                workspace=runtime.workspace,
                session_id=session_id,
                force=True,
            )
            if spill_note:
                status_messages.append(spill_note)
                system_prompt = build_runtime_system_prompt(
                    settings,
                    cwd=effective_cwd,
                    latest_user_prompt=user_text,
                ) + _kb_preference_note(body) + _voice_mode_note(body)
                budget_error = _input_budget_error(
                    user_text=user_text,
                    system_prompt=system_prompt,
                    settings=settings,
                )
        if budget_error:
            logger.warning("Rejected oversized input for session %s: %s", session_id, budget_error)
            _persist_error_invocation(budget_error)
            return MessageSyncResponse(
                session_id=session_id,
                status="error",
                text="",
                tool_calls=tool_calls,
                status_messages=status_messages,
                permission_requests=permission_requests,
                error=budget_error,
                recoverable=True,
            )

        engine = QueryEngine(
            api_client=api_client,
            tool_registry=tool_registry,
            permission_checker=permission_checker,
            cwd=effective_cwd,
            model=settings.model,
            system_prompt=system_prompt,
            max_tokens=settings.max_tokens,
            context_window_tokens=settings.context_window_tokens
            or settings.memory.context_window_tokens,
            auto_compact_threshold_tokens=(
                settings.auto_compact_threshold_tokens
                or settings.memory.auto_compact_threshold_tokens
            ),
            permission_prompt=permission_prompt,
            max_turns=getattr(settings, "max_turns", None) or 50,
            tool_metadata=tool_metadata,
        )

        try:
            if snap and snap.get("messages"):
                msgs = [ConversationMessage(**m) for m in snap["messages"] if isinstance(m, dict)]
                engine.load_messages(msgs)
        except Exception:
            pass

        user_blocks = [TextBlock(text=user_text)]
        for attachment in body.attachments:
            local_path = _attachment_path(attachment, effective_cwd)
            if local_path and _is_image_path(local_path):
                try:
                    user_blocks.append(ImageBlock.from_path(local_path))
                except Exception:
                    logger.exception("Failed to attach image %s", local_path)

        user_message = ConversationMessage(
            role="user",
            content=user_blocks,
            attachments=body.attachments,
        )

        sync_step_buf: list[str] = []
        async for event in engine.submit_message(user_message):
            if isinstance(event, AssistantTextDelta):
                sync_step_buf.append(event.text)
            elif isinstance(event, ToolExecutionStarted):
                tool_calls.append(
                    {
                        "tool_name": event.tool_name,
                        "tool_input": event.tool_input,
                        "output": None,
                        "is_error": None,
                        "metadata": None,
                    }
                )
            elif isinstance(event, ToolExecutionCompleted):
                for call in reversed(tool_calls):
                    if call.get("tool_name") == event.tool_name and call.get("output") is None:
                        call["output"] = event.output
                        call["is_error"] = event.is_error
                        call["metadata"] = event.metadata
                        break
                else:
                    tool_calls.append(
                        {
                            "tool_name": event.tool_name,
                            "tool_input": {},
                            "output": event.output,
                            "is_error": event.is_error,
                            "metadata": event.metadata,
                        }
                    )
            elif isinstance(event, AssistantTurnComplete):
                raw_sync_step = "".join(sync_step_buf)
                sync_step_buf.clear()
                if bool(getattr(event.message, "tool_uses", None)):
                    if raw_sync_step.strip():
                        status_messages.append(_strip_voice_emotion_prefix(raw_sync_step).strip())
                    continue
                if raw_sync_step:
                    if not _user_wants_chart(body.content):
                        raw_sync_step = _ECHARTS_FENCE_STRIP_RE.sub("", raw_sync_step).rstrip()
                        _strip_message_echarts_blocks(event.message)
                    text_parts.append(_strip_voice_emotion_prefix(raw_sync_step))
                try:
                    usage_dict = event.usage.__dict__ if event.usage else None
                except Exception:
                    usage_dict = None
                try:
                    usage_snap = (
                        engine.total_usage if hasattr(engine, "total_usage") else UsageSnapshot()
                    )
                    if not isinstance(usage_snap, UsageSnapshot):
                        usage_snap = UsageSnapshot()
                    response_text = "".join(text_parts).strip()
                    if persist_mode == "session":
                        save_session_snapshot(
                            cwd=effective_cwd,
                            workspace=runtime.workspace,
                            model=settings.model or "",
                            system_prompt=system_prompt,
                            messages=engine.messages,
                            usage=usage_snap,
                            session_id=session_id,
                            agent_name=agent_name,
                            channel="web",
                            platform="web",
                            **_record_owner_fields(principal, initial_snapshot),
                        )
                    elif persist_mode == "log":
                        path = save_invocation_record(
                            cwd=effective_cwd,
                            workspace=runtime.workspace,
                            model=settings.model or "",
                            system_prompt=system_prompt,
                            messages=engine.messages,
                            usage=usage_snap,
                            session_id=session_id,
                            agent_name=agent_name,
                            request_content=body.content,
                            response_text=response_text,
                            status="completed",
                            tool_calls=tool_calls,
                            status_messages=status_messages,
                            permission_requests=[item.model_dump() for item in permission_requests],
                            tool_metadata=tool_metadata,
                            trace_id=trace_id,
                            duration_ms=int((time.monotonic() - start_monotonic) * 1000),
                            **_record_owner_fields(principal, initial_snapshot),
                        )
                        invocation_id = _record_id_from_path(path)
                except Exception:
                    logger.exception("Failed to persist completed turn for %s", session_id)
            elif isinstance(event, ErrorEvent):
                if event.message == _EMPTY_ASSISTANT_MESSAGE:
                    status_messages.append(
                        "Model returned an empty assistant message; this turn was skipped."
                    )
                    _persist_error_invocation(_EMPTY_ASSISTANT_SYNC_ERROR)
                    return MessageSyncResponse(
                        session_id=session_id,
                        status="error",
                        text="".join(text_parts).strip(),
                        tool_calls=tool_calls,
                        status_messages=status_messages,
                        permission_requests=permission_requests,
                        usage=usage_dict,
                        error=_EMPTY_ASSISTANT_SYNC_ERROR,
                        recoverable=True,
                    )
                else:
                    _persist_error_invocation(event.message)
                    return MessageSyncResponse(
                        session_id=session_id,
                        status="error",
                        text="".join(text_parts).strip(),
                        tool_calls=tool_calls,
                        status_messages=status_messages,
                        permission_requests=permission_requests,
                        usage=usage_dict,
                        error=event.message,
                        recoverable=event.recoverable,
                    )
            elif isinstance(event, CompactProgressEvent):
                if event.message:
                    status_messages.append(f"[compact:{event.phase}] {event.message}")
            elif isinstance(event, StatusEvent):
                status_messages.append(event.message)

        return MessageSyncResponse(
            session_id=session_id,
            status="completed",
            text="".join(text_parts).strip(),
            invocation_id=invocation_id,
            tool_calls=tool_calls,
            status_messages=status_messages,
            permission_requests=permission_requests,
            usage=usage_dict,
        )

    except Exception as exc:
        logger.exception("Error in sync engine task for session %s", session_id)
        _persist_error_invocation(str(exc))
        return MessageSyncResponse(
            session_id=session_id,
            status="error",
            text="".join(text_parts).strip(),
            tool_calls=tool_calls,
            status_messages=status_messages,
            permission_requests=permission_requests,
            usage=usage_dict,
            error=str(exc),
            recoverable=False,
        )
    finally:
        if mcp_manager is not None:
            try:
                await mcp_manager.close()
            except Exception:
                pass


@router.post("/{session_id}/messages/approve", status_code=status.HTTP_204_NO_CONTENT)
async def approve_tool(
    session_id: str,
    body: ApproveRequest,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
):
    """Resolve a pending permission confirmation request."""
    _load_authorized_session(
        runtime,
        session_id,
        _principal_for_auth(_user),
        allow_missing_for_os=True,
    )
    future = (
        _pending_approvals.get(body.request_id)
        if _pending_approval_sessions.get(body.request_id) == session_id
        else None
    )
    if future is not None and not future.done():
        future.set_result(PermissionApproval(body.approved, body.scope))


@router.post("/{session_id}/messages/abort", status_code=status.HTTP_204_NO_CONTENT)
async def abort_message(
    session_id: str,
    _user: Annotated[AuthContext, Depends(get_workspace_auth_context)],
    runtime: Annotated[_RuntimeState, Depends(get_runtime)],
    run_id: str | None = None,
):
    """Signal the active generation for this session to stop."""
    if run_id is not None and len(run_id) > 128:
        raise HTTPException(status_code=400, detail="Invalid run id")
    _load_authorized_session(
        runtime,
        session_id,
        _principal_for_auth(_user),
        allow_missing_for_os=True,
    )
    active_abort = _abort_events.get(session_id)
    if active_abort and (run_id is None or active_abort[0] == run_id):
        active_abort[1].set()
        for req_id, req_sess in list(_pending_approval_sessions.items()):
            if req_sess == session_id:
                fut = _pending_approvals.get(req_id)
                if fut is not None and not fut.done():
                    fut.set_result(PermissionApproval(False, "once"))
