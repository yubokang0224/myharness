"""远程 HTTP 语音识别适配器。

对接部署在推理服务器上的 ASR 服务：
- 健康检查：GET  /api/asr/health
- 语音转文字：POST /api/asr/transcribe?lang=zh-CN（Content-Type: audio/wav，直接发 WAV 字节，上限 12 MiB）

Pipecat 的 SegmentedSTTService 会在人声检测切出语音段后自动重采样到 16kHz 并封装为 WAV，
直接复用了进程内共享的 httpx 连接池，减少重复握手延迟。
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator

import httpx
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from voice_service.hotwords import apply_corrections

_SAMPLE_RATE = 16000
_MAX_WAV_BYTES = 12 * 1024 * 1024
_FILLER_RE = re.compile(r"^[嗯啊哦噢呃额唔哈诶欸。，、！？!?,.\s]*$")

_LANG_MAP = {
    "zh": Language.ZH,
    "en": Language.EN,
    "ja": Language.JA,
    "ko": Language.KO,
    "de": Language.DE,
    "fr": Language.FR,
    "es": Language.ES,
}


def _to_pipecat_language(lang: str) -> Language | None:
    prefix = lang.split("-", 1)[0].lower()
    return _LANG_MAP.get(prefix)


class RemoteAsrClient:
    """进程内共享的远程 ASR 客户端（连接池复用）。"""

    def __init__(
        self,
        *,
        base_url: str,
        lang: str = "zh-CN",
        verify_ssl: bool = False,
        api_key: str = "",
        timeout_secs: float = 15.0,
        corrections: dict[str, str] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.lang = lang
        self.corrections = corrections or {}
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            verify=verify_ssl,
            timeout=httpx.Timeout(connect=5.0, read=timeout_secs, write=10.0, pool=5.0),
            trust_env=False,
        )

    async def check_health(self) -> dict | None:
        """探测远程识别服务健康状态；异常时仅记录警告，不阻塞语音服务启动。"""
        try:
            resp = await self._client.get("/api/asr/health")
            if resp.status_code == 200:
                info = resp.json()
                logger.info(
                    f"远程 ASR 已就绪：{self.base_url}，引擎={info.get('engine')}，"
                    f"节点={info.get('instancesReady')}/{info.get('instancesTotal')}，"
                    f"服务端热词={info.get('hotwordsCount')}，本地同音替换={len(self.corrections)}"
                )
                return info
            logger.warning(f"远程 ASR 健康检查返回 {resp.status_code}：{resp.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"远程 ASR 健康检查失败（启动不中断）：{exc}")
        return None

    async def transcribe_wav(self, wav_bytes: bytes) -> str:
        """发送 16kHz WAV 字节并解析识别文本。"""
        if len(wav_bytes) > _MAX_WAV_BYTES:
            raise ValueError(f"单段音频超过 12 MiB 上限（当前 {len(wav_bytes) / 1024 / 1024:.1f} MiB）")
        resp = await self._client.post(
            "/api/asr/transcribe",
            params={"lang": self.lang},
            content=wav_bytes,
            headers={"Content-Type": "audio/wav"},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"远程 ASR 返回 HTTP {resp.status_code}：{resp.text[:200]}")
        payload = resp.json()
        if not payload.get("ok", True):
            raise RuntimeError(f"远程 ASR 识别错误：{payload.get('error') or payload}")
        if payload.get("hallucinationFiltered"):
            logger.debug("远程 ASR 过滤了幻觉片段")
            return ""
        text = str(payload.get("text") or "").strip()
        if not text:
            return ""
        return apply_corrections(text, self.corrections)

    async def aclose(self) -> None:
        await self._client.aclose()


class RemoteHttpSTTService(SegmentedSTTService):
    """按人声检测切出的语音段调用远程 HTTP ASR 识别。"""

    @property
    def wants_wav_segments(self) -> bool:
        """让基类自动封装 16 位单声道 WAV 头，直接以 audio/wav 发送。"""
        return True

    @property
    def segment_sample_rate(self) -> int:
        """远程服务标准采样率为 16kHz。"""
        return _SAMPLE_RATE

    def __init__(self, *, client: RemoteAsrClient, **kwargs):
        super().__init__(**kwargs)
        self._client = client
        self._language = _to_pipecat_language(client.lang)

    def can_generate_metrics(self) -> bool:
        return True

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        await self.start_processing_metrics()
        try:
            text = await self._client.transcribe_wav(audio)
        except Exception as exc:  # noqa: BLE001
            logger.exception("远程 ASR 识别失败")
            await self.stop_processing_metrics()
            yield ErrorFrame(f"远程语音识别失败：{exc}")
            return
        await self.stop_processing_metrics()

        if not text or _FILLER_RE.match(text):
            logger.debug(f"忽略空白或语气词识别结果：[{text}]")
            return
        logger.info(f"远程识别结果：[{text}]")
        yield TranscriptionFrame(text, self._user_id, time_now_iso8601(), self._language)
