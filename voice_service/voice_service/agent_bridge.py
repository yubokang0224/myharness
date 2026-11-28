"""把 OpenHarness 智能体网关包装成 Pipecat 的“大模型”节点。

设计要点：
- 不在语音服务里重写智能体：每一轮直接调用网关现有的
  POST /sessions/{id}/messages（SSE），工具、技能、权限、会话持久化全部复用。
- 打断：Pipecat 检测到用户插话时会取消本节点正在处理的任务，
  这里捕获取消并调用网关的 /messages/abort?run_id=...。
- 拟人化：工具开始执行时插入一句口头播报（“我查一下知识库”），填补等待。
- 字幕：把用户识别文本、助手文本、工具状态通过 WebSocket 消息推给前端。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any

import httpx
from loguru import logger

from pipecat.frames.frames import (
    Frame,
    InputTransportMessageFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputTransportMessageUrgentFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import LLMService

from voice_service.emotion import DEFAULT_EMOTION, EmotionTagParser, EmotionUpdateFrame

# 工具名 → 多句自然口语过渡语池（随机抽取，避免每轮机械重复同一句话）
_TOOL_NARRATIONS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (
        ("kb_search", "kb_", "knowledge"),
        ("嗯，我查一下知识库。", "稍等啊，我翻一下资料。", "行，我帮你查查知识库。"),
    ),
    (
        ("production_issue",),
        ("我看一下现场问题记录。", "稍等，我翻一下现场记录。"),
    ),
    (
        ("board_memo",),
        ("我看一下白板纪要。", "稍等，我查查白板记录。"),
    ),
    (
        ("internal_api", "mes", "hsjm"),
        ("稍等啊，我查一下系统数据。", "嗯，我连系统看一下。"),
    ),
    (
        ("web_search", "web_fetch", "search"),
        ("我帮你搜一下。", "稍等，我上网看一眼。"),
    ),
    (
        ("skill",),
        ("嗯，我马上帮你查。", "好嘞，我来处理一下。", "行，稍等我两秒。"),
    ),
    (
        ("ask_agent", "agent"),
        ("我问一下相关专家。", "稍等，我叫专业搭档一起看下。"),
    ),
]
_DEFAULT_NARRATIONS = ("嗯，我处理一下。", "好嘞，稍等我两秒。", "行，我马上看看。")
_STILL_WORKING_NARRATIONS = ("还在查，再等我一下哈。", "快好了，稍等两秒。")
_SENTENCE_END = set("。！？!?；;\n")
# 第一次工具调用立即播报；之后若迟迟没有正文，超过该秒数再补一句安抚语，每轮最多两句
_STILL_WORKING_SECS = 12.0


def _narration_for(tool_name: str) -> str:
    lowered = tool_name.lower()
    for keys, candidates in _TOOL_NARRATIONS:
        if any(k in lowered for k in keys):
            return random.choice(candidates)
    return random.choice(_DEFAULT_NARRATIONS)


def _last_user_text(frame: LLMContextFrame) -> str:
    """从 Pipecat 上下文中取出最近一条用户消息的文本。"""
    for message in reversed(frame.context.get_messages()):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [p.get("text", "") for p in content if isinstance(p, dict)]
            return "".join(parts).strip()
    return ""


class OpenHarnessAgentService(LLMService):
    """通过网关 SSE 接口驱动 OpenHarness 智能体的一轮对话。"""

    def __init__(
        self,
        *,
        gateway_base_url: str,
        token: str,
        session_id: str,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._base = gateway_base_url.rstrip("/")
        self._session_id = session_id
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0))
        self._active_run_id: str | None = None
        # 上一轮被打断时的用户原话，下一轮一并带上，避免智能体丢失上下文
        self._interrupted_user_text: list[str] = []
        # 上一轮回答到一半被打断时的（问题，已回答开头）
        self._interrupted_exchange: tuple[str, str] | None = None
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    # 帧处理
    # ------------------------------------------------------------------
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, LLMContextFrame):
            user_text = _last_user_text(frame)
            if user_text:
                await self._run_turn(user_text)
        elif isinstance(frame, InputTransportMessageFrame):
            await self._handle_client_message(frame.message)
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)

    async def _send_ui(self, payload: dict[str, Any]) -> None:
        """推送一条前端字幕/状态消息（紧急帧，不受音频排队影响）。"""
        await self.push_frame(OutputTransportMessageUrgentFrame(message=payload))

    async def _handle_client_message(self, message: Any) -> None:
        """处理前端发来的控制消息，目前支持权限确认。"""
        if not isinstance(message, dict) or message.get("type") != "approve":
            return
        body = {
            "request_id": str(message.get("request_id", "")),
            "approved": bool(message.get("approved")),
            "scope": "once",
        }
        try:
            resp = await self._client.post(
                f"{self._base}/sessions/{self._session_id}/messages/approve",
                json=body,
                headers=self._headers,
            )
            logger.info(f"权限确认已提交：{body}，状态码 {resp.status_code}")
        except Exception:  # noqa: BLE001
            logger.exception("提交权限确认失败")

    # ------------------------------------------------------------------
    # 一轮对话
    # ------------------------------------------------------------------
    async def _run_turn(self, user_text: str) -> None:
        run_id = uuid.uuid4().hex
        self._active_run_id = run_id
        content = user_text
        notes: list[str] = []
        if self._interrupted_user_text:
            earlier = "”“".join(self._interrupted_user_text)
            notes.append(f"我前面还说了“{earlier}”，说到一半被打断了，请合起来理解")
            self._interrupted_user_text = []
        if self._interrupted_exchange:
            # 网关不会保存被打断的那一轮，这里把上一问和已回答的开头带上，保证追问能接得上
            prev_q, prev_a = self._interrupted_exchange
            notes.append(f"我上一个问题是“{prev_q}”，你回答到“{prev_a}……”时被我打断了")
            self._interrupted_exchange = None
        if notes:
            content = "（上下文：" + "；".join(notes) + "）\n" + user_text

        await self._send_ui({"type": "user_text", "text": user_text})
        await self.push_frame(LLMFullResponseStartFrame())
        await self.start_processing_metrics()
        await self.start_ttfb_metrics()

        last_narration = 0.0
        narration_count = 0
        last_char = "。"
        spoke_anything = False
        reply_so_far = ""
        completed = False
        emotion_parser = EmotionTagParser()
        current_emotion = DEFAULT_EMOTION

        async def _set_emotion(emotion: str) -> None:
            nonlocal current_emotion
            if emotion != current_emotion:
                current_emotion = emotion
                await self.push_frame(EmotionUpdateFrame(emotion=emotion))
                await self._send_ui({"type": "emotion", "emotion": emotion})

        # 每轮开始先复位为日常情绪，避免上一轮情绪串味
        await self.push_frame(EmotionUpdateFrame(emotion=DEFAULT_EMOTION))
        try:
            async with self._client.stream(
                "POST",
                f"{self._base}/sessions/{self._session_id}/messages",
                json={"content": content, "run_id": run_id, "voice_mode": True},
                headers=self._headers,
            ) as resp:
                if resp.status_code != 200:
                    detail = (await resp.aread()).decode("utf-8", "ignore")[:200]
                    logger.error(f"网关返回 {resp.status_code}：{detail}")
                    await _set_emotion("抱歉")
                    if resp.status_code in (401, 403):
                        spoken = "登录已失效，请重新登录后再试。"
                        ui_message = "登录令牌无效或已过期（网关返回 401/403），请在页面上重新登录"
                    else:
                        spoken = "哎呀，智能体服务暂时连不上，稍后再试一下吧。"
                        ui_message = f"网关 {resp.status_code}：{detail}"
                    await self.push_frame(LLMTextFrame(spoken))
                    await self._send_ui({"type": "error", "message": ui_message})
                    completed = True
                    return

                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    kind = event.get("event")

                    if kind == "text_delta":
                        raw_text = event.get("text") or ""
                        if raw_text:
                            detected_emotion, clean_text = emotion_parser.feed(raw_text)
                            if detected_emotion:
                                await _set_emotion(detected_emotion)
                            if clean_text:
                                await self.stop_ttfb_metrics()
                                spoke_anything = True
                                reply_so_far += clean_text
                                last_char = clean_text.rstrip()[-1:] or last_char
                                await self.push_frame(LLMTextFrame(clean_text))
                                await self._send_ui({"type": "assistant_delta", "text": clean_text})
                    elif kind == "tool_call":
                        tool_name = str(event.get("tool_name") or "")
                        await self._send_ui({"type": "tool", "phase": "start", "tool_name": tool_name})
                        now = time.monotonic()
                        narration = None
                        if narration_count == 0:
                            narration = _narration_for(tool_name)
                        elif narration_count == 1 and not spoke_anything and now - last_narration >= _STILL_WORKING_SECS:
                            narration = random.choice(_STILL_WORKING_NARRATIONS)
                        if narration:
                            narration_count += 1
                            last_narration = now
                            await self.stop_ttfb_metrics()
                            await _set_emotion(DEFAULT_EMOTION)
                            # 用 TTSSpeakFrame 立即播报，不等断句器的后续文本，也不写入上下文
                            await self.push_frame(
                                TTSSpeakFrame(narration, append_to_context=False)
                            )
                            last_char = "。"
                    elif kind == "tool_result":
                        await self._send_ui(
                            {
                                "type": "tool",
                                "phase": "end",
                                "tool_name": event.get("tool_name"),
                                "is_error": bool(event.get("is_error")),
                            }
                        )
                    elif kind == "permission_request":
                        await self._send_ui(
                            {
                                "type": "permission_request",
                                "request_id": event.get("request_id"),
                                "tool_name": event.get("tool_name"),
                                "reason": event.get("reason"),
                            }
                        )
                        await _set_emotion("认真")
                        await self.push_frame(
                            TTSSpeakFrame("这一步需要你点一下确认，你看下屏幕。", append_to_context=False)
                        )
                        last_char = "。"
                    elif kind == "status":
                        await self._send_ui({"type": "status", "message": event.get("message")})
                    elif kind == "error":
                        message = str(event.get("message") or "")
                        await self._send_ui({"type": "error", "message": message})
                        if message != "Generation aborted" and not spoke_anything:
                            await _set_emotion("抱歉")
                            await self.push_frame(LLMTextFrame("哎呀，刚刚处理时出了点小状况，你再试一次吧。"))
                    elif kind == "done":
                        # 注意：网关每完成一次模型调用（包括决定调用工具的中间步骤）都会发 done，
                        # 并不代表整轮结束；整轮结束以 SSE 流关闭为准，这里继续读取。
                        continue

                # 流关闭前把解析器里可能残留的短缓冲全部吐出
                _, tail_text = emotion_parser.flush()
                if tail_text:
                    await self.stop_ttfb_metrics()
                    spoke_anything = True
                    reply_so_far += tail_text
                    await self.push_frame(LLMTextFrame(tail_text))
                    await self._send_ui({"type": "assistant_delta", "text": tail_text})
                completed = True
        except asyncio.CancelledError:
            # 用户插话：通知网关终止本轮，并记住被打断的原话
            logger.info(f"本轮被用户打断，run_id={run_id}")
            if not spoke_anything:
                # 最多保留最近 3 段，避免越积越长
                self._interrupted_user_text = (self._interrupted_user_text + [user_text])[-3:]
            else:
                self._interrupted_exchange = (user_text, reply_so_far.strip()[:80])
            self._spawn(self._abort(run_id))
            await self._send_ui({"type": "interrupted"})
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("调用智能体网关失败")
            await self._send_ui({"type": "error", "message": str(exc)})
            await self.push_frame(LLMTextFrame("抱歉，连接智能体失败了。"))
            completed = True
        finally:
            await self.stop_processing_metrics()
            if self._active_run_id == run_id:
                self._active_run_id = None
            if completed:
                await self.push_frame(LLMFullResponseEndFrame())
                await self._send_ui({"type": "assistant_done"})

    # ------------------------------------------------------------------
    # 中断与清理
    # ------------------------------------------------------------------
    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _abort(self, run_id: str) -> None:
        try:
            await self._client.post(
                f"{self._base}/sessions/{self._session_id}/messages/abort",
                params={"run_id": run_id},
                headers=self._headers,
            )
        except Exception:  # noqa: BLE001
            logger.exception("调用网关中断接口失败")

    async def cleanup(self):
        await super().cleanup()
        if self._active_run_id:
            await self._abort(self._active_run_id)
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
        await self._client.aclose()
