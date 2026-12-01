"""浏览器 ↔ 语音服务之间的 WebSocket 协议。

上行：
- 二进制帧：16kHz / 16 位 / 单声道 PCM 音频
- 文本帧：JSON 控制消息（如 {"type": "approve", ...}）
下行：
- 二进制帧：语音合成的 PCM 音频（采样率见 ready 消息里的 sample_rate）
- 文本帧：JSON 消息，其中 {"type": "interrupt"} 表示用户插话，前端须立即清空播放队列
"""

from __future__ import annotations

import json

from loguru import logger

from pipecat.frames.frames import (
    AudioRawFrame,
    Frame,
    InputAudioRawFrame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer

from voice_service.hud_observer import (
    ClientApproveFrame,
    ManualInterruptSystemFrame,
    SetLanguageSystemFrame,
)
from voice_service.i18n_voice import normalize_voice_lang


class BrowserVoiceSerializer(FrameSerializer):
    """原始 PCM + JSON 的简单协议，前端无需引入任何 SDK。"""

    def __init__(self, *, audio_in_sample_rate: int = 16000, audio_out_sample_rate: int | None = None):
        super().__init__(
            FrameSerializer.InputParams(
                audio_in_sample_rate=audio_in_sample_rate,
                audio_out_sample_rate=audio_out_sample_rate,
            )
        )

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            return json.dumps({"type": "interrupt"})
        if isinstance(frame, AudioRawFrame):
            data = await self._resample_audio_out(frame)
            return data or None
        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            if self.should_ignore_frame(frame):
                return None
            return json.dumps(frame.message, ensure_ascii=False)
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)):
            audio = await self._resample_audio_in(bytes(data))
            if not audio:
                return None
            return InputAudioRawFrame(audio=audio, num_channels=1, sample_rate=self._sample_rate)
        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            logger.warning(f"无法解析的前端消息：{data[:100]}")
            return None
        if isinstance(message, dict):
            msg_type = message.get("type")
            if msg_type == "approve":
                return ClientApproveFrame(
                    request_id=str(message.get("request_id") or ""),
                    approved=bool(message.get("approved")),
                )
            if msg_type == "manual_interrupt":
                return ManualInterruptSystemFrame()
            if msg_type == "set_language":
                return SetLanguageSystemFrame(
                    language=normalize_voice_lang(str(message.get("language") or "zh"))
                )
        return InputTransportMessageFrame(message=message)
