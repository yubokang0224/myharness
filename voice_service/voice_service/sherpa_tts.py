"""基于 sherpa-onnx Kokoro 多语种模型的本地语音合成服务。

Pipecat 会先把大模型输出按句切分，再逐句调用 run_tts；这里在后台线程合成，
通过回调把音频分块推回事件循环，做到边合成边播放。被打断时回调返回 0，立即停止合成。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import sherpa_onnx
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame
from pipecat.services.tts_service import TTSService
from pipecat.utils.text.markdown_text_filter import MarkdownTextFilter


def _join_existing(base: Path, names: list[str]) -> str:
    """把存在的文件拼成 sherpa-onnx 需要的逗号分隔路径串。"""
    return ",".join(str(base / n) for n in names if (base / n).exists())


@dataclass
class KokoroEngine:
    """进程内共享的合成引擎。sherpa-onnx 合成不保证线程安全，用锁串行化。"""

    tts: sherpa_onnx.OfflineTts
    lock: threading.Lock

    @property
    def sample_rate(self) -> int:
        return self.tts.sample_rate


def load_kokoro(model_dir: str, num_threads: int = 6) -> KokoroEngine:
    """加载 Kokoro 多语种模型。"""
    base = Path(model_dir)
    if not (base / "model.onnx").exists():
        raise FileNotFoundError(f"未找到 Kokoro 模型文件：{base / 'model.onnx'}")
    kokoro = sherpa_onnx.OfflineTtsKokoroModelConfig(
        model=str(base / "model.onnx"),
        voices=str(base / "voices.bin"),
        tokens=str(base / "tokens.txt"),
        data_dir=str(base / "espeak-ng-data"),
        lexicon=_join_existing(base, ["lexicon-us-en.txt", "lexicon-zh.txt"]),
    )
    config = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(kokoro=kokoro, num_threads=num_threads),
        # 中文数字、日期、电话号码的读法规则
        rule_fsts=_join_existing(base, ["phone-zh.fst", "date-zh.fst", "number-zh.fst"]),
        max_num_sentences=1,
    )
    logger.info(f"加载 Kokoro 模型：{base}")
    return KokoroEngine(tts=sherpa_onnx.OfflineTts(config), lock=threading.Lock())


class SherpaKokoroTTSService(TTSService):
    """使用 Kokoro 多语种模型合成中文（夹杂英文）语音。"""

    def __init__(self, *, engine: KokoroEngine, speaker_id: int = 50, speed: float = 1.0, **kwargs):
        self._engine = engine
        self._speaker_id = speaker_id
        self._speed = speed
        super().__init__(
            sample_rate=engine.sample_rate,
            push_start_frame=True,
            push_stop_frames=True,
            # 去掉 Markdown 符号，避免把“**”“#”念出来
            text_filters=[MarkdownTextFilter()],
            **kwargs,
        )

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        """合成一句话，按块产出音频帧。"""
        text = text.strip()
        if not text:
            return

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[np.ndarray | Exception | None] = asyncio.Queue()
        stop_flag = threading.Event()
        engine = self._engine

        def _on_chunk(samples, _progress) -> int:
            if stop_flag.is_set():
                return 0
            loop.call_soon_threadsafe(queue.put_nowait, np.array(samples, dtype=np.float32))
            return 1

        def _generate() -> None:
            try:
                with engine.lock:
                    if not stop_flag.is_set():
                        engine.tts.generate(text, sid=self._speaker_id, speed=self._speed, callback=_on_chunk)
            except Exception as exc:  # noqa: BLE001
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        await self.start_tts_usage_metrics(text)
        loop.run_in_executor(None, _generate)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    yield ErrorFrame(error=f"语音合成失败：{item}")
                    break
                await self.stop_ttfb_metrics()
                pcm = (np.clip(item, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                yield TTSAudioRawFrame(
                    audio=pcm,
                    sample_rate=engine.sample_rate,
                    num_channels=1,
                    context_id=context_id,
                )
        finally:
            # 被打断（任务取消）时通知合成线程尽快停止
            stop_flag.set()
            await self.stop_ttfb_metrics()
