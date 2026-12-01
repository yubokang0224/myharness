"""基于 FunASR SeACo-Paraformer 的本地语音识别服务（支持热词）。

SeACo-Paraformer large 是达摩院中文识别效果最好的开源模型之一，可通过热词提升
设备号、工序名、专业术语的识别准确率。实测 CPU 上每句约 0.2 秒。
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import AsyncGenerator
from pathlib import Path

import numpy as np
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from voice_service.hotwords import apply_corrections, load_hotwords

__all__ = ["ParaformerEngine", "ParaformerSTTService", "apply_corrections", "load_hotwords"]

_SAMPLE_RATE = 16000
_FILLER_RE = re.compile(r"^[嗯啊哦噢呃额唔哈诶欸。，、！？!?,.\s]*$")


class ParaformerEngine:
    """进程内共享的 Paraformer 模型；FunASR 推理不保证线程安全，用锁串行化。"""

    def __init__(self, model_dir: str, hotwords: list[str], device: str = "cpu", corrections: dict[str, str] | None = None):
        from funasr import AutoModel

        if not (Path(model_dir) / "model.pt").exists():
            raise FileNotFoundError(f"未找到 Paraformer 模型：{model_dir}")
        logger.info(f"加载 SeACo-Paraformer 模型：{model_dir}")
        self._model = AutoModel(model=model_dir, device=device, disable_update=True, log_level="ERROR")
        self._lock = threading.Lock()
        self.hotwords = hotwords
        self.corrections = corrections or {}
        # 预热一次，避免第一句话额外耗时
        self.transcribe(np.zeros(_SAMPLE_RATE, dtype=np.float32))
        logger.info(f"Paraformer 就绪，热词 {len(hotwords)} 个，同音替换 {len(self.corrections)} 条")

    def transcribe(self, samples: np.ndarray) -> str:
        kwargs = {"hotword": " ".join(self.hotwords)} if self.hotwords else {}
        with self._lock:
            # 关闭 FunASR 默认的进度条输出，避免刷屏
            result = self._model.generate(input=samples, disable_pbar=True, **kwargs)
        if not result:
            return ""
        text = str(result[0].get("text", "")).replace(" ", "").strip()
        return apply_corrections(text, self.corrections)


class ParaformerSTTService(SegmentedSTTService):
    """按人声检测切出的语音段整段识别。"""

    @property
    def wants_wav_segments(self) -> bool:
        return False

    @property
    def segment_sample_rate(self) -> int:
        return _SAMPLE_RATE

    def __init__(self, *, engine: ParaformerEngine, **kwargs):
        super().__init__(**kwargs)
        self._engine = engine

    def can_generate_metrics(self) -> bool:
        return True

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        await self.start_processing_metrics()
        samples = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
        try:
            text = await asyncio.to_thread(self._engine.transcribe, samples)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Paraformer 识别失败")
            await self.stop_processing_metrics()
            yield ErrorFrame(f"语音识别失败：{exc}")
            return
        await self.stop_processing_metrics()

        if not text or _FILLER_RE.match(text):
            logger.debug(f"忽略空白或语气词识别结果：[{text}]")
            return
        logger.info(f"识别结果：[{text}]")
        yield TranscriptionFrame(text, self._user_id, time_now_iso8601(), Language.ZH)
