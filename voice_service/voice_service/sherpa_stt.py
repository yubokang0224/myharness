"""基于 sherpa-onnx SenseVoice 的本地语音识别服务。

与 Pipecat 内置的 FunASRSTTService 思路一致（按人声检测切出的语音段整段识别），
但改用 onnxruntime 推理，不依赖 PyTorch，在 CPU 上识别 7 秒语音约 80 毫秒。
"""

from __future__ import annotations

import asyncio
import io
import re
import wave
from collections.abc import AsyncGenerator
from pathlib import Path

import numpy as np
import sherpa_onnx
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from voice_service.hud_observer import SetLanguageSystemFrame
from voice_service.i18n_voice import normalize_voice_lang

_SAMPLE_RATE = 16000
# SenseVoice 可能输出的情感/事件标记，例如 <|HAPPY|>，需要清理
_TAG_RE = re.compile(r"<\|[^|]*\|>")
# 纯语气词/附和词，不视为有效输入（防止“嗯”“啊”触发新一轮）
_FILLER_RE = re.compile(r"^[嗯啊哦噢呃额唔哈诶欸。，、！？!?,.\s]*$")

_PIPECAT_LANG_MAP = {
    "zh": Language.ZH,
    "en": Language.EN,
    "ja": Language.JA,
    "ko": Language.KO,
}


def load_sense_voice(model_dir: str, language: str = "auto", num_threads: int = 4) -> sherpa_onnx.OfflineRecognizer:
    """加载 SenseVoice 识别器（进程内加载一次，各会话共享；默认 auto 支持中英日韩自动识别）。"""
    model_path = Path(model_dir)
    model_file = next(iter(sorted(model_path.glob("model*.onnx"))), None)
    if model_file is None:
        raise FileNotFoundError(f"未找到 SenseVoice 模型文件：{model_dir}")
    logger.info(f"加载 SenseVoice 多语种模型：{model_file}（模式={language or 'auto'}）")
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_file),
        tokens=str(model_path / "tokens.txt"),
        num_threads=num_threads,
        use_itn=True,
        language=language,
    )


def decode_pcm_with_sense_voice(recognizer: sherpa_onnx.OfflineRecognizer, pcm16_bytes: bytes) -> tuple[str, str]:
    """解码 16kHz 16 位单声道 PCM 字节，返回 (清理后文本, 归一化语种代码)。"""
    if not pcm16_bytes:
        return "", "zh"
    samples = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    stream = recognizer.create_stream()
    stream.accept_waveform(_SAMPLE_RATE, samples)
    recognizer.decode_stream(stream)
    text = _TAG_RE.sub("", stream.result.text or "").strip()
    raw_lang = getattr(stream.result, "lang", "") or ""
    detected = normalize_voice_lang(raw_lang) if raw_lang else "zh"
    return text, detected


def decode_wav_with_sense_voice(recognizer: sherpa_onnx.OfflineRecognizer, wav_bytes: bytes) -> tuple[str, str]:
    """从 WAV 容器字节提取 PCM 并用 SenseVoice 解码，返回 (清理后文本, 归一化语种代码)。"""
    if not wav_bytes:
        return "", "zh"
    if wav_bytes[:4] == b"RIFF":
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            pcm_bytes = wf.readframes(wf.getnframes())
    else:
        pcm_bytes = wav_bytes
    return decode_pcm_with_sense_voice(recognizer, pcm_bytes)


class SherpaSenseVoiceSTTService(SegmentedSTTService):
    """使用 SenseVoice 对整段语音做多语种识别。"""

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
        self._language = normalize_voice_lang(language)

    def can_generate_metrics(self) -> bool:
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, SetLanguageSystemFrame):
            self._language = normalize_voice_lang(frame.language)
            await self.push_frame(frame, direction)
            return
        await super().process_frame(frame, direction)

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        """识别一段语音并输出转写结果与语种标记。"""
        await self.start_processing_metrics()
        try:
            text, detected = await asyncio.to_thread(decode_pcm_with_sense_voice, self._recognizer, audio)
        except Exception as exc:  # noqa: BLE001
            logger.exception("SenseVoice 识别失败")
            await self.stop_processing_metrics()
            yield ErrorFrame(f"语音识别失败：{exc}")
            return
        await self.stop_processing_metrics()

        if not text or _FILLER_RE.match(text):
            logger.debug(f"忽略空白或语气词识别结果：[{text}]")
            return
        eff_lang = detected if self._language == "auto" else self._language
        logger.info(f"本地多语种识别结果（{eff_lang}）：[{text}]")
        yield TranscriptionFrame(
            text,
            self._user_id,
            time_now_iso8601(),
            _PIPECAT_LANG_MAP.get(eff_lang),
        )
