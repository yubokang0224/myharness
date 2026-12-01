"""全息界面实时状态观察器与声控权限拦截器。

包含两部分职责：
1. VoicePermissionInterceptor（置于语音识别与用户上下文聚合器之间）：
   - 当智能体正挂起等待安全指令确认时，自动识别用户的简短口头确认/拒绝指令（如“确认”“同意”“取消”），
     直接完成审批并消费该识别帧，避免口头确认被当成新一轮聊天或误打断正在执行的任务。
2. VoiceHudObserver（置于语音合成与输出传输之间）：
   - 音频级情绪对齐、人声活动广播与毫秒级全链路遥测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pipecat.frames.frames import (
    AudioRawFrame,
    DataFrame,
    Frame,
    InterruptionFrame,
    MetricsFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    SystemFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import ProcessingMetricsData, TTFBMetricsData
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from voice_service.emotion import DEFAULT_EMOTION, EmotionUpdateFrame, normalize_emotion
from voice_service.i18n_voice import normalize_voice_lang

if TYPE_CHECKING:
    from voice_service.agent_bridge import OpenHarnessAgentService

_CLEAN_RE = re.compile(r"[\s，。！？!?、,.；;：“”\"'‘’（）()~～]+")
_LEADING_FILLER_RE = re.compile(
    r"^(嗯+|啊+|哦+|噢+|好嘞|那个|小明|小锦|well|uh+|um+|hey|xiaoming|えっと|あの|シャオミン|음+|어+|저기|샤오밍)+",
    re.IGNORECASE,
)

_DENY_KEYWORDS = (
    # 中文拒绝词
    "拒绝",
    "不同意",
    "不允许",
    "不授权",
    "不确认",
    "取消",
    "不要",
    "别执行",
    "不执行",
    "算了",
    "不行",
    "停止",
    # 日语拒绝词
    "キャンセル",
    "拒否",
    "いいえ",
    "だめ",
    "ダメ",
    "やめて",
    "中止",
    "しない",
    # 韩语拒绝词
    "취소",
    "거부",
    "거절",
    "아니요",
    "안돼",
    "중지",
    "하지마",
)
_APPROVE_KEYWORDS = (
    # 中文授权词
    "确认",
    "同意",
    "允许",
    "授权",
    "批准",
    "可以",
    "执行",
    "继续",
    "没问题",
    "好的",
    "好呀",
    "好啊",
    "行啊",
    "行的",
    # 日语授权词
    "確認",
    "承認",
    "はい",
    "いいよ",
    "いいです",
    "オッケー",
    "実行",
    "進めて",
    "お願いします",
    "大丈夫",
    # 韩语授权词
    "확인",
    "승인",
    "좋아요",
    "진행",
    "실행",
    "오케이",
    "괜찮아요",
    "허용",
)
_EXACT_APPROVE = {"好", "行", "对", "是", "嗯", "中", "要", "네", "예"}
_EXACT_DENY = {"不", "否", "别", "아니"}

_EN_APPROVE_RE = re.compile(
    r"\b(confirm|confirmed|approve|approved|yes|yep|yeah|sure|ok|okay|proceed|allow|go\s*ahead|do\s*it)\b",
    re.IGNORECASE,
)
_EN_DENY_RE = re.compile(
    r"\b(cancel|deny|reject|no|nope|stop|abort|don'?t|do\s+not|never\s*mind)\b",
    re.IGNORECASE,
)


@dataclass
class ClientApproveFrame(SystemFrame):
    """前端安全确认系统高优控制帧（不经普通数据队列排队，毫秒级穿透至智能体桥接节点）。"""

    request_id: str = ""
    approved: bool = False


@dataclass
class ManualInterruptSystemFrame(SystemFrame):
    """前端用户主动点击「立即打断」按钮触发的强制中断系统帧。"""


@dataclass
class SetLanguageSystemFrame(SystemFrame):
    """前端实时切换对话语种的系统高优控制帧（zh / en / ja / ko / auto）。"""

    language: str = "zh"


@dataclass
class TurnLanguageFrame(DataFrame):
    """沿流水线保序传递本轮实际解析出的应答语种（zh / en / ja / ko），驱动语音合成对齐发音语言。"""

    language: str = "zh"


def match_voice_approval(text: str) -> bool | None:
    """判定一段简短语音识别文本（中/英/日/韩）是否为口头授权（True）、拒绝（False）或新话题（None）。"""
    raw = (text or "").strip()
    if not raw:
        return None

    # 英文单词口令匹配（不超过 6 个词的短句才视为审批口令）
    ascii_words = re.findall(r"[A-Za-z']+", raw)
    if ascii_words and len(ascii_words) <= 6 and len(raw) <= 42:
        if _EN_DENY_RE.search(raw):
            return False
        if _EN_APPROVE_RE.search(raw):
            return True

    cleaned = _CLEAN_RE.sub("", raw)
    if not cleaned:
        return None
    stripped = _LEADING_FILLER_RE.sub("", cleaned) or cleaned
    # 超过 14 个字符的长句视为用户提出了新问题，不当作纯审批口令
    if len(stripped) > 14:
        return None
    if stripped in _EXACT_DENY or any(k in stripped for k in _DENY_KEYWORDS):
        return False
    if stripped in _EXACT_APPROVE or any(k in stripped for k in _APPROVE_KEYWORDS):
        return True
    return None


class VoicePermissionInterceptor(FrameProcessor):
    """在安全确认等待窗口内拦截简短口头授权/拒绝指令，并同步记录最近一次声学检测语种。"""

    def __init__(self, *, agent: "OpenHarnessAgentService", **kwargs):
        super().__init__(**kwargs)
        self._agent = agent

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, TranscriptionFrame):
            if getattr(frame, "language", None):
                self._agent.last_asr_lang = normalize_voice_lang(str(frame.language))
            if self._agent.pending_permission_id:
                decision = match_voice_approval(frame.text)
                if decision is not None:
                    await self._agent.resolve_pending_permission(
                        approved=decision,
                        source="voice",
                        spoken_text=frame.text,
                    )
                    # 消费掉口令帧，不再送入用户聚合器触发新一轮对话
                    return
                # 用户未说确认/拒绝，而是直接改口说了新指令：先终止挂起的旧审批轮次，再放行新问题
                await self._agent.cancel_pending_permission_turn()

        await self.push_frame(frame, direction)


class VoiceHudObserver(FrameProcessor):
    """面向全息界面的非侵入式流水线观察与同步帧注入器。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._pending_emotion: str = DEFAULT_EMOTION
        self._emitted_emotion: str = DEFAULT_EMOTION

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, InterruptionFrame):
            self._pending_emotion = DEFAULT_EMOTION
            self._emitted_emotion = DEFAULT_EMOTION
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, EmotionUpdateFrame):
            self._pending_emotion = normalize_emotion(frame.emotion)
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, AudioRawFrame) and direction == FrameDirection.DOWNSTREAM:
            if self._pending_emotion != self._emitted_emotion:
                self._emitted_emotion = self._pending_emotion
                # 使用普通顺序消息帧，确保严格排在该句首块音频数据之前送达浏览器
                await self.push_frame(
                    OutputTransportMessageFrame(
                        message={"type": "emotion_sync", "emotion": self._emitted_emotion}
                    ),
                    direction,
                )
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, UserStartedSpeakingFrame):
            await self.push_frame(
                OutputTransportMessageUrgentFrame(message={"type": "vad", "speaking": True}),
                FrameDirection.DOWNSTREAM,
            )
        elif isinstance(frame, UserStoppedSpeakingFrame):
            await self.push_frame(
                OutputTransportMessageUrgentFrame(message={"type": "vad", "speaking": False}),
                FrameDirection.DOWNSTREAM,
            )
        elif isinstance(frame, MetricsFrame):
            for item in getattr(frame, "data", []) or []:
                stage = self._classify_metric(item)
                if stage and getattr(item, "value", 0) > 0:
                    ms = max(1, round(float(item.value) * 1000))
                    await self.push_frame(
                        OutputTransportMessageUrgentFrame(
                            message={"type": "telemetry", "stage": stage, "ms": ms}
                        ),
                        FrameDirection.DOWNSTREAM,
                    )

        await self.push_frame(frame, direction)

    @staticmethod
    def _classify_metric(item: object) -> str | None:
        proc = str(getattr(item, "processor", "") or "").lower()
        if isinstance(item, ProcessingMetricsData) and ("stt" in proc or "asr" in proc):
            return "asr"
        if isinstance(item, TTFBMetricsData):
            if "tts" in proc:
                return "tts"
            if "agent" in proc or "llm" in proc:
                return "llm"
        return None
