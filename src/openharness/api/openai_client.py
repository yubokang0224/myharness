"""OpenAI-compatible API client for providers like Alibaba DashScope, GitHub Models, etc."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import httpx
from openai import AsyncOpenAI

from openharness.api.client import (
    ApiMessageCompleteEvent,
    ApiMessageRequest,
    ApiRetryEvent,
    ApiStreamEvent,
    ApiTextDeltaEvent,
)
from openharness.api.errors import (
    AuthenticationFailure,
    OpenHarnessApiError,
    RateLimitFailure,
    RequestFailure,
    describe_exception,
)
from openharness.api.usage import UsageSnapshot
from openharness.engine.messages import (
    ConversationMessage,
    ContentBlock,
    ImageBlock,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)

log = logging.getLogger(__name__)

MAX_RETRIES = 3
BASE_DELAY = 1.0
MAX_DELAY = 30.0
MIN_STREAM_READ_TIMEOUT_SECONDS = 180.0
_MAX_COMPLETION_TOKEN_MODEL_PREFIXES = ("gpt-5", "o1", "o3", "o4")


def _token_limit_param_for_model(model: str, max_tokens: int) -> dict[str, int]:
    """Return the correct token limit field for the target OpenAI model.

    GPT-5 and the current reasoning-model families reject ``max_tokens`` and
    require ``max_completion_tokens`` instead.
    """
    normalized = model.strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1]
    if normalized.startswith(_MAX_COMPLETION_TOKEN_MODEL_PREFIXES):
        return {"max_completion_tokens": max_tokens}
    return {"max_tokens": max_tokens}


def _convert_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Anthropic tool schemas to OpenAI function-calling format.

    Anthropic format:
        {"name": "...", "description": "...", "input_schema": {...}}
    OpenAI format:
        {"type": "function", "function": {"name": "...", "description": "...", "parameters": {...}}}
    """
    result = []
    for tool in tools:
        result.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {}),
                },
            }
        )
    return result


def _convert_messages_to_openai(
    messages: list[ConversationMessage],
    system_prompt: str | None,
) -> list[dict[str, Any]]:
    """Convert Anthropic-style messages to OpenAI chat format.

    Key differences:
    - Anthropic: system prompt is a separate parameter
    - OpenAI: system prompt is a message with role="system"
    - Anthropic: tool_use / tool_result are content blocks
    - OpenAI: tool_calls on assistant message, tool results are separate messages
    """
    openai_messages: list[dict[str, Any]] = []

    if system_prompt:
        openai_messages.append({"role": "system", "content": system_prompt})

    for msg in messages:
        if msg.role == "assistant":
            openai_msg = _convert_assistant_message(msg)
            openai_messages.append(openai_msg)
        elif msg.role == "user":
            # User messages may contain text or tool_result blocks
            tool_results = [b for b in msg.content if isinstance(b, ToolResultBlock)]
            user_blocks = [b for b in msg.content if isinstance(b, (TextBlock, ImageBlock))]

            if tool_results:
                # Each tool result becomes a separate message with role="tool"
                for tr in tool_results:
                    openai_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tr.tool_use_id,
                            "content": tr.content,
                        }
                    )
            if user_blocks:
                content = _convert_user_content_to_openai(user_blocks)
                if isinstance(content, str):
                    if content.strip():
                        openai_messages.append({"role": "user", "content": content})
                elif content:
                    openai_messages.append({"role": "user", "content": content})
            if not tool_results and not user_blocks:
                # Empty user message (shouldn't happen, but handle gracefully)
                openai_messages.append({"role": "user", "content": ""})

    return openai_messages


def _convert_user_content_to_openai(blocks: list[ContentBlock]) -> str | list[dict[str, Any]]:
    """Convert user text/image blocks into OpenAI chat content."""
    has_image = any(isinstance(block, ImageBlock) for block in blocks)
    if not has_image:
        return "".join(block.text for block in blocks if isinstance(block, TextBlock))

    content: list[dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, TextBlock) and block.text:
            content.append({"type": "text", "text": block.text})
        elif isinstance(block, ImageBlock):
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{block.media_type};base64,{block.data}",
                    },
                }
            )
    return content


def _convert_assistant_message(msg: ConversationMessage) -> dict[str, Any]:
    """Convert an assistant ConversationMessage to OpenAI format.

    Providers with thinking models (e.g. Kimi k2.5) require a
    ``reasoning_content`` field on every assistant message that contains
    tool calls.  We stash the raw reasoning text on ``msg._reasoning``
    during parsing and replay it here.
    """
    text_parts = [b.text for b in msg.content if isinstance(b, TextBlock)]
    tool_uses = [b for b in msg.content if isinstance(b, ToolUseBlock)]

    openai_msg: dict[str, Any] = {"role": "assistant"}

    content = "".join(text_parts)
    openai_msg["content"] = content if content else None

    # Replay reasoning_content for thinking models (stored by streaming parser)
    reasoning = getattr(msg, "_reasoning", None)
    if reasoning:
        openai_msg["reasoning_content"] = reasoning
    elif tool_uses:
        # Thinking models require this field even if empty
        openai_msg["reasoning_content"] = ""

    if tool_uses:
        openai_msg["tool_calls"] = [
            {
                "id": tu.id,
                "type": "function",
                "function": {
                    "name": tu.name,
                    "arguments": json.dumps(tu.input),
                },
            }
            for tu in tool_uses
        ]

    return openai_msg


def _sanitized_request_payload(params: dict[str, Any]) -> dict[str, Any]:
    """Copy request params for diagnostics, dropping image payloads and tool schemas."""

    def _clean_message(msg: Any) -> Any:
        if not isinstance(msg, dict):
            return msg
        cleaned = dict(msg)
        content = cleaned.get("content")
        if isinstance(content, list):
            blocks = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "image_url":
                    url = str((block.get("image_url") or {}).get("url") or "")
                    blocks.append(
                        {"type": "image_url", "image_url": {"url": f"<{len(url)} chars omitted>"}}
                    )
                else:
                    blocks.append(block)
            cleaned["content"] = blocks
        return cleaned

    payload = {key: value for key, value in params.items() if key not in {"messages", "tools"}}
    payload["tool_names"] = [
        tool.get("function", {}).get("name", "")
        for tool in params.get("tools") or []
        if isinstance(tool, dict)
    ]
    payload["messages"] = [_clean_message(msg) for msg in params.get("messages") or []]
    return payload


def _parse_assistant_response(response: Any) -> ConversationMessage:
    """Parse an OpenAI ChatCompletion response into a ConversationMessage."""
    choice = response.choices[0]
    message = choice.message
    content: list[ContentBlock] = []

    if message.content:
        content.append(TextBlock(text=message.content))

    if message.tool_calls:
        for tc in message.tool_calls:
            try:
                args = json.loads(tc.function.arguments)
            except (json.JSONDecodeError, TypeError):
                args = {}
            content.append(
                ToolUseBlock(
                    id=tc.id,
                    name=tc.function.name,
                    input=args,
                )
            )

    return ConversationMessage(role="assistant", content=content)


def _normalize_openai_base_url(base_url: str | None) -> str | None:
    """Normalize custom OpenAI-compatible base URLs without dropping API path segments."""
    if not base_url:
        return None
    trimmed = base_url.strip()
    if not trimmed:
        return None
    parts = urlsplit(trimmed)
    if not parts.scheme or not parts.netloc:
        return trimmed.rstrip("/")
    path = parts.path.rstrip("/")
    if not path:
        path = "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _streaming_timeout(timeout: float) -> httpx.Timeout:
    """Keep connect/write bounds while allowing long streamed generations."""
    value = float(timeout)
    return httpx.Timeout(value, read=max(value, MIN_STREAM_READ_TIMEOUT_SECONDS))


class OpenAICompatibleClient:
    """Client for OpenAI-compatible APIs (DashScope, GitHub Models, etc.).

    Implements the same SupportsStreamingMessages protocol as AnthropicApiClient
    so it can be used as a drop-in replacement in the agent loop.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        timeout: float | None = None,
        reasoning_mode: str = "auto",
        reasoning_effort: str | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {"api_key": api_key}
        normalized_base_url = _normalize_openai_base_url(base_url)
        if normalized_base_url:
            kwargs["base_url"] = normalized_base_url
        if timeout is not None:
            kwargs["timeout"] = _streaming_timeout(timeout)
        self._base_url = normalized_base_url or ""
        self._client = AsyncOpenAI(**kwargs)
        self._reasoning_mode = reasoning_mode
        self._reasoning_effort = reasoning_effort

    def _omit_stream_options_with_tools(self, model: str) -> bool:
        """Moonshot/Kimi rejects tool-call follow-ups when stream_options triggers
        thinking mode (empty reasoning_content error); everyone else needs
        stream_options for usage reporting."""
        haystack = f"{self._base_url} {model}".lower()
        return "moonshot" in haystack or "kimi" in haystack

    async def stream_message(self, request: ApiMessageRequest) -> AsyncIterator[ApiStreamEvent]:
        """Yield text deltas and the final message, matching the Anthropic client interface."""
        last_error: Exception | None = None

        for attempt in range(MAX_RETRIES + 1):
            try:
                async for event in self._stream_once(request):
                    yield event
                return
            except OpenHarnessApiError:
                raise
            except Exception as exc:
                last_error = exc
                error_message = describe_exception(exc)
                if attempt >= MAX_RETRIES or not self._is_retryable(exc):
                    raise self._translate_error(exc) from exc

                delay = min(BASE_DELAY * (2**attempt), MAX_DELAY)
                log.warning(
                    "OpenAI API request failed (attempt %d/%d), retrying in %.1fs: %s",
                    attempt + 1,
                    MAX_RETRIES + 1,
                    delay,
                    error_message,
                )
                yield ApiRetryEvent(
                    message=error_message,
                    attempt=attempt + 1,
                    max_attempts=MAX_RETRIES + 1,
                    delay_seconds=delay,
                )
                await asyncio.sleep(delay)

        if last_error is not None:
            raise self._translate_error(last_error) from last_error

    async def _stream_once(self, request: ApiMessageRequest) -> AsyncIterator[ApiStreamEvent]:
        """Single attempt: stream an OpenAI chat completion."""
        openai_messages = _convert_messages_to_openai(request.messages, request.system_prompt)
        openai_tools = _convert_tools_to_openai(request.tools) if request.tools else None

        params: dict[str, Any] = {
            "model": request.model,
            "messages": openai_messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        params.update(_token_limit_param_for_model(request.model, request.max_tokens))
        extra = {}
        if self._reasoning_mode != "auto":
            if "qwen" in request.model.lower():
                enable_thinking = self._reasoning_mode == "enabled"
                if "dashscope" in self._base_url.lower():
                    # 阿里云百炼：顶层 enable_thinking
                    extra["enable_thinking"] = enable_thinking
                else:
                    # vLLM / SGLang 等自部署服务：通过对话模板参数控制思考
                    extra["chat_template_kwargs"] = {"enable_thinking": enable_thinking}
            elif "glm" in request.model.lower():
                mode = (
                    "enabled"
                    if request.model.lower().startswith("glm-5.3")
                    else self._reasoning_mode
                )
                extra["thinking"] = {"type": mode}
        if self._reasoning_effort:
            if "glm" in request.model.lower() or "qwen" in request.model.lower():
                extra["reasoning_effort"] = self._reasoning_effort
            else:
                params["reasoning_effort"] = self._reasoning_effort
        if extra:
            params["extra_body"] = extra
        if openai_tools:
            params["tools"] = openai_tools
            if self._omit_stream_options_with_tools(request.model):
                params.pop("stream_options", None)

        # Collect full response while streaming text deltas
        collected_content = ""
        collected_reasoning = ""
        collected_tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage_data: dict[str, int] = {}
        # Buffer to strip inline <think>…</think> blocks across streaming chunks.
        _think_buf = ""
        no_think_requested = (
            re.search(
                r"(^|\n)\s*/no_think(?:\s|$)",
                (request.system_prompt or "")
                + "\n"
                + "\n".join(message.text for message in request.messages),
                flags=re.IGNORECASE,
            )
            is not None
        )
        chunk_count = 0
        choice_chunk_count = 0
        content_delta_chunks = 0
        visible_delta_chunks = 0
        reasoning_delta_chunks = 0
        tool_delta_chunks = 0
        delta_field_counts: dict[str, int] = {}

        stream = await self._client.chat.completions.create(**params)
        async for chunk in stream:
            chunk_count += 1
            if not chunk.choices:
                # Usage-only chunk (some providers send this at the end)
                if chunk.usage:
                    usage_data = {
                        "input_tokens": chunk.usage.prompt_tokens or 0,
                        "output_tokens": chunk.usage.completion_tokens or 0,
                    }
                continue

            choice_chunk_count += 1
            delta = chunk.choices[0].delta
            chunk_finish = chunk.choices[0].finish_reason
            if hasattr(delta, "model_dump"):
                for field_name in delta.model_dump(exclude_none=True):
                    delta_field_counts[field_name] = delta_field_counts.get(field_name, 0) + 1

            if chunk_finish:
                finish_reason = chunk_finish

            # Accumulate reasoning from thinking models (not shown to user).
            # vLLM's reasoning parser emits `reasoning` while other providers
            # use `reasoning_content` — accept both.
            reasoning_piece = (
                getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None) or ""
            )
            if reasoning_piece:
                reasoning_delta_chunks += 1
                collected_reasoning += reasoning_piece

            # Stream text content to user, stripping inline <think> blocks
            if delta.content:
                content_delta_chunks += 1
                _think_buf += delta.content
                visible, _think_buf = _strip_think_blocks(_think_buf)
                if visible:
                    visible_delta_chunks += 1
                    collected_content += visible
                    yield ApiTextDeltaEvent(text=visible)

            # Accumulate tool calls
            if delta.tool_calls:
                tool_delta_chunks += 1
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in collected_tool_calls:
                        collected_tool_calls[idx] = {
                            "id": tc_delta.id or "",
                            "name": "",
                            "arguments": "",
                        }
                    entry = collected_tool_calls[idx]
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            entry["name"] = tc_delta.function.name
                        if tc_delta.function.arguments:
                            entry["arguments"] += tc_delta.function.arguments

            # Usage in chunk (if provider sends it)
            if chunk.usage:
                usage_data = {
                    "input_tokens": chunk.usage.prompt_tokens or 0,
                    "output_tokens": chunk.usage.completion_tokens or 0,
                }

        # Build the final ConversationMessage
        content: list[ContentBlock] = []
        if collected_content:
            content.append(TextBlock(text=collected_content))

        for _idx in sorted(collected_tool_calls.keys()):
            tc = collected_tool_calls[_idx]
            # Skip phantom/empty tool calls that some providers send
            if not tc["name"]:
                continue
            try:
                args = json.loads(tc["arguments"])
            except (json.JSONDecodeError, TypeError):
                args = {}
            content.append(
                ToolUseBlock(
                    id=tc["id"],
                    name=tc["name"],
                    input=args,
                )
            )

        final_message = ConversationMessage(role="assistant", content=content)

        # Stash reasoning for thinking models so _convert_assistant_message
        # can replay it when the message is sent back to the API
        if collected_reasoning:
            final_message._reasoning = collected_reasoning  # type: ignore[attr-defined]

        if final_message.is_effectively_empty():
            named_tool_call_count = sum(1 for tc in collected_tool_calls.values() if tc.get("name"))
            log.warning(
                "OpenAI-compatible provider returned empty visible assistant message: %s",
                json.dumps(
                    {
                        "model": request.model,
                        "finish_reason": finish_reason,
                        "input_tokens": usage_data.get("input_tokens", 0),
                        "output_tokens": usage_data.get("output_tokens", 0),
                        "chunk_count": chunk_count,
                        "choice_chunk_count": choice_chunk_count,
                        "content_delta_chunks": content_delta_chunks,
                        "visible_delta_chunks": visible_delta_chunks,
                        "reasoning_delta_chunks": reasoning_delta_chunks,
                        "tool_delta_chunks": tool_delta_chunks,
                        "delta_field_counts": delta_field_counts,
                        "reasoning_chars": len(collected_reasoning),
                        "hidden_think_leftover_chars": len(_think_buf),
                        "collected_content_chars": len(collected_content),
                        "tool_call_count": named_tool_call_count,
                        "message_count": len(request.messages),
                        "max_tokens": request.max_tokens,
                        "has_tools": bool(request.tools),
                        "no_think_requested": no_think_requested,
                        "qwen_thinking_disabled": False,
                        "stream_options_requested": "stream_options" in params,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
            log.warning(
                "empty assistant response request payload: %s",
                json.dumps(_sanitized_request_payload(params), ensure_ascii=False)[:80000],
            )

        yield ApiMessageCompleteEvent(
            message=final_message,
            usage=UsageSnapshot(
                input_tokens=usage_data.get("input_tokens", 0),
                output_tokens=usage_data.get("output_tokens", 0),
            ),
            stop_reason=finish_reason,
        )

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status and status in {429, 500, 502, 503}:
            return True
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            return True
        return False

    @staticmethod
    def _translate_error(exc: Exception) -> OpenHarnessApiError:
        status = getattr(exc, "status_code", None)
        msg = describe_exception(exc)
        if status == 401 or status == 403:
            return AuthenticationFailure(msg)
        if status == 429:
            return RateLimitFailure(msg)
        return RequestFailure(msg)


# Matches complete <think>…</think> blocks (DOTALL so newlines are included).
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
_THINK_OPEN_TAG = "<think>"


def _strip_think_blocks(buf: str) -> tuple[str, str]:
    """Strip complete ``<think>…</think>`` blocks and return ``(visible_text, leftover)``.

    Complete pairs are removed via regex.  An unclosed ``<think>`` is held in
    *leftover* so it can be re-evaluated once the closing tag arrives in the
    next streaming chunk.
    """
    # Remove fully-closed blocks.
    cleaned = _THINK_RE.sub("", buf)

    # Hold back any unclosed <think> for the next chunk.
    open_idx = cleaned.find(_THINK_OPEN_TAG)
    if open_idx != -1:
        return cleaned[:open_idx], cleaned[open_idx:]

    # Streaming providers may split the opening tag itself across chunk
    # boundaries (e.g. ``"<thi"`` then ``"nk>..."``). Hold back the longest
    # suffix that could still become ``<think>`` on the next chunk.
    max_prefix = min(len(cleaned), len(_THINK_OPEN_TAG) - 1)
    for prefix_len in range(max_prefix, 0, -1):
        if _THINK_OPEN_TAG.startswith(cleaned[-prefix_len:]):
            return cleaned[:-prefix_len], cleaned[-prefix_len:]

    return cleaned, ""
