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
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputTransportMessageUrgentFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import LLMService

from voice_service.chart_parser import VoiceChartStreamSplitter
from voice_service.emotion import DEFAULT_EMOTION, EmotionTagParser, EmotionUpdateFrame
from voice_service.hud_observer import (
    ClientApproveFrame,
    ManualInterruptSystemFrame,
    SetLanguageSystemFrame,
    TurnLanguageFrame,
)
from voice_service.i18n_voice import (
    VOICE_LANG_LABELS,
    detect_spoken_lang_switch,
    get_error_speech,
    get_permission_prompt_speech,
    get_still_working_narration,
    get_tool_narration,
    normalize_voice_lang,
    resolve_turn_lang,
)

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
        ("employee_contact", "employee_notify"),
        ("嗯，我查一下通讯录。", "好嘞，我来处理一下消息通知。"),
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


# 工具名 → (战术模块分类标识, 全息界面中文模块名称)
_TOOL_CATEGORIES: list[tuple[tuple[str, ...], str, str]] = [
    (("kb_search", "kb_", "knowledge"), "kb", "企业知识库检索"),
    (("production_issue",), "issue", "生产现场异常库"),
    (("board_memo",), "memo", "晨会白板纪要"),
    (("employee_contact", "employee_notify"), "notify", "员工消息通知"),
    (("internal_api", "mes", "hsjm"), "mes", "制造执行系统接口"),
    (("weather",), "env", "气象环境遥测"),
    (("web_search", "web_fetch", "search"), "web", "广域情报检索"),
    (("ask_agent", "agent", "swarm", "expert"), "expert", "多专家协同会诊"),
    (("bash", "shell", "command"), "exec", "终端指令执行器"),
    (("skill",), "skill", "专项业务技能"),
]


# 制造执行系统 /mes-api/<Controller>/... 路由 → (业务子脑分类键, 中文业务模块标题)
_MES_ROUTE_MODULES: list[tuple[tuple[str, ...], str, str]] = [
    (
        (
            "projectinfo",
            "projectplan",
            "projecttask",
            "projectcycle",
            "projectcompletion",
            "projectlinebody",
            "projectcost",
            "projectmaterial",
            "projectprocurement",
            "taskmileage",
            "taskdetails",
            "taskstate",
            "destuffingissue",
            "productionissue",
        ),
        "project",
        "项目管理与看板模块",
    ),
    (
        (
            "standardmaterial",
            "materialcategory",
            "minpurchaseqty",
            "kingdeeunit",
            "requirementsplanning",
            "requestsource",
            "materialhistoricalprice",
            "materialcostreduction",
            "materialprice",
            "podetail",
            "api/po",
            "purchasereceipt",
            "receiptdetail",
            "procurementrequest",
            "assistrequest",
            "machiningrequest",
            "urgencybill",
            "closingrecord",
            "refunding",
            "arrivalrate",
            "planarrivalrate",
            "invoice",
        ),
        "supply",
        "物料采购与发票模块",
    ),
    (
        (
            "aiphotofeedback",
            "aiphoto",
            "wm_materialrequisition",
            "inventorybalance",
            "materialinventory",
            "distributerecord",
            "warehousing",
            "stockinlog",
            "groundlog",
            "/detail/",
            "destuffing",
            "allocationrecord",
            "alteration",
            "designchangerate",
            "numberofaudits",
            "bomdistribute",
        ),
        "warehouse",
        "仓储出入库与反馈模块",
    ),
    (
        (
            "workorder",
            "orderhandler",
            "demand",
            "process",
            "drawpaper",
            "program",
            "fabricationtype",
            "materialtype",
            "screwtorque",
            "timingchart",
            "qualityinspection",
            "qualitypending",
            "materialcheck",
            "qualifiedtask",
            "taskinspect",
        ),
        "mfg",
        "制造工单与质检模块",
    ),
    (
        (
            "empattendance",
            "attendance",
            "empleave",
            "afterovertime",
            "employeeschedule",
            "invalidworking",
            "outsourced",
            "projectmanpower",
            "scenemanpower",
            "personnel",
            "projectcapacity",
            "capacityreport",
            "taskreport",
            "reportingstatistics",
            "monthlyunreported",
            "workflow",
            "workformtask",
            "defaultapprover",
            "businesstype",
            "/ou/",
            "employee",
            "position",
            "workshop",
            "datadictionary",
            "holiday",
            "notice",
            "dailyinspection",
        ),
        "hr",
        "人力考勤与审批模块",
    ),
]


def _classify_tool(tool_name: str, tool_input: Any = None) -> tuple[str, str]:
    """根据工具名称及请求路径提取战术分类与纯中文业务模块标题。"""
    lowered = tool_name.lower()
    if isinstance(tool_input, dict) and any(k in lowered for k in ("internal_api", "mes", "hsjm")):
        raw_url = str(tool_input.get("url") or tool_input.get("path") or "").lower()
        if "/boardmemo" in raw_url:
            return "memo", "晨会白板纪要"
        if "/productionissue" in raw_url:
            return "issue", "生产现场异常库"
        if "/kb/" in raw_url:
            return "kb", "企业知识库检索"
        for route_keys, mod_cat, mod_label in _MES_ROUTE_MODULES:
            if any(rk in raw_url for rk in route_keys):
                return mod_cat, mod_label
    for keys, category, label in _TOOL_CATEGORIES:
        if any(k in lowered for k in keys):
            return category, label
    return "core", f"智能子模块 · {tool_name or '通用'}"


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
        agent_name: str = "小明",
        language: str = "zh",
        llm_context: Any = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._base = gateway_base_url.rstrip("/")
        self._session_id = session_id
        self._agent_name = (agent_name or "小明").strip() or "小明"
        self._llm_context = llm_context
        self._language = normalize_voice_lang(language)
        self.last_asr_lang: str = ""
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0))
        self._active_run_id: str | None = None
        self._pending_permission_id: str | None = None
        self._turn_task: asyncio.Task | None = None
        # 上一轮被打断时的用户原话，下一轮一并带上，避免智能体丢失上下文
        self._interrupted_user_text: list[str] = []
        # 上一轮回答到一半被打断时的（问题，已回答开头）
        self._interrupted_exchange: tuple[str, str] | None = None
        self._background: set[asyncio.Task] = set()

    @property
    def pending_permission_id(self) -> str | None:
        """当前挂起等待人工授权的请求编号；为空表示无待确认项。"""
        return self._pending_permission_id

    async def _cancel_active_turn(self) -> None:
        """立即取消当前正在运行的网关对话协程，避免阻塞后续帧处理。"""
        task = self._turn_task
        self._turn_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _launch_turn(self, user_text: str) -> None:
        """以非阻塞后台任务启动新一轮对话，确保审批帧、打断帧与后续提问随时可响应。"""
        prev = self._turn_task
        if prev is not None and not prev.done():
            prev.cancel()
        task = asyncio.get_running_loop().create_task(self._run_turn(user_text))
        self._turn_task = task

        def _on_done(done_task: asyncio.Task) -> None:
            if self._turn_task is done_task:
                self._turn_task = None
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc:
                    logger.error(f"对话轮次任务异常退出：{exc}")

        task.add_done_callback(_on_done)

    async def _start_interruption(self):
        """等待安全指令口头确认期间，屏蔽人声开口对当前智能体生成流的中断误杀。"""
        if self._pending_permission_id:
            logger.debug(
                f"正等待安全授权 ({self._pending_permission_id})，保留网关流不中断以接收口头确认"
            )
            return
        await self._cancel_active_turn()
        await super()._start_interruption()

    # ------------------------------------------------------------------
    # 帧处理
    # ------------------------------------------------------------------
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, ClientApproveFrame):
            await self.resolve_pending_permission(
                approved=frame.approved,
                request_id=frame.request_id,
                source="button",
            )
            return
        if isinstance(frame, ManualInterruptSystemFrame):
            self._pending_permission_id = None
            if self._active_run_id:
                self._spawn(self._abort(self._active_run_id))
            await self._cancel_active_turn()
            await super()._start_interruption()
            await self.push_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
            return
        if isinstance(frame, SetLanguageSystemFrame):
            self._language = normalize_voice_lang(frame.language)
            await self._send_ui(
                {
                    "type": "language_changed",
                    "language": self._language,
                    "label": VOICE_LANG_LABELS.get(self._language, self._language),
                }
            )
            await self.push_frame(frame, direction)
            return

        await super().process_frame(frame, direction)

        if isinstance(frame, LLMContextFrame):
            user_text = _last_user_text(frame)
            if user_text:
                self._launch_turn(user_text)
        elif isinstance(frame, InputTransportMessageFrame):
            await self._handle_client_message(frame.message)
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)

    async def _send_ui(self, payload: dict[str, Any]) -> None:
        """推送一条前端字幕/状态消息（紧急帧，不受音频排队影响）。"""
        await self.push_frame(OutputTransportMessageUrgentFrame(message=payload))

    async def resolve_pending_permission(
        self,
        *,
        approved: bool,
        request_id: str = "",
        source: str = "button",
        spoken_text: str = "",
    ) -> None:
        """向网关立即提交安全授权决定，并同步通知前端关闭确认舱。"""
        req_id = request_id or self._pending_permission_id or ""
        if not req_id:
            return
        if self._pending_permission_id == req_id:
            self._pending_permission_id = None
        body = {
            "request_id": req_id,
            "approved": bool(approved),
            "scope": "once",
        }
        try:
            resp = await self._client.post(
                f"{self._base}/sessions/{self._session_id}/messages/approve",
                json=body,
                headers=self._headers,
            )
            logger.info(f"权限确认已穿透提交（来源={source}）：{body}，状态码 {resp.status_code}")
        except Exception:  # noqa: BLE001
            logger.exception("提交权限确认失败")

        await self._send_ui(
            {
                "type": "permission_resolved",
                "request_id": req_id,
                "approved": bool(approved),
                "source": source,
                "spoken": spoken_text,
            }
        )

    async def cancel_pending_permission_turn(self) -> None:
        """用户在等待确认时直接换了新问题：自动拒绝旧请求并终止旧轮次，为新问题让路。"""
        req_id = self._pending_permission_id
        self._pending_permission_id = None
        if req_id:
            await self.resolve_pending_permission(approved=False, request_id=req_id, source="superseded")
        if self._active_run_id:
            await self._abort(self._active_run_id)
        await self._cancel_active_turn()
        await super()._start_interruption()

    async def _handle_client_message(self, message: Any) -> None:
        """处理前端发来的控制消息：支持键盘文本混合输入与兼容兜底审批。"""
        if not isinstance(message, dict):
            return
        msg_type = message.get("type")
        if msg_type == "text_input":
            text = str(message.get("text") or "").strip()
            if text:
                if self._pending_permission_id or self._turn_task is not None:
                    await self.cancel_pending_permission_turn()
                self._launch_turn(text)
            return
        if msg_type == "approve":
            await self.resolve_pending_permission(
                approved=bool(message.get("approved")),
                request_id=str(message.get("request_id") or ""),
                source="button",
            )
            return
        if msg_type == "reset_session":
            await self.cancel_pending_permission_turn()
            self._interrupted_user_text.clear()
            self._interrupted_exchange = None
            if self._llm_context is not None and hasattr(self._llm_context, "set_messages"):
                self._llm_context.set_messages([])
            body: dict[str, Any] = {
                "title": "语音对话",
                "persist_mode": "session",
                "agent_name": self._agent_name,
            }
            try:
                resp = await self._client.post(
                    f"{self._base}/sessions",
                    json=body,
                    headers=self._headers,
                )
                resp.raise_for_status()
                new_sid = str(resp.json()["id"])
                self._session_id = new_sid
                logger.info(f"语音会话已热重置为全新会话：{new_sid}")
                await self._send_ui(
                    {
                        "type": "session_reset",
                        "session_id": new_sid,
                        "agent_name": self._agent_name,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("热重置语音会话失败")
                await self._send_ui({"type": "error", "message": f"重置新会话失败：{exc}"})
            return
        if msg_type == "set_language":
            self._language = normalize_voice_lang(str(message.get("language") or "zh"))
            await self._send_ui(
                {
                    "type": "language_changed",
                    "language": self._language,
                    "label": VOICE_LANG_LABELS.get(self._language, self._language),
                }
            )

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

        # 若用户直接用口头指令要求切换中/英/日/韩（如“跟我说日语吧”“换成韩语”），自动同步更新会话语种与前端选择器
        spoken_target = detect_spoken_lang_switch(user_text)
        if spoken_target and spoken_target != self._language:
            self._language = spoken_target
            await self.push_frame(SetLanguageSystemFrame(language=spoken_target), FrameDirection.UPSTREAM)
            await self.push_frame(SetLanguageSystemFrame(language=spoken_target), FrameDirection.DOWNSTREAM)
            await self._send_ui(
                {
                    "type": "language_changed",
                    "language": spoken_target,
                    "label": VOICE_LANG_LABELS.get(spoken_target, spoken_target),
                    "source": "voice",
                }
            )

        turn_lang = resolve_turn_lang(self._language, user_text, self.last_asr_lang)
        self.last_asr_lang = ""

        await self._send_ui({"type": "user_text", "text": user_text, "language": turn_lang})
        await self.push_frame(TurnLanguageFrame(language=turn_lang))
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
        chart_splitter = VoiceChartStreamSplitter()
        current_emotion = DEFAULT_EMOTION
        tool_started_at: dict[str, Any] = {}

        async def _emit_spoken_and_charts(clean_chunk: str, *, flush_end: bool = False) -> None:
            nonlocal spoke_anything, reply_so_far, last_char
            spoken_out, extracted_charts = chart_splitter.feed(clean_chunk)
            if flush_end:
                tail_spoken, tail_charts = chart_splitter.flush()
                spoken_out += tail_spoken
                extracted_charts.extend(tail_charts)
            if spoken_out:
                await self.stop_ttfb_metrics()
                spoke_anything = True
                reply_so_far += spoken_out
                last_char = spoken_out.rstrip()[-1:] or last_char
                await self.push_frame(LLMTextFrame(spoken_out))
                await self._send_ui({"type": "assistant_delta", "text": spoken_out})
            for ch in extracted_charts:
                await self._send_ui(
                    {
                        "type": "chart",
                        "title": ch.title,
                        "chart_type": ch.chart_type,
                        "option": ch.option,
                    }
                )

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
                json={
                    "content": content,
                    "run_id": run_id,
                    "voice_mode": True,
                    "voice_lang": turn_lang,
                    "kb": {"enabled": True},
                },
                headers=self._headers,
            ) as resp:
                if resp.status_code != 200:
                    detail = (await resp.aread()).decode("utf-8", "ignore")[:200]
                    logger.error(f"网关返回 {resp.status_code}：{detail}")
                    await _set_emotion("抱歉")
                    if resp.status_code in (401, 403):
                        spoken = get_error_speech("auth", turn_lang)
                        ui_message = "登录令牌无效或已过期（网关返回 401/403），请在页面上重新登录"
                    else:
                        spoken = get_error_speech("gateway", turn_lang)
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
                                await _emit_spoken_and_charts(clean_text)
                    elif kind == "thinking_delta":
                        # 中间调工具步骤产生的排查说明：仅静默刷新界面进度提示，绝不送入语音合成或正文气泡
                        raw_thought = str(event.get("text") or "").strip()
                        if raw_thought and not spoke_anything:
                            first_line = raw_thought.splitlines()[0].strip()
                            if len(first_line) > 42:
                                first_line = first_line[:42] + "…"
                            if first_line:
                                await self._send_ui(
                                    {
                                        "type": "narration",
                                        "text": first_line,
                                        "tool_name": "",
                                        "label": "推理排查中",
                                    }
                                )
                    elif kind == "tool_call":
                        tool_name = str(event.get("tool_name") or "")
                        tool_input = event.get("tool_input")
                        now = time.monotonic()
                        tool_started_at[tool_name] = (now, tool_input)
                        category, label = _classify_tool(tool_name, tool_input)
                        await self._send_ui(
                            {
                                "type": "tool",
                                "phase": "start",
                                "tool_name": tool_name,
                                "category": category,
                                "label": label,
                            }
                        )
                        narration = None
                        if narration_count == 0:
                            narration = get_tool_narration(tool_name, turn_lang)
                        elif narration_count == 1 and not spoke_anything and now - last_narration >= _STILL_WORKING_SECS:
                            narration = get_still_working_narration(turn_lang)
                        if narration:
                            narration_count += 1
                            last_narration = now
                            await self.stop_ttfb_metrics()
                            await _set_emotion(DEFAULT_EMOTION)
                            await self._send_ui(
                                {
                                    "type": "narration",
                                    "text": narration,
                                    "tool_name": tool_name,
                                    "label": label,
                                }
                            )
                            # 用 TTSSpeakFrame 立即播报，不等断句器的后续文本，也不写入上下文
                            await self.push_frame(
                                TTSSpeakFrame(narration, append_to_context=False)
                            )
                            last_char = "。"
                    elif kind == "tool_result":
                        t_name = str(event.get("tool_name") or "")
                        started_entry = tool_started_at.pop(t_name, None)
                        if isinstance(started_entry, tuple):
                            started, saved_input = started_entry
                        else:
                            started, saved_input = started_entry, None
                        elapsed_ms = max(1, round((time.monotonic() - started) * 1000)) if started else None
                        category, label = _classify_tool(t_name, saved_input)
                        await self._send_ui(
                            {
                                "type": "tool",
                                "phase": "end",
                                "tool_name": t_name,
                                "category": category,
                                "label": label,
                                "is_error": bool(event.get("is_error")),
                                "elapsed_ms": elapsed_ms,
                            }
                        )
                    elif kind == "permission_request":
                        req_id = str(event.get("request_id") or "")
                        self._pending_permission_id = req_id or None
                        await self._send_ui(
                            {
                                "type": "permission_request",
                                "request_id": req_id,
                                "tool_name": event.get("tool_name"),
                                "reason": event.get("reason"),
                            }
                        )
                        await _set_emotion("认真")
                        await self.push_frame(
                            TTSSpeakFrame(
                                get_permission_prompt_speech(turn_lang),
                                append_to_context=False,
                            )
                        )
                        last_char = "。"
                    elif kind == "status":
                        await self._send_ui({"type": "status", "message": event.get("message")})
                    elif kind == "error":
                        message = str(event.get("message") or "")
                        await self._send_ui({"type": "error", "message": message})
                        if message != "Generation aborted" and not spoke_anything:
                            await _set_emotion("抱歉")
                            await self.push_frame(LLMTextFrame(get_error_speech("turn", turn_lang)))
                    elif kind == "done":
                        # 注意：网关每完成一次模型调用（包括决定调用工具的中间步骤）都会发 done，
                        # 并不代表整轮结束；整轮结束以 SSE 流关闭为准，这里继续读取。
                        continue

                # 流关闭前把解析器与图表剥离器里可能残留的缓冲全部冲刷吐出
                _, tail_text = emotion_parser.flush()
                await _emit_spoken_and_charts(tail_text, flush_end=True)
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
            self._pending_permission_id = None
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
        await self._cancel_active_turn()
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
        await self._client.aclose()
