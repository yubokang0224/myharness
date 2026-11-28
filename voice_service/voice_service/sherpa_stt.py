"""基于 sherpa-onnx SenseVoice 的本地语音识别服务。

与 Pipecat 内置的 FunASRSTTService 思路一致（按人声检测切出的语音段整段识别），
但改用 onnxruntime 推理，不依赖 PyTorch，在 CPU 上识别 7 秒语音约 80 毫秒。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator
from pathlib import Path

import numpy as np
import sherpa_onnx
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

_SAMPLE_RATE = 16000
# SenseVoice 可能输出的情感/事件标记，例如 <|HAPPY|>，需要清理
_TAG_RE = re.compile(r"<\|[^|]*\|>")
# 纯语气词/附和词，不视为有效输入（防止“嗯”“啊”触发新一轮）
_FILLER_RE = re.compile(r"^[嗯啊哦噢呃额唔哈诶欸。，、！？!?,.\s]*$")


def load_sense_voice(model_dir: str, language: str = "zh", num_threads: int = 4) -> sherpa_onnx.OfflineRecognizer:
    """加载 SenseVoice 识别器（进程内加载一次，各会话共享）。"""
    model_path = Path(model_dir)
    model_file = next(iter(sorted(model_path.glob("model*.onnx"))), None)
    if model_file is None:
        raise FileNotFoundError(f"未找到 SenseVoice 模型文件：{model_dir}")
    logger.info(f"加载 SenseVoice 模型：{model_file}")
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_file),
        tokens=str(model_path / "tokens.txt"),
        num_threads=num_threads,
        use_itn=True,
        language=language,
    )


class SherpaSenseVoiceSTTService(SegmentedSTTService):
    """使用 SenseVoice 对整段语音做识别。"""

    @property
    def wants_wav_segments(self) -> bool:
        """直接接收 16 位 PCM，不需要 WAV 头。"""
        return False

    @property
    def segment_sample_rate(self) -> int:
        """SenseVoice 需要 16kHz 音频。"""
        return _SAMPLE_RATE

    def __init__(self, *, recognizer: sherpa_onnx.OfflineRecognizer, language: str = "zh", **kwargs):
        super().__init__(**kwargs)
        self._recognizer = recognizer
        self._language = language

    def can_generate_metrics(self) -> bool:
        return True

    def _decode(self, audio: bytes) -> str:
        samples = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
        stream = self._recognizer.create_stream()
        stream.accept_waveform(_SAMPLE_RATE, samples)
        self._recognizer.decode_stream(stream)
        return _TAG_RE.sub("", stream.result.text).strip()

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        """识别一段语音并输出转写结果。"""
        await self.start_processing_metrics()
        try:
            text = await asyncio.to_thread(self._decode, audio)
        except Exception as exc:  # noqa: BLE001
            logger.exception("SenseVoice 识别失败")
            await self.stop_processing_metrics()
            yield ErrorFrame(f"语音识别失败：{exc}")
            return
        await self.stop_processing_metrics()

        if not text or _FILLER_RE.match(text):
            logger.debug(f"忽略空白或语气词识别结果：[{text}]")
            return
        logger.info(f"识别结果：[{text}]")
        yield TranscriptionFrame(
            text,
            self._user_id,
            time_now_iso8601(),
            Language.ZH if self._language == "zh" else None,
        )
