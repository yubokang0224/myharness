"""Session-aware runtime pool for ohmo gateway."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import mimetypes
from pathlib import Path
import json
import os
import re
import string
import time

from openharness.api.usage import UsageSnapshot
from openharness.channels.bus.events import InboundMessage
from openharness.commands import CommandContext, CommandResult
from openharness.config.paths import get_data_dir
from openharness.tools.artifacts import IGNORED_ARTIFACT_DIRS
from openharness.coordinator.agent_definitions import AgentDefinition, get_agent_definition
from openharness.engine.messages import (
    ConversationMessage,
    ImageBlock,
    TextBlock,
    sanitize_conversation_messages,
)
from openharness.engine.query import MaxTurnsExceeded
from openharness.engine.stream_events import (
    AssistantTextDelta,
    AssistantTurnComplete,
    CompactProgressEvent,
    ErrorEvent,
    StatusEvent,
    ToolExecutionCompleted,
    ToolExecutionStarted,
)
from openharness.prompts import build_runtime_system_prompt
from openharness.ui.runtime import (
    RuntimeBundle,
    _last_user_text,
    build_runtime,
    close_runtime,
    start_runtime,
)
from openharness.utils.trace import get_trace_id

from ohmo.gateway.config import load_gateway_config
from ohmo.gateway.tool_policy import apply_agent_tool_policy
from ohmo.memory import create_memory_command_backend
from ohmo.prompts import build_ohmo_system_prompt
from ohmo.session_storage import OhmoSessionBackend, save_invocation_record
from ohmo.workspace import get_plugins_dir, get_skills_dir, initialize_workspace

logger = logging.getLogger(__name__)

_CHANNEL_THINKING_PHRASES = (
    "🤔 想一想…",
    "🧠 琢磨中…",
    "✨ 整理一下思路…",
    "🔎 看看这个…",
    "🪄 捋一捋线索…",
)

_CHANNEL_THINKING_PHRASES_EN = (
    "🤔 Thinking…",
    "🧠 Working through it…",
    "✨ Pulling the pieces together…",
    "🔎 Looking into it…",
    "🪄 Following the thread…",
)

_TEXT_PREVIEW_BYTES = 4096
_TEXT_PREVIEW_CHARS = 900
_BINARY_HEAD_BYTES = 32
# Cap on files attached to a single outbound channel reply; extras are listed by name.
_MAX_OUTBOUND_ARTIFACTS = 5
_IMAGE_FALLBACK_NOTE_PREFIX = (
    "[Image attachment omitted because the active model does not support image input"
)
_IMAGE_FALLBACK_NOTE_GUIDANCE = (
    " Ask the user to resend the image as text or switch to a vision-capable model."
)
_INVALID_IMAGE_FALLBACK_NOTE_PREFIX = (
    "[Image attachment omitted because the image data could not be decoded"
)
_INVALID_IMAGE_FALLBACK_NOTE_GUIDANCE = (
    " Ask the user to resend the original image as a JPG or PNG file."
)


@dataclass(frozen=True)
class GatewayStreamUpdate:
    """One outbound update produced while processing a channel message."""

    kind: str
    text: str
    metadata: dict[str, object]


class OhmoSessionRuntimePool:
    """Maintain one runtime bundle per chat/thread session."""

    def __init__(
        self,
        *,
        cwd: str | Path,
        workspace: str | Path | None = None,
        provider_profile: str,
        model: str | None = None,
        max_turns: int | None = None,
    ) -> None:
        self._cwd = str(Path(cwd).resolve())
        self._workspace = workspace
        self._provider_profile = provider_profile
        self._model = model
        self._max_turns = max_turns
        self._workspace = initialize_workspace(workspace)
        self._gateway_config = load_gateway_config(self._workspace)
        self._session_backend = OhmoSessionBackend(self._workspace)
        self._bundles: dict[str, RuntimeBundle] = {}
        self._config_fingerprints: dict[str, str] = {}
        self._session_agents: dict[str, str] = {}
        self._session_metadata: dict[str, dict[str, str | None]] = {}
        # Last recorded cumulative usage per session; engines are reused across
        # turns so per-turn usage is the delta against this baseline.
        self._session_usage_baseline: dict[str, tuple[int, int]] = {}
        self._session_last_active_at: dict[str, float] = {}
        self._artifact_roots = _compute_artifact_roots(self._cwd, self._workspace)

    @staticmethod
    def _channel_idle_reset_seconds() -> float:
        """移动端 IM 会话空闲超过该秒数后，下一条消息自动归档旧会话并开启新对话（默认 20 分钟）。"""
        raw = os.environ.get("OHMO_CHANNEL_IDLE_RESET_SECONDS", "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return 20 * 60.0

    @staticmethod
    def _is_remote_im_session_key(session_key: str) -> bool:
        return str(session_key or "").startswith(("dingtalk:", "weixin:", "wecom:", "feishu:"))

    @property
    def active_sessions(self) -> int:
        return len(self._bundles)

    def _remote_admin_allowed(self, command) -> bool:
        if not getattr(command, "remote_admin_opt_in", False):
            return False
        if not self._gateway_config.allow_remote_admin_commands:
            return False
        allowed = {
            str(name).strip().lower()
            for name in self._gateway_config.allowed_remote_admin_commands
            if str(name).strip()
        }
        return command.name.lower() in allowed

    async def get_bundle(
        self,
        session_key: str,
        latest_user_prompt: str | None = None,
        *,
        agent_name: str | None = None,
    ) -> RuntimeBundle:
        """Return an existing bundle or create a new one."""
        agent_def = self._resolve_agent_definition(agent_name)
        if agent_def is not None:
            self._session_agents[session_key] = agent_def.name
        from openharness.config import load_settings
        from openharness.config.model_catalog import (
            resolve_agent_settings,
            runtime_config_fingerprint,
        )

        latest_settings = load_settings()
        effective = resolve_agent_settings(latest_settings, agent_def)
        fingerprint = runtime_config_fingerprint(effective, agent_def)
        now_ts = time.time()
        idle_limit = self._channel_idle_reset_seconds()
        is_remote_im = self._is_remote_im_session_key(session_key)
        bundle = self._bundles.get(session_key)
        if (
            bundle is not None
            and is_remote_im
            and idle_limit > 0
            and len(getattr(bundle.engine, "messages", []) or []) > 0
        ):
            last_active = self._session_last_active_at.get(session_key)
            if last_active is not None and (now_ts - last_active) > idle_limit:
                logger.info(
                    "ohmo runtime auto-resetting idle channel session session_key=%s idle_sec=%.0f",
                    session_key,
                    now_ts - last_active,
                )
                await self.reset_session(session_key)
                bundle = None

        if bundle is not None and self._config_fingerprints.get(session_key) != fingerprint:
            bundle = await self._refresh_bundle(session_key, bundle, latest_user_prompt)
            self._bundles[session_key] = bundle
        self._config_fingerprints[session_key] = fingerprint
        if bundle is not None:
            self._session_last_active_at[session_key] = now_ts
            self._apply_agent_tool_policy(bundle, agent_def)
            logger.info(
                "ohmo runtime reusing session session_key=%s session_id=%s prompt=%r",
                session_key,
                bundle.session_id,
                _content_snippet(latest_user_prompt or ""),
            )
            bundle.engine.set_system_prompt(self._runtime_system_prompt(bundle, latest_user_prompt))
            return bundle

        snapshot = self._session_backend.load_latest_for_session_key(session_key)
        if snapshot and is_remote_im and idle_limit > 0:
            snap_ts = float(snapshot.get("created_at") or 0.0)
            if snap_ts > 0 and (now_ts - snap_ts) > idle_limit:
                logger.info(
                    "ohmo runtime skipping stale channel snapshot session_key=%s age_sec=%.0f",
                    session_key,
                    now_ts - snap_ts,
                )
                self._session_backend.delete_latest_for_session_key(session_key)
                snapshot = None
        logger.info(
            "ohmo runtime creating session session_key=%s restored=%s prompt=%r",
            session_key,
            bool(snapshot),
            _content_snippet(latest_user_prompt or ""),
        )
        bundle = await build_runtime(
            resolved_settings=effective,
            model=self._model_for_agent(agent_def),
            max_turns=agent_def.max_turns if agent_def and agent_def.max_turns else self._max_turns,
            system_prompt=self._base_system_prompt(agent_def),
            active_profile=self._provider_profile,
            permission_mode=agent_def.permission_mode if agent_def else None,
            session_backend=self._session_backend,
            enforce_max_turns=self._max_turns is not None
            or bool(agent_def and agent_def.max_turns),
            restore_messages=snapshot.get("messages") if snapshot else None,
            restore_tool_metadata=snapshot.get("tool_metadata") if snapshot else None,
            extra_skill_dirs=(str(get_skills_dir(self._workspace)),),
            extra_plugin_roots=(str(get_plugins_dir(self._workspace)),),
            memory_backend=create_memory_command_backend(self._workspace),
            include_project_memory=False,
        )
        self._apply_agent_tool_policy(bundle, agent_def)
        if snapshot and snapshot.get("session_id"):
            bundle.session_id = str(snapshot["session_id"])
        await start_runtime(bundle)
        bundle.engine.set_system_prompt(self._runtime_system_prompt(bundle, latest_user_prompt))
        logger.info(
            "ohmo runtime started session_key=%s session_id=%s restored_messages=%s",
            session_key,
            bundle.session_id,
            len(snapshot.get("messages") or []) if snapshot else 0,
        )
        self._bundles[session_key] = bundle
        self._session_last_active_at[session_key] = time.time()
        return bundle

    async def stream_message(self, message: InboundMessage, session_key: str):
        """Submit an inbound channel message and yield progress + final reply updates."""
        self._session_metadata[session_key] = self._session_metadata_for_message(message)
        agent_name = self._agent_name_for_message(message)
        agent_def = self._resolve_agent_definition(agent_name)
        user_message = _build_inbound_user_message(
            message,
            session_key=session_key,
            image_attachments_only=_agent_stores_images_as_attachments(agent_def),
        )
        user_prompt = user_message.text
        bundle = await self.get_bundle(
            session_key,
            latest_user_prompt=user_prompt,
            agent_name=agent_name,
        )
        _apply_channel_context_metadata(bundle, message, session_key)
        logger.info(
            "ohmo runtime processing start channel=%s chat_id=%s session_key=%s session_id=%s content=%r",
            message.channel,
            message.chat_id,
            session_key,
            bundle.session_id,
            _content_snippet(user_prompt),
        )

        parsed = bundle.commands.lookup(user_prompt)
        if parsed is not None and not message.media:
            command, args = parsed
            remote_allowed = getattr(command, "remote_invocable", True)
            if not remote_allowed and self._remote_admin_allowed(command):
                remote_allowed = True
                logger.warning(
                    "ohmo gateway remote administrative command accepted channel=%s chat_id=%s sender_id=%s command=%s",
                    message.channel,
                    message.chat_id,
                    message.sender_id,
                    command.name,
                )
            if not remote_allowed:
                result = CommandResult(
                    message=f"/{command.name} is only available in the local Xiaojin AI UI."
                )
                async for update in self._stream_command_result(
                    bundle=bundle,
                    message=message,
                    session_key=session_key,
                    user_prompt=user_prompt,
                    result=result,
                ):
                    yield update
                return
            result = await command.handler(
                args,
                CommandContext(
                    engine=bundle.engine,
                    hooks_summary=bundle.hook_summary(),
                    mcp_summary=bundle.mcp_summary(),
                    plugin_summary=bundle.plugin_summary(),
                    cwd=bundle.cwd,
                    tool_registry=bundle.tool_registry,
                    app_state=bundle.app_state,
                    session_backend=bundle.session_backend,
                    session_id=bundle.session_id,
                    extra_skill_dirs=bundle.extra_skill_dirs,
                    extra_plugin_roots=bundle.extra_plugin_roots,
                    memory_backend=create_memory_command_backend(self._workspace),
                    include_project_memory=False,
                ),
            )
            async for update in self._stream_command_result(
                bundle=bundle,
                message=message,
                session_key=session_key,
                user_prompt=user_prompt,
                result=result,
            ):
                yield update
            return

        async for update in self._stream_engine_message(
            bundle=bundle,
            message=message,
            session_key=session_key,
            user_prompt=user_prompt,
            user_message=user_message,
        ):
            yield update

    async def _stream_command_result(
        self,
        *,
        bundle: RuntimeBundle,
        message: InboundMessage,
        session_key: str,
        user_prompt: str,
        result,
    ):
        if result.refresh_runtime:
            bundle = await self._refresh_bundle(session_key, bundle, user_prompt)

        if result.message:
            yield GatewayStreamUpdate(
                kind="final",
                text=result.message,
                metadata={"_session_key": session_key, "_command": True},
            )

        if result.submit_prompt is not None:
            original_model = bundle.engine.model
            if result.submit_model:
                bundle.engine.set_model(result.submit_model)
            try:
                async for update in self._stream_engine_message(
                    bundle=bundle,
                    message=message,
                    session_key=session_key,
                    user_prompt=result.submit_prompt,
                    user_message=result.submit_prompt,
                ):
                    yield update
            finally:
                if result.submit_model:
                    bundle.engine.set_model(original_model)
            return

        if result.continue_pending:
            settings = bundle.current_settings()
            if bundle.enforce_max_turns:
                bundle.engine.set_max_turns(settings.max_turns)
            bundle.engine.set_system_prompt(
                self._runtime_system_prompt(bundle, _last_user_text(bundle.engine.messages))
            )
            turns = (
                result.continue_turns
                if result.continue_turns is not None
                else bundle.engine.max_turns
            )
            reply_parts: list[str] = []
            artifact_paths: list[str] = []
            turn_stats: dict = {"tool_calls": [], "error": None}
            started_at = time.monotonic()
            try:
                async for event in bundle.engine.continue_pending(max_turns=turns):
                    async for update in self._convert_stream_event(
                        event=event,
                        bundle=bundle,
                        message=message,
                        session_key=session_key,
                        content=user_prompt,
                        reply_parts=reply_parts,
                        artifact_paths=artifact_paths,
                        turn_stats=turn_stats,
                    ):
                        yield update
            except MaxTurnsExceeded as exc:
                turn_stats["error"] = f"Stopped after {exc.max_turns} turns (max_turns)."
                yield GatewayStreamUpdate(
                    kind="error",
                    text=f"Stopped after {exc.max_turns} turns (max_turns).",
                    metadata={"_session_key": session_key},
                )
            await self._save_snapshot(bundle, session_key, user_prompt)
            self._record_invocation(
                bundle=bundle,
                session_key=session_key,
                user_prompt=str(message.content or "") or user_prompt,
                response_text="".join(reply_parts).strip(),
                tool_calls=turn_stats["tool_calls"],
                status="error" if turn_stats.get("error") else "completed",
                error=turn_stats.get("error"),
                started_at=started_at,
            )
            reply = _strip_channel_thinking("".join(reply_parts).strip())
        # 若本轮包含专家团队成员派工（ask_agent），将各成员发言前置展示，再附上团队主持人收尾总结
        team_member_blocks: list[str] = []
        for call in turn_stats.get("tool_calls", []):
            meta = call.get("metadata")
            if isinstance(meta, dict) and meta.get("team_dispatch") and meta.get("member_reply"):
                speaker = str(meta.get("speaker_agent") or "团队成员").strip()
                member_text = str(meta.get("member_reply") or "").strip()
                if member_text:
                    team_member_blocks.append(f"### 👤 {speaker}\n{member_text}")
        if team_member_blocks:
            joined_members = "\n\n---\n\n".join(team_member_blocks)
            if reply:
                reply = f"{joined_members}\n\n---\n\n**🎯 团队主持人总结**：\n{reply}"
            else:
                reply = joined_members
            prefers_chinese = _prefers_chinese_progress(user_prompt) or _is_dingtalk_channel_name(
                message.channel
            )
            kb_citations = _extract_kb_citations_from_tool_calls(turn_stats.get("tool_calls", []))
            kb_footer = _format_kb_citations_footer(
                kb_citations,
                reply_text=reply,
                prefers_chinese=prefers_chinese,
            )
            if kb_footer and reply:
                reply = f"{reply}\n\n{kb_footer}"
            send_media, overflow_note = _split_outbound_artifacts(
                artifact_paths, prefers_chinese=prefers_chinese
            )
            if send_media and not reply:
                reply = (
                    "📎 文件已生成，见附件。"
                    if prefers_chinese
                    else "📎 Generated files are attached."
                )
            if overflow_note:
                reply = f"{reply}\n\n{overflow_note}" if reply else overflow_note
            if reply:
                yield GatewayStreamUpdate(
                    kind="final",
                    text=reply,
                    metadata={"_session_key": session_key, "_artifact_paths": send_media},
                )
            return

        await self._save_snapshot(bundle, session_key, user_prompt)

    async def _stream_engine_message(
        self,
        *,
        bundle: RuntimeBundle,
        message: InboundMessage,
        session_key: str,
        user_prompt: str,
        user_message: ConversationMessage | str,
    ):
        agent_name = self._session_agents.get(session_key) or self._agent_name_for_message(message)
        agent_def = self._resolve_agent_definition(agent_name)
        if user_prompt and "@" in user_prompt:
            from ohmo.gateway.routers.teams import extract_mentioned_experts

            if extract_mentioned_experts(user_prompt) and hasattr(bundle, "tool_registry"):
                from openharness.tools.team_collab_tools import AgentListTool, AskAgentTool

                if bundle.tool_registry.get("agent_list") is None:
                    bundle.tool_registry.register(AgentListTool())
                if bundle.tool_registry.get("ask_agent") is None:
                    bundle.tool_registry.register(AskAgentTool())
        bundle.engine.set_system_prompt(
            self._runtime_system_prompt(bundle, user_prompt, agent_def=agent_def)
        )
        reply_parts: list[str] = []
        artifact_paths: list[str] = []
        turn_stats: dict = {"tool_calls": [], "error": None}
        started_at = time.monotonic()
        yield GatewayStreamUpdate(
            kind="progress",
            text=_format_channel_progress(
                channel=message.channel,
                kind="thinking",
                text="Thinking...",
                session_key=session_key,
                content=user_prompt,
            ),
            metadata={"_progress": True, "_session_key": session_key},
        )
        try:
            async for event in bundle.engine.submit_message(user_message):
                image_retry_reason = (
                    _image_input_retry_reason(event.message, bundle.engine.messages)
                    if isinstance(event, ErrorEvent)
                    else None
                )
                if image_retry_reason is not None:
                    logger.warning(
                        "ohmo runtime image input rejected; retrying without image blocks "
                        "session_key=%s session_id=%s reason=%s message=%r",
                        session_key,
                        bundle.session_id,
                        image_retry_reason,
                        _content_snippet(event.message),
                    )
                    _strip_image_blocks_from_engine_history(
                        bundle.engine,
                        reason=image_retry_reason,
                    )
                    yield GatewayStreamUpdate(
                        kind="progress",
                        text=_format_channel_progress(
                            channel=message.channel,
                            kind=(
                                "invalid_image_fallback"
                                if image_retry_reason == "invalid"
                                else "image_fallback"
                            ),
                            text=event.message,
                            session_key=session_key,
                            content=user_prompt,
                        ),
                        metadata={
                            "_progress": True,
                            "_session_key": session_key,
                            "_image_fallback": True,
                            "_image_fallback_reason": image_retry_reason,
                        },
                    )
                    async for retry_event in bundle.engine.continue_pending(
                        max_turns=bundle.engine.max_turns
                    ):
                        async for update in self._convert_stream_event(
                            event=retry_event,
                            bundle=bundle,
                            message=message,
                            session_key=session_key,
                            content=user_prompt,
                            reply_parts=reply_parts,
                            artifact_paths=artifact_paths,
                            turn_stats=turn_stats,
                        ):
                            yield update
                    break
                async for update in self._convert_stream_event(
                    event=event,
                    bundle=bundle,
                    message=message,
                    session_key=session_key,
                    content=user_prompt,
                    reply_parts=reply_parts,
                    artifact_paths=artifact_paths,
                    turn_stats=turn_stats,
                ):
                    yield update
        except MaxTurnsExceeded as exc:
            yield GatewayStreamUpdate(
                kind="error",
                text=f"Stopped after {exc.max_turns} turns (max_turns).",
                metadata={"_session_key": session_key},
            )
            await self._save_snapshot(bundle, session_key, user_prompt)
            self._record_invocation(
                bundle=bundle,
                session_key=session_key,
                user_prompt=str(message.content or "") or user_prompt,
                response_text="".join(reply_parts).strip(),
                tool_calls=turn_stats["tool_calls"],
                status="error",
                error=f"Stopped after {exc.max_turns} turns (max_turns).",
                started_at=started_at,
            )
            return
        await self._save_snapshot(bundle, session_key, user_prompt)
        self._record_invocation(
            bundle=bundle,
            session_key=session_key,
            user_prompt=str(message.content or "") or user_prompt,
            response_text="".join(reply_parts).strip(),
            tool_calls=turn_stats["tool_calls"],
            status="error" if turn_stats.get("error") else "completed",
            error=turn_stats.get("error"),
            started_at=started_at,
        )
        reply = _strip_channel_thinking("".join(reply_parts).strip())
        # 若本轮包含专家团队成员派工（ask_agent），将各成员发言前置展示，再附上团队主持人收尾总结
        team_member_blocks: list[str] = []
        for call in turn_stats.get("tool_calls", []):
            meta = call.get("metadata")
            if isinstance(meta, dict) and meta.get("team_dispatch") and meta.get("member_reply"):
                speaker = str(meta.get("speaker_agent") or "团队成员").strip()
                member_text = str(meta.get("member_reply") or "").strip()
                if member_text:
                    team_member_blocks.append(f"### 👤 {speaker}\n{member_text}")
        if team_member_blocks:
            joined_members = "\n\n---\n\n".join(team_member_blocks)
            if reply:
                reply = f"{joined_members}\n\n---\n\n**🎯 团队主持人总结**：\n{reply}"
            else:
                reply = joined_members
        prefers_chinese = _prefers_chinese_progress(user_prompt) or _is_dingtalk_channel_name(
            message.channel
        )
        kb_citations = _extract_kb_citations_from_tool_calls(turn_stats.get("tool_calls", []))
        kb_footer = _format_kb_citations_footer(
            kb_citations,
            reply_text=reply,
            prefers_chinese=prefers_chinese,
        )
        if kb_footer and reply:
            reply = f"{reply}\n\n{kb_footer}"
        send_media, overflow_note = _split_outbound_artifacts(
            artifact_paths, prefers_chinese=prefers_chinese
        )
        if send_media and not reply:
            reply = (
                "📎 文件已生成，见附件。" if prefers_chinese else "📎 Generated files are attached."
            )
        if overflow_note:
            reply = f"{reply}\n\n{overflow_note}" if reply else overflow_note
        if reply:
            logger.info(
                "ohmo runtime processing complete session_key=%s session_id=%s reply=%r media=%s",
                session_key,
                bundle.session_id,
                _content_snippet(reply),
                len(send_media),
            )
            yield GatewayStreamUpdate(
                kind="final",
                text=reply,
                metadata={"_session_key": session_key, "_artifact_paths": send_media},
            )

    async def _convert_stream_event(
        self,
        *,
        event,
        bundle: RuntimeBundle,
        message: InboundMessage,
        session_key: str,
        content: str,
        reply_parts: list[str],
        artifact_paths: list[str],
        turn_stats: dict | None = None,
    ):
        if isinstance(event, AssistantTextDelta):
            reply_parts.append(event.text)
            return
        if isinstance(event, CompactProgressEvent):
            logger.info(
                "ohmo runtime compact progress session_key=%s session_id=%s phase=%s trigger=%s attempt=%s",
                session_key,
                bundle.session_id,
                event.phase,
                event.trigger,
                event.attempt,
            )
            rendered = _format_channel_progress(
                channel=message.channel,
                kind="compact_progress",
                text=event.message or "",
                session_key=session_key,
                content=content,
                compact_phase=event.phase,
                compact_trigger=event.trigger,
                attempt=event.attempt,
            )
            if rendered:
                yield GatewayStreamUpdate(
                    kind="progress",
                    text=rendered,
                    metadata={"_progress": True, "_session_key": session_key, "_compact": True},
                )
            return
        if isinstance(event, StatusEvent):
            logger.info(
                "ohmo runtime status session_key=%s session_id=%s message=%r",
                session_key,
                bundle.session_id,
                _content_snippet(event.message),
            )
            yield GatewayStreamUpdate(
                kind="progress",
                text=_format_channel_progress(
                    channel=message.channel,
                    kind="status",
                    text=event.message,
                    session_key=session_key,
                    content=content,
                ),
                metadata={"_progress": True, "_session_key": session_key},
            )
            return
        if isinstance(event, ToolExecutionStarted):
            if turn_stats is not None:
                turn_stats.setdefault("tool_calls", []).append(
                    {
                        "tool_name": event.tool_name,
                        "tool_input": event.tool_input,
                        "output": None,
                        "is_error": None,
                        "metadata": None,
                    }
                )
            summary = _summarize_tool_input(event.tool_name, event.tool_input)
            logger.info(
                "ohmo runtime tool start session_key=%s session_id=%s tool=%s summary=%r",
                session_key,
                bundle.session_id,
                event.tool_name,
                summary,
            )
            hint = f"Using {event.tool_name}"
            if summary:
                hint = f"{hint}: {summary}"
            yield GatewayStreamUpdate(
                kind="tool_hint",
                text=_format_channel_progress(
                    channel=message.channel,
                    kind="tool_hint",
                    text=hint,
                    session_key=session_key,
                    content=content,
                    tool_name=event.tool_name,
                    tool_input=event.tool_input,
                ),
                metadata={
                    "_progress": True,
                    "_tool_hint": True,
                    "_session_key": session_key,
                },
            )
            return
        if isinstance(event, ToolExecutionCompleted):
            if turn_stats is not None:
                for call in reversed(turn_stats.get("tool_calls", [])):
                    if call.get("tool_name") == event.tool_name and call.get("output") is None:
                        call["output"] = event.output
                        call["is_error"] = event.is_error
                        call["metadata"] = event.metadata
                        break
            logger.info(
                "ohmo runtime tool complete session_key=%s session_id=%s tool=%s",
                session_key,
                bundle.session_id,
                event.tool_name,
            )
            if not event.is_error:
                for path in _artifact_paths_from_tool_metadata(
                    event.metadata, self._artifact_roots
                ):
                    # Keep last-write order so repeated writes surface once, at the end.
                    if path in artifact_paths:
                        artifact_paths.remove(path)
                    artifact_paths.append(path)
                meta = event.metadata if isinstance(event.metadata, dict) else {}
                if event.tool_name == "ask_agent" and meta.get("team_dispatch"):
                    speaker = str(meta.get("speaker_agent") or "团队成员").strip()
                    sub_calls = meta.get("tool_calls") if isinstance(meta.get("tool_calls"), list) else []
                    kb_count = sum(
                        1
                        for c in sub_calls
                        if isinstance(c, dict) and c.get("tool_name") == "kb_search"
                    )
                    kb_note = f"（已检索企业知识库 {kb_count} 次）" if kb_count > 0 else ""
                    yield GatewayStreamUpdate(
                        kind="tool_hint",
                        text=f"✅ 【{speaker}】已完成分析{kb_note}",
                        metadata={
                            "_progress": True,
                            "_tool_hint": True,
                            "_session_key": session_key,
                        },
                    )
            return
        if isinstance(event, ErrorEvent):
            if turn_stats is not None:
                turn_stats["error"] = event.message
            logger.error(
                "ohmo runtime error session_key=%s session_id=%s message=%r",
                session_key,
                bundle.session_id,
                _content_snippet(event.message),
            )
            yield GatewayStreamUpdate(
                kind="error",
                text=event.message,
                metadata={"_session_key": session_key},
            )
            return
        if isinstance(event, AssistantTurnComplete):
            await self._save_snapshot(bundle, session_key, content)
            if not reply_parts:
                reply_parts.append(event.message.text.strip())
            if self._is_output_limit_stop_reason(getattr(event, "stop_reason", None)):
                if _prefers_chinese_progress(content) or _is_dingtalk_channel_name(message.channel):
                    reply_parts.append(
                        "\n\n> ⚠️ **系统提示**：本轮回复已达到单次最大输出长度限制。"
                        "请直接回复「继续」让助手接着输出剩余内容。"
                    )
                else:
                    reply_parts.append(
                        "\n\n[System notice] The model reached the max output token limit for this turn. "
                        "Reply with 'continue' to keep going, or raise max output tokens in model settings."
                    )

    @staticmethod
    def _is_output_limit_stop_reason(stop_reason: str | None) -> bool:
        return (stop_reason or "").strip().lower() in {
            "length",
            "max_tokens",
            "max_completion_tokens",
        }

    async def _save_snapshot(
        self, bundle: RuntimeBundle, session_key: str, user_prompt: str
    ) -> None:
        tool_metadata = dict(getattr(bundle.engine, "tool_metadata", {}) or {})
        # Never persist process-local production identity capabilities in session snapshots.
        tool_metadata.pop("_issue_capability", None)
        session_metadata = self._session_metadata.get(session_key, {})
        self._session_backend.save_snapshot(
            cwd=self._cwd,
            model=bundle.current_settings().model,
            system_prompt=self._runtime_system_prompt(bundle, user_prompt),
            messages=bundle.engine.messages,
            usage=bundle.engine.total_usage,
            session_id=bundle.session_id,
            session_key=session_key,
            agent_name=session_metadata.get("agent_name") or self._session_agents.get(session_key),
            channel=session_metadata.get("channel"),
            platform=session_metadata.get("platform"),
            bot_name=session_metadata.get("bot_name"),
            chat_id=session_metadata.get("chat_id"),
            sender_id=session_metadata.get("sender_id"),
            sender_name=session_metadata.get("sender_name"),
            tool_metadata=tool_metadata,
        )
        logger.info(
            "ohmo runtime saved snapshot session_key=%s session_id=%s message_count=%s",
            session_key,
            bundle.session_id,
            len(bundle.engine.messages),
        )

    def _turn_usage_delta(self, session_key: str, bundle: RuntimeBundle) -> UsageSnapshot:
        """Per-turn usage: the reused engine accumulates across turns, so diff
        against the last recorded total. A rebuilt/cleared engine restarts its
        counter from zero, which shows up as a shrinking total."""
        total = getattr(bundle.engine, "total_usage", None)
        current_in = int(getattr(total, "input_tokens", 0) or 0)
        current_out = int(getattr(total, "output_tokens", 0) or 0)
        base_in, base_out = self._session_usage_baseline.get(session_key, (0, 0))
        if current_in < base_in or current_out < base_out:
            base_in = base_out = 0
        self._session_usage_baseline[session_key] = (current_in, current_out)
        return UsageSnapshot(
            input_tokens=current_in - base_in, output_tokens=current_out - base_out
        )

    def _record_invocation(
        self,
        *,
        bundle: RuntimeBundle,
        session_key: str,
        user_prompt: str,
        response_text: str,
        tool_calls: list,
        status: str,
        error: str | None,
        started_at: float,
    ) -> None:
        """Persist one channel turn as an invocation record so remote traffic
        (DingTalk etc.) shows up in metrics alongside web/api calls. History
        lives in the session snapshot, so messages stay empty per turn."""
        metadata = self._session_metadata.get(session_key, {})
        channel = metadata.get("channel") or "remote"
        try:
            model = bundle.current_settings().model or ""
        except Exception:
            model = getattr(bundle.engine, "model", "") or ""
        try:
            save_invocation_record(
                cwd=self._cwd,
                workspace=self._workspace,
                model=model,
                system_prompt="",
                messages=[],
                usage=self._turn_usage_delta(session_key, bundle),
                session_id=bundle.session_id,
                agent_name=metadata.get("agent_name") or self._session_agents.get(session_key),
                channel=channel,
                platform=metadata.get("platform") or channel,
                sender_id=metadata.get("sender_id"),
                sender_name=metadata.get("sender_name"),
                request_content=user_prompt,
                response_text=response_text or None,
                status=status,
                tool_calls=tool_calls,
                error=error,
                trace_id=get_trace_id(),
                duration_ms=int((time.monotonic() - started_at) * 1000),
            )
        except Exception:
            logger.exception(
                "Failed to persist invocation record session_key=%s session_id=%s",
                session_key,
                bundle.session_id,
            )

    async def _refresh_bundle(
        self,
        session_key: str,
        bundle: RuntimeBundle,
        latest_user_prompt: str | None,
    ) -> RuntimeBundle:
        snapshot = sanitize_conversation_messages(list(bundle.engine.messages))
        prior_session_id = bundle.session_id
        await close_runtime(bundle)
        agent_def = self._resolve_agent_definition(self._session_agents.get(session_key))
        from openharness.config import load_settings
        from openharness.config.model_catalog import resolve_agent_settings

        refreshed = await build_runtime(
            resolved_settings=resolve_agent_settings(load_settings(), agent_def),
            cwd=self._cwd,
            model=self._model_for_agent(agent_def),
            max_turns=agent_def.max_turns if agent_def and agent_def.max_turns else self._max_turns,
            system_prompt=self._base_system_prompt(agent_def),
            active_profile=self._provider_profile,
            permission_mode=agent_def.permission_mode if agent_def else None,
            session_backend=self._session_backend,
            enforce_max_turns=self._max_turns is not None
            or bool(agent_def and agent_def.max_turns),
            restore_messages=[message.model_dump(mode="json") for message in snapshot],
            restore_tool_metadata=getattr(bundle.engine, "tool_metadata", {}) or {},
            extra_skill_dirs=(str(get_skills_dir(self._workspace)),),
            extra_plugin_roots=(str(get_plugins_dir(self._workspace)),),
            memory_backend=create_memory_command_backend(self._workspace),
            include_project_memory=False,
        )
        self._apply_agent_tool_policy(refreshed, agent_def)
        refreshed.session_id = prior_session_id
        await start_runtime(refreshed)
        refreshed.engine.set_system_prompt(
            self._runtime_system_prompt(refreshed, latest_user_prompt)
        )
        self._bundles[session_key] = refreshed
        logger.info(
            "ohmo runtime refreshed session_key=%s session_id=%s message_count=%s",
            session_key,
            refreshed.session_id,
            len(refreshed.engine.messages),
        )
        return refreshed

    async def reset_session(self, session_key: str) -> bool:
        """Close an active bundle and drop the latest snapshot pointer for a session key."""
        reset_any = False
        bundle = self._bundles.pop(session_key, None)
        if bundle is not None:
            await close_runtime(bundle)
            reset_any = True
        if self._session_backend.delete_latest_for_session_key(session_key):
            reset_any = True
        self._session_agents.pop(session_key, None)
        self._session_metadata.pop(session_key, None)
        self._session_last_active_at.pop(session_key, None)
        return reset_any

    def _runtime_system_prompt(
        self,
        bundle: RuntimeBundle,
        latest_user_prompt: str | None,
        *,
        agent_def: AgentDefinition | None = None,
    ) -> str:
        if not hasattr(bundle, "current_settings"):
            base_prompt = build_ohmo_system_prompt(
                self._cwd, workspace=self._workspace, extra_prompt=None
            )
        else:
            settings = bundle.current_settings()
            if not hasattr(settings, "system_prompt"):
                base_prompt = build_ohmo_system_prompt(
                    self._cwd, workspace=self._workspace, extra_prompt=None
                )
            else:
                base_prompt = build_runtime_system_prompt(
                    settings,
                    cwd=self._cwd,
                    latest_user_prompt=latest_user_prompt,
                    extra_skill_dirs=getattr(bundle, "extra_skill_dirs", ()),
                    extra_plugin_roots=getattr(bundle, "extra_plugin_roots", ()),
                    include_project_memory=False,
                )
        if latest_user_prompt and "@" in latest_user_prompt:
            from ohmo.gateway.routers.teams import build_team_roster_prompt_suffix

            dynamic_suffix = build_team_roster_prompt_suffix(
                agent_def, user_text=latest_user_prompt
            )
            if dynamic_suffix and dynamic_suffix not in base_prompt:
                # 避免重复拼接静态花名册头部，若已有花名册则仅追加本轮 @指定专家 强制派工段
                if (
                    "## 当前团队成员花名册" in base_prompt
                    and "### 【本轮用户 @指定专家 强制派工指令】" in dynamic_suffix
                ):
                    idx = dynamic_suffix.index("### 【本轮用户 @指定专家 强制派工指令】")
                    base_prompt = f"{base_prompt}\n\n{dynamic_suffix[idx:]}"
                else:
                    base_prompt = f"{base_prompt}{dynamic_suffix}"
        if (
            hasattr(bundle, "engine")
            and len(getattr(bundle.engine, "messages", []) or []) >= 2
        ):
            topic_isolation_rule = (
                "\n\n## 即时通讯多轮对话防干扰准则\n"
                "用户在钉钉/微信/飞书等移动端聊天窗口中通常不会手动点击“新建对话”，可能在同一窗口中直接切换新话题。\n"
                "1. 收到最新消息时，请先判断其是否与上一轮对话属于同一个连续任务；\n"
                "2. **若最新消息是一个全新的独立问题、新的业务/标准查询或上传了新的独立图片/单据，请完全聚焦于最新消息本身，主动忽略历史记录中不相关的旧话题、旧数据与旧结论，严禁将前面轮次的无关信息混入本次回答**；\n"
                "3. 仅当最新消息明确是对上一轮内容的追问、补充、修改或确认时，才结合上一轮上下文回答。"
            )
            if "即时通讯多轮对话防干扰准则" not in base_prompt:
                base_prompt = f"{base_prompt}{topic_isolation_rule}"
        return base_prompt

    @staticmethod
    def _agent_name_for_message(message: InboundMessage) -> str | None:
        raw = message.metadata.get("default_agent")
        if not isinstance(raw, str):
            return None
        return raw.strip() or None

    def _session_metadata_for_message(self, message: InboundMessage) -> dict[str, str | None]:
        agent_name = self._agent_name_for_message(message)
        return {
            "channel": message.channel.split(":", 1)[0],
            "platform": str(message.metadata.get("platform") or message.channel.split(":", 1)[0]),
            "bot_name": _optional_str(message.metadata.get("bot_name")),
            "agent_name": agent_name,
            "chat_id": message.chat_id,
            "sender_id": message.sender_id,
            "sender_name": _optional_str(message.metadata.get("sender_name")),
        }

    @staticmethod
    def _resolve_agent_definition(agent_name: str | None) -> AgentDefinition | None:
        if not agent_name:
            return None
        return get_agent_definition(agent_name)

    def _base_system_prompt(self, agent_def: AgentDefinition | None) -> str:
        if agent_def is None:
            return build_ohmo_system_prompt(self._cwd, workspace=self._workspace, extra_prompt=None)
        from ohmo.gateway.routers.teams import build_team_roster_prompt_suffix

        return (agent_def.system_prompt or "") + build_team_roster_prompt_suffix(agent_def)

    def _model_for_agent(self, agent_def: AgentDefinition | None) -> str | None:
        if agent_def is not None and agent_def.model and agent_def.model != "inherit":
            return agent_def.model
        return self._model

    @staticmethod
    def _apply_agent_tool_policy(bundle: RuntimeBundle, agent_def: AgentDefinition | None) -> None:
        if hasattr(bundle, "tool_registry"):
            apply_agent_tool_policy(bundle.tool_registry, agent_def)
        if (
            agent_def is not None
            and getattr(agent_def, "kind", "expert") == "team"
            and hasattr(bundle, "engine")
            and hasattr(bundle.engine, "tool_metadata")
            and isinstance(bundle.engine.tool_metadata, dict)
        ):
            bundle.engine.tool_metadata["team_name"] = agent_def.name
            bundle.engine.tool_metadata["team_member_ids"] = list(
                getattr(agent_def, "member_ids", None) or []
            )


def _apply_channel_context_metadata(
    bundle: RuntimeBundle,
    message: InboundMessage,
    session_key: str,
) -> None:
    """Expose channel context to internal agent-side proxy routes."""
    metadata = getattr(bundle.engine, "tool_metadata", None)
    if not isinstance(metadata, dict):
        metadata = {}
        try:
            setattr(bundle.engine, "tool_metadata", metadata)
        except Exception:
            logger.debug("unable to attach channel context metadata", exc_info=True)
            return
    # Keep the most recent attachment-bearing message around: confirm-style
    # follow-ups ("确认入库") carry no media, but downstream API auto-fill
    # (BoardMemo Insert attachments/idempotency) needs the original photo turn.
    previous_context = metadata.get("channel_context")
    previous_context = previous_context if isinstance(previous_context, dict) else {}
    current_paths = list(message.media or [])
    message_id = _optional_str(message.metadata.get("message_id"))
    if current_paths:
        last_attachment_paths = current_paths
        last_attachment_message_id = message_id
    else:
        last_attachment_paths = list(previous_context.get("last_attachment_paths") or [])
        last_attachment_message_id = _optional_str(
            previous_context.get("last_attachment_message_id")
        )
    channel_context = {
        "channel": message.channel.split(":", 1)[0],
        "raw_channel": message.channel,
        "chat_id": message.chat_id,
        "sender_id": message.sender_id,
        "source_sender_id": _optional_str(message.metadata.get("source_sender_id")),
        "raw_sender_id": _optional_str(message.metadata.get("raw_sender_id")),
        "source_corp_id": _optional_str(message.metadata.get("source_corp_id")),
        "source_app_id": _optional_str(message.metadata.get("source_app_id")),
        "default_agent": _optional_str(message.metadata.get("default_agent")),
        "sender_name": _optional_str(message.metadata.get("sender_name")),
        "message_id": message_id,
        "conversation_id": _optional_str(message.metadata.get("conversation_id")),
        "session_key": session_key,
        "timestamp": message.timestamp.isoformat() if message.timestamp else "",
        "attachment_paths": current_paths,
        "last_attachment_paths": last_attachment_paths,
        "last_attachment_message_id": last_attachment_message_id,
    }
    if message.metadata.get("async_board_recognition") is True:
        channel_context["async_board_recognition"] = True
        channel_context["board_batch_id"] = _optional_str(message.metadata.get("board_batch_id"))
        channel_context["board_image_id"] = _optional_str(message.metadata.get("board_image_id"))
        channel_context["board_idempotency_key"] = _optional_str(
            message.metadata.get("board_idempotency_key")
        )
        channel_context["board_business_domain"] = _optional_str(
            message.metadata.get("board_business_domain")
        )
        attachment_urls = message.metadata.get("attachment_urls")
        if isinstance(attachment_urls, list):
            channel_context["attachment_urls"] = [
                dict(item) for item in attachment_urls if isinstance(item, dict)
            ]
    from openharness.utils.production_issue_identity import bind_session, IssueIdentityError

    previous_capability = metadata.pop("_issue_capability", None)
    capability = message.metadata.get("_issue_capability")
    if capability:
        try:
            bind_session(capability, session_key, previous_capability)
            metadata["_issue_capability"] = capability
        except IssueIdentityError:
            pass  # ordinary channels remain usable; issue operations fail closed
    metadata["channel_context"] = channel_context


def _content_snippet(text: str, *, limit: int = 160) -> str:
    """Return a compact single-line preview for logs."""
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3] + "..."


def _compute_artifact_roots(*candidates: object) -> list[Path]:
    """Resolve directories that generated files may legitimately live under."""
    roots: list[Path] = []
    for raw in (*candidates, get_data_dir() / "tool_artifacts"):
        if not raw:
            continue
        try:
            root = Path(str(raw)).expanduser().resolve()
        except Exception:
            continue
        if root not in roots:
            roots.append(root)
    return roots


def _artifact_paths_from_tool_metadata(metadata: object, roots: list[Path]) -> list[str]:
    """Extract validated local file paths from a tool result's artifact metadata."""
    if not isinstance(metadata, dict):
        return []
    raw_artifacts = metadata.get("artifacts")
    if not isinstance(raw_artifacts, list):
        return []
    paths: list[str] = []
    for raw_artifact in raw_artifacts:
        if not isinstance(raw_artifact, dict):
            continue
        raw_path = raw_artifact.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        try:
            path = Path(raw_path).expanduser().resolve()
        except Exception:
            continue
        if not path.is_file() or not any(path.is_relative_to(root) for root in roots):
            continue
        if any(part in IGNORED_ARTIFACT_DIRS for part in path.parts):
            continue
        if str(path) not in paths:
            paths.append(str(path))
    return paths


def _split_outbound_artifacts(paths: list[str], *, prefers_chinese: bool) -> tuple[list[str], str]:
    """Return (paths to attach, overflow note) honouring the per-reply cap."""
    if len(paths) <= _MAX_OUTBOUND_ARTIFACTS:
        return list(paths), ""
    send = paths[-_MAX_OUTBOUND_ARTIFACTS:]
    skipped = [Path(path).name for path in paths[:-_MAX_OUTBOUND_ARTIFACTS]]
    if prefers_chinese:
        note = (
            f"📎 本轮共生成 {len(paths)} 个文件，已随消息发送最新 {len(send)} 个。"
            f"未发送：{'、'.join(skipped)}。"
        )
    else:
        note = (
            f"📎 {len(paths)} files were generated this turn; the latest {len(send)} are attached. "
            f"Not sent: {', '.join(skipped)}."
        )
    return send, note


def _summarize_tool_input(tool_name: str, tool_input: dict[str, object]) -> str:
    if not tool_input:
        return ""
    for key in ("url", "query", "pattern", "path", "file_path", "command"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip()
            return text if len(text) <= 120 else text[:120] + "..."
    try:
        raw = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
    except TypeError:
        raw = str(tool_input)
    return raw if len(raw) <= 120 else raw[:120] + "..."


_CHANNEL_THINKING_BLOCK_RE = re.compile(
    r"<(?:think|thinking)>[\s\S]*?</(?:think|thinking)>\s*",
    re.IGNORECASE,
)
_CHANNEL_THINKING_OPEN_RE = re.compile(r"<(?:think|thinking)>", re.IGNORECASE)
_CHANNEL_THINKING_CLOSE_RE = re.compile(r"</(?:think|thinking)>", re.IGNORECASE)
_CHANNEL_THINKING_TAG_RE = re.compile(r"</?(?:think|thinking)>", re.IGNORECASE)


def _is_dingtalk_channel_name(channel: str | None) -> bool:
    raw = str(channel or "").strip().lower()
    return raw == "dingtalk" or raw.startswith("dingtalk:")


def _strip_channel_thinking(text: str) -> str:
    """剥离通道回复中的 <think>/<thinking> 块，防止内部思考过程直接发送给终端用户。"""
    if not text:
        return ""
    cleaned = _CHANNEL_THINKING_BLOCK_RE.sub("", text)
    while True:
        close_match = _CHANNEL_THINKING_CLOSE_RE.search(cleaned)
        if close_match is None:
            break
        open_match = _CHANNEL_THINKING_OPEN_RE.search(cleaned)
        if open_match is not None and open_match.start() < close_match.start():
            break
        cleaned = cleaned[close_match.end() :]
    open_match = _CHANNEL_THINKING_OPEN_RE.search(cleaned)
    if open_match is not None:
        cleaned = cleaned[: open_match.start()]
    cleaned = cleaned.strip()
    if cleaned:
        return cleaned
    return _CHANNEL_THINKING_TAG_RE.sub("", text).strip()


def _parse_json_candidate(raw: object) -> dict | list | None:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    for candidate in (stripped,):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    start_idx = stripped.find("{")
    end_idx = stripped.rfind("}")
    if start_idx != -1 and end_idx > start_idx:
        try:
            return json.loads(stripped[start_idx : end_idx + 1])
        except Exception:
            return None
    return None


def _extract_kb_citations_from_tool_calls(
    tool_calls: list[dict[str, object]] | None,
) -> list[dict[str, object]]:
    """从本轮工具调用结果中提取企业知识库 (/Kb/Recall) 命中的参考文档来源。"""
    if not tool_calls:
        return []
    by_title: dict[str, dict[str, object]] = {}
    for call in tool_calls:
        if not isinstance(call, dict) or call.get("is_error"):
            continue
        tool_input = call.get("tool_input")
        if isinstance(tool_input, dict):
            path = str(tool_input.get("path") or "")
            if path and "kb/recall" not in path.lower():
                continue
        parsed = _parse_json_candidate(call.get("output"))
        if not isinstance(parsed, dict):
            continue
        containers = [
            parsed,
            parsed.get("data") if isinstance(parsed.get("data"), dict) else None,
            parsed.get("backResult") if isinstance(parsed.get("backResult"), dict) else None,
            parsed.get("result") if isinstance(parsed.get("result"), dict) else None,
        ]
        chunks: list[object] = []
        for container in containers:
            if not isinstance(container, dict):
                continue
            for key in ("chunks", "items", "records", "documents", "results"):
                candidate_list = container.get(key)
                if isinstance(candidate_list, list) and candidate_list:
                    chunks = candidate_list
                    break
            if chunks:
                break
        for item in chunks:
            if not isinstance(item, dict):
                continue
            title = str(
                item.get("documentTitle")
                or item.get("docTitle")
                or item.get("title")
                or item.get("fileName")
                or item.get("documentName")
                or ""
            ).strip()
            if not title:
                continue
            raw_score = (
                item.get("rerankScore")
                if item.get("rerankScore") is not None
                else item.get("score")
            )
            score: float | None = None
            if isinstance(raw_score, (int, float)):
                score = float(raw_score)
            section = str(item.get("sectionPath") or item.get("section") or "").strip()
            existing = by_title.get(title)
            if existing is None or (
                score is not None
                and (existing.get("score") is None or score > float(existing["score"]))
            ):
                by_title[title] = {
                    "title": title,
                    "score": score,
                    "section": section,
                }
    citations = list(by_title.values())
    citations.sort(
        key=lambda item: float(item["score"]) if isinstance(item.get("score"), (int, float)) else -1.0,
        reverse=True,
    )
    return citations[:4]


def _format_kb_citations_footer(
    citations: list[dict[str, object]],
    *,
    reply_text: str,
    prefers_chinese: bool = True,
) -> str:
    """将知识库命中文档格式化为紧凑的 Markdown 引用注脚，附在通道回复末尾。"""
    if not citations or not reply_text:
        return ""
    if "参考知识库" in reply_text or "📚" in reply_text:
        return ""
    parts: list[str] = []
    for item in citations[:4]:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        score = item.get("score")
        score_label = ""
        if isinstance(score, (int, float)):
            if 0 < score <= 1:
                score_label = f"（{round(score * 100)}%）" if prefers_chinese else f" ({round(score * 100)}%)"
            elif score > 1:
                score_label = f"（{score:.1f}）" if prefers_chinese else f" ({score:.1f})"
        if prefers_chinese:
            parts.append(f"《{title}》{score_label}")
        else:
            parts.append(f'"{title}"{score_label}')
    if not parts:
        return ""
    if prefers_chinese:
        return "---\n> 📚 **参考知识库**：" + "、".join(parts)
    return "---\n> 📚 **Knowledge Sources**: " + ", ".join(parts)


def _format_chinese_tool_hint(
    tool_name: str | None,
    tool_input: dict[str, object] | None,
    fallback_text: str,
) -> str:
    """将工具调用提示转换为符合中文业务语境的直观描述。"""
    name = str(tool_name or "").strip()
    inp = tool_input if isinstance(tool_input, dict) else {}
    if name == "kb_search":
        query = str(inp.get("query") or "").strip()
        if query:
            short_q = query if len(query) <= 36 else query[:35] + "…"
            return f"🔎 正在检索企业知识库：「{short_q}」…"
        return "🔎 正在检索企业知识库…"
    if name == "ask_agent":
        target = str(inp.get("agent_name") or inp.get("name") or inp.get("expert") or "").strip()
        task_desc = str(inp.get("message") or inp.get("prompt") or "").strip()
        first_line = task_desc.splitlines()[0].strip() if task_desc else ""
        if len(first_line) > 32:
            first_line = first_line[:31] + "…"
        if target and first_line:
            return f"🤝 正在调度【{target}】协同处理：{first_line}"
        if target:
            return f"🤝 正在调度【{target}】协同会诊…"
        return "🤝 正在调度团队成员协同处理…"
    if name == "agent_list":
        return "📋 正在核对团队成员名单与职责分工…"
    if name == "internal_api_request":
        path = str(inp.get("path") or "").strip()
        lowered = path.lower()
        body = inp.get("body") if isinstance(inp.get("body"), dict) else {}
        params = inp.get("params") if isinstance(inp.get("params"), dict) else {}
        if "kb/recall" in lowered:
            query = str(body.get("query") or params.get("query") or "").strip()
            if query:
                short_q = query if len(query) <= 36 else query[:35] + "…"
                return f"🛠️ 正在检索企业知识库：「{short_q}」"
            return "🛠️ 正在检索企业知识库…"
        if "kb/ingest" in lowered:
            return "🛠️ 正在沉淀经验至企业知识库…"
        if "boardmemo" in lowered:
            if "insert" in lowered or "update" in lowered:
                return "🛠️ 正在保存白板纪要记录…"
            return "🛠️ 正在查询白板纪要数据…"
        if "productionissue" in lowered:
            if any(k in lowered for k in ("insert", "assign", "resolve", "verify")):
                return "🛠️ 正在提交生产现场问题记录…"
            return "🛠️ 正在查询生产现场问题数据…"
    if fallback_text.startswith("Using "):
        return "🛠️ " + fallback_text.replace("Using ", "正在使用 ", 1)
    return fallback_text if fallback_text.startswith("🛠️ ") else f"🛠️ {fallback_text}"


def _format_channel_progress(
    *,
    channel: str,
    kind: str,
    text: str,
    session_key: str,
    content: str,
    compact_phase: str | None = None,
    compact_trigger: str | None = None,
    attempt: int | None = None,
    tool_name: str | None = None,
    tool_input: dict[str, object] | None = None,
) -> str:
    base_channel = str(channel or "").split(":", 1)[0]
    if base_channel not in {
        "feishu",
        "telegram",
        "slack",
        "discord",
        "matrix",
        "whatsapp",
        "email",
        "dingtalk",
        "qq",
        "wechat",
        "weixin",
        "wecom",
    }:
        return text
    prefers_chinese = _prefers_chinese_progress(content) or base_channel in {
        "dingtalk",
        "feishu",
        "weixin",
        "wecom",
    }
    if kind == "thinking":
        seed = f"{session_key}|{content}".encode("utf-8")
        phrases = _CHANNEL_THINKING_PHRASES if prefers_chinese else _CHANNEL_THINKING_PHRASES_EN
        idx = int(hashlib.sha256(seed).hexdigest(), 16) % len(phrases)
        return phrases[idx]
    if kind == "tool_hint":
        if prefers_chinese:
            return _format_chinese_tool_hint(tool_name, tool_input, text)
        return text if text.startswith("🛠️ ") else f"🛠️ {text}"
    if kind == "image_fallback":
        if prefers_chinese:
            return "🖼️ 当前模型不支持图片输入，我先改用附件路径和摘要继续。"
        return "🖼️ The active model does not support image input. I’ll retry with attachment paths and summaries."
    if kind == "invalid_image_fallback":
        if prefers_chinese:
            return "🖼️ 图片文件无法正常读取，我先移除损坏的图片并继续处理。"
        return "🖼️ The image file could not be decoded. I’ll remove the invalid image and continue."
    if kind == "status":
        normalized = text.strip()
        if normalized == "Auto-compacting conversation memory to keep things fast and focused.":
            if prefers_chinese:
                return "🧠 聊天有点长啦，我先帮你蹦蹦跳跳压缩一下记忆，马上带着重点回来～"
            return "🧠 This chat is getting long — I’m doing a quick memory squeeze and hopping right back with the good bits."
        if text.startswith(("🤔", "🧠", "✨", "🔎", "🪄", "🛠️", "🫧")):
            return text
        return f"🫧 {text}"
    if kind == "compact_progress":
        if compact_phase == "hooks_start":
            if prefers_chinese:
                if compact_trigger == "reactive":
                    return "🫧 上下文有点超长，我先准备压缩一下记忆，然后立刻继续重试～"
                return "🫧 我先把上下文和记忆准备一下，马上开始压缩重点～"
            if compact_trigger == "reactive":
                return "🫧 The context got too large. I’m preparing a quick memory compaction before retrying."
            return "🫧 Let me get the context ready before I compact the conversation."
        if compact_phase == "context_collapse_start":
            if prefers_chinese:
                return "🫧 我先把太长的上下文折叠一下，让后面的压缩更快一点～"
            return "🫧 I’m collapsing the oversized context first so compaction can move faster."
        if compact_phase == "context_collapse_end":
            if prefers_chinese:
                return "🫧 上下文已经先收紧了一层，继续压缩重点～"
            return "🫧 The context is trimmed down now. Continuing with the main compaction."
        if compact_phase in {"session_memory_start", "compact_start"}:
            if prefers_chinese:
                if compact_phase == "session_memory_start":
                    return "🧠 我先把前面的聊天重点悄悄捋顺一下，马上继续～"
                if compact_trigger == "reactive":
                    return "🧠 这轮上下文太长了，我先压缩一下记忆，然后马上继续重试～"
                return "🧠 聊天有点长啦，我先帮你悄悄压缩一下记忆，马上继续～"
            if compact_phase == "session_memory_start":
                return "🧠 Let me quickly condense the earlier parts of this chat, then I’ll keep going."
            if compact_trigger == "reactive":
                return (
                    "🧠 The context is too large for this turn. I’ll compact the memory and retry."
                )
            return "🧠 This chat is getting long. I’ll compact the memory and keep going."
        if compact_phase == "compact_retry":
            suffix = f" (attempt {attempt})" if attempt is not None else ""
            if prefers_chinese:
                return f"🔁 压缩记忆这一步有点卡，我换个方式再试一次{suffix}。"
            return f"🔁 Compaction got stuck, trying a lighter retry{suffix}."
        if compact_phase == "compact_failed":
            if prefers_chinese:
                return "⚠️ 这次记忆压缩没成功，我先跳过它继续处理你的消息。"
            return "⚠️ Memory compaction did not complete. I’m skipping it and continuing."
        return ""
    return text


def _build_inbound_user_message(
    message: InboundMessage,
    *,
    session_key: str | None = None,
    image_attachments_only: bool = False,
) -> ConversationMessage:
    """Convert an inbound channel message into user content blocks."""
    content: list[TextBlock | ImageBlock] = []
    speaker_context = _build_speaker_context(message)
    base = (message.content or "").strip()
    if speaker_context:
        content.append(TextBlock(text=speaker_context))
    if base:
        prefix = "\n\n" if content else ""
        content.append(TextBlock(text=prefix + base))

    attachment_notes = _build_attachment_notes(message.media)
    if attachment_notes:
        prefix = "\n\n" if content else ""
        content.append(TextBlock(text=prefix + attachment_notes))

    if image_attachments_only:
        image_count = sum(1 for path in message.media if _is_image_attachment(path))
        if image_count:
            prefix = "\n\n" if content else ""
            noun = "attachments" if image_count != 1 else "attachment"
            content.append(
                TextBlock(
                    text=(
                        f"{prefix}[Channel image attachments]\n"
                        f"{image_count} image {noun} retained for storage only. "
                        "Do not inspect, transcribe, summarize, or infer facts from image content. "
                        "Attachment metadata is hidden and will be added automatically only when "
                        "a ProductionIssue write is confirmed. Do not request or invent attachment "
                        "paths, and do not include this channel note in rawInput."
                    )
                )
            )

    invalid_image_names: list[str] = []
    for media_path in message.media:
        if not _is_image_attachment(media_path):
            continue
        if image_attachments_only:
            continue
        try:
            content.append(ImageBlock.from_path(media_path))
        except Exception:
            logger.exception("ohmo runtime failed to encode image attachment path=%s", media_path)
            invalid_image_names.append(os.path.basename(media_path) or "image")

    if invalid_image_names:
        prefix = "\n\n" if content else ""
        names = ", ".join(invalid_image_names)
        content.append(
            TextBlock(
                text=(
                    prefix
                    + "[Image attachment could not be decoded: "
                    + names
                    + ". Ask the user to resend the original image as a JPG or PNG file.]"
                )
            )
        )

    return ConversationMessage.from_user_content(content)


def _agent_stores_images_as_attachments(agent_def: AgentDefinition | None) -> bool:
    """Keep evidence-only images private for dedicated issue collection agents.

    A multi-skill assistant may need image input for its other tasks, such as
    whiteboard recognition. Merely listing the issue skill must not disable it.
    """
    if agent_def is None:
        return False
    skills = {
        str(skill).strip().lower() for skill in (agent_def.skills or []) if str(skill).strip()
    }
    return skills == {"production-site-issue"}


def _should_retry_without_image_input(
    error_message: str,
    messages: list[ConversationMessage],
) -> bool:
    """Return True when a provider rejects image input and history contains images."""
    return _image_input_retry_reason(error_message, messages) is not None


def _image_input_retry_reason(
    error_message: str,
    messages: list[ConversationMessage],
) -> str | None:
    """Classify retryable provider failures involving image content."""
    if not _history_has_image_blocks(messages):
        return None
    normalized = error_message.lower()
    invalid_image_signal = any(
        phrase in normalized
        for phrase in (
            "cannot identify image file",
            "could not identify image file",
            "invalid image",
            "corrupt image",
            "corrupted image",
            "failed to decode image",
            "unable to decode image",
            "image decode error",
        )
    )
    if invalid_image_signal:
        return "invalid"
    image_signal = any(
        phrase in normalized
        for phrase in (
            "image input",
            "image_url",
            "multimodal",
            "vision",
            "image content",
        )
    )
    rejection_signal = any(
        phrase in normalized
        for phrase in (
            "no endpoints found",
            "not support",
            "does not support",
            "unsupported",
            "cannot support",
            "can't support",
        )
    )
    return "unsupported" if image_signal and rejection_signal else None


def _history_has_image_blocks(messages: list[ConversationMessage]) -> bool:
    return any(
        any(isinstance(block, ImageBlock) for block in message.content) for message in messages
    )


def _strip_image_blocks_from_engine_history(engine, *, reason: str = "unsupported") -> None:
    messages = _strip_image_blocks_from_messages(list(engine.messages), reason=reason)
    if hasattr(engine, "load_messages"):
        engine.load_messages(messages)
    else:
        engine.messages = messages


def _strip_image_blocks_from_messages(
    messages: list[ConversationMessage],
    *,
    reason: str = "unsupported",
) -> list[ConversationMessage]:
    # The resend/switch-model guidance is only appended to the most recent
    # image-bearing message; earlier stripped messages keep a compact marker so
    # a long history is not flooded with repeated instructions.
    last_image_index = max(
        (
            index
            for index, message in enumerate(messages)
            if any(isinstance(block, ImageBlock) for block in message.content)
        ),
        default=-1,
    )
    return [
        _strip_image_blocks_from_message(
            message,
            include_guidance=index == last_image_index,
            reason=reason,
        )
        for index, message in enumerate(messages)
    ]


def _strip_image_blocks_from_message(
    message: ConversationMessage,
    *,
    include_guidance: bool = True,
    reason: str = "unsupported",
) -> ConversationMessage:
    stripped = [block for block in message.content if isinstance(block, ImageBlock)]
    if not stripped:
        return message
    content = [block for block in message.content if not isinstance(block, ImageBlock)]
    has_text = any(isinstance(block, TextBlock) and block.text.strip() for block in content)
    note = _image_fallback_note(
        stripped,
        include_guidance=include_guidance,
        reason=reason,
    )
    # Provider clients join adjacent text blocks without a separator, so pad
    # the note when the message keeps its own text.
    content.append(TextBlock(text="\n\n" + note if has_text else note))
    return message.model_copy(update={"content": content})


def _image_fallback_note(
    stripped: list[ImageBlock],
    *,
    include_guidance: bool,
    reason: str,
) -> str:
    sources = ", ".join(
        block.source_path or f"<{block.media_type or 'image'}>" for block in stripped
    )
    invalid = reason == "invalid"
    note = _INVALID_IMAGE_FALLBACK_NOTE_PREFIX if invalid else _IMAGE_FALLBACK_NOTE_PREFIX
    note += f": {sources}." if sources else "."
    if include_guidance:
        note += _INVALID_IMAGE_FALLBACK_NOTE_GUIDANCE if invalid else _IMAGE_FALLBACK_NOTE_GUIDANCE
    return note + "]"


def _build_speaker_context(message: InboundMessage) -> str:
    """Return a lightweight speaker header for group-chat messages."""
    metadata = message.metadata or {}
    chat_type = str(metadata.get("chat_type") or "").strip().lower()
    sender_label = (
        str(metadata.get("sender_display_name") or "").strip()
        or str(metadata.get("sender_label") or "").strip()
        or str(message.sender_id).strip()
    )
    if chat_type != "group":
        return ""
    if not sender_label:
        sender_label = "unknown"
    return (
        "[Channel speaker]\n"
        f"This message was sent in a group chat by: {sender_label}\n"
        f"Sender id: {message.sender_id}"
    )


def _build_attachment_notes(media_paths: list[str]) -> str:
    """Build textual attachment notes for non-image context and persistence."""
    non_image_paths = [
        media_path for media_path in media_paths if not _is_image_attachment(media_path)
    ]
    if not non_image_paths:
        return ""
    lines = [
        "[Channel attachments]",
        "The following attachments were downloaded locally for this message.",
        "Inspect them by path if needed.",
    ]
    for media_path in non_image_paths:
        lines.append(f"- {_describe_media_path(media_path)}")
        summary = _summarize_attachment(media_path)
        if summary:
            for part in summary.splitlines():
                lines.append(f"  {part}")
    return "\n".join(lines).strip()


def _describe_media_path(media_path: str) -> str:
    """Return a short type + path description for an inbound attachment."""
    suffix = Path(media_path).suffix.lower()
    if _is_image_attachment(media_path):
        kind = "image"
    elif suffix in {".mp3", ".wav", ".m4a", ".opus", ".aac"}:
        kind = "audio"
    elif suffix in {".mp4", ".mov", ".avi", ".mkv", ".webm"}:
        kind = "video"
    else:
        kind = "file"
    filename = os.path.basename(media_path)
    return f"{kind}: {filename} (path: {media_path})"


def _is_image_attachment(media_path: str) -> bool:
    mime, _ = mimetypes.guess_type(media_path)
    return bool(mime and mime.startswith("image/"))


def _summarize_attachment(media_path: str) -> str:
    """Return a compact summary/header for a downloaded attachment."""
    path = Path(media_path)
    if not path.exists() or not path.is_file():
        return "summary: attachment is unavailable on disk"
    try:
        stat = path.stat()
    except OSError:
        return "summary: attachment metadata is unavailable"

    mime, _ = mimetypes.guess_type(str(path))
    summary_lines = [f"summary: size={stat.st_size} bytes mime={mime or 'unknown'}"]
    try:
        head = path.read_bytes()[:_TEXT_PREVIEW_BYTES]
    except OSError:
        return "\n".join(summary_lines)

    if _is_image_attachment(str(path)):
        return "\n".join(summary_lines)

    text_preview = _decode_text_preview(head)
    if text_preview is not None:
        summary_lines.append(f"text preview: {text_preview}")
        return "\n".join(summary_lines)

    head_hex = head[:_BINARY_HEAD_BYTES].hex(" ")
    if head_hex:
        summary_lines.append(f"binary header: {head_hex}")
    return "\n".join(summary_lines)


def _decode_text_preview(data: bytes) -> str | None:
    """Return a compact text preview when a file looks text-like."""
    if not data:
        return ""
    try:
        decoded = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(
        1 for char in decoded if char in string.printable or char.isprintable() or char in "\n\r\t"
    )
    if printable / max(len(decoded), 1) < 0.9:
        return None
    normalized = " ".join(decoded.split())
    if not normalized:
        return ""
    if len(normalized) > _TEXT_PREVIEW_CHARS:
        return normalized[: _TEXT_PREVIEW_CHARS - 3] + "..."
    return normalized


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _prefers_chinese_progress(content: str) -> bool:
    cjk_count = 0
    latin_count = 0
    for char in content:
        codepoint = ord(char)
        if (
            0x4E00 <= codepoint <= 0x9FFF
            or 0x3400 <= codepoint <= 0x4DBF
            or 0x20000 <= codepoint <= 0x2A6DF
            or 0x2A700 <= codepoint <= 0x2B73F
            or 0x2B740 <= codepoint <= 0x2B81F
            or 0x2B820 <= codepoint <= 0x2CEAF
            or 0xF900 <= codepoint <= 0xFAFF
        ):
            cjk_count += 1
        elif ("A" <= char <= "Z") or ("a" <= char <= "z"):
            latin_count += 1
    if cjk_count == 0:
        return False
    if latin_count == 0:
        return True
    return cjk_count >= latin_count
