"""基于 Qwen3-TTS（OpenAI 兼容 HTTP 流式接口）的语音合成适配器。

对接 qwentts.cpp 的 tts-server（本地处理器或显卡服务器均可）：
- 健康检查：GET  /health
- 音色列表：GET  /v1/audio/voices
- 音色注册：POST /v1/audio/voices（支持 .spk/.rvq 预提取特征或 .wav 原音频）
- 流式合成：POST /v1/audio/speech（response_format="pcm"，实时返回 24kHz 16 位单声道字节流）

增强能力：
1. 三种模式无缝切换：1.7B VoiceDesign 动态情绪指令 / Base 多情绪克隆音色 / CustomVoice 内置音色；
2. 句首静音自动裁切（保留 20ms 自然起音缓冲），消除句间尴尬空白；
3. 短句自动合并，减少过短叹词单独触发合成的延迟与朗读停顿；
4. 用户插话打断时立即断开连接，服务端在回调中同步中止推理。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np
from loguru import logger

from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InputTransportMessageFrame,
    InterruptionFrame,
    OutputTransportMessageUrgentFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.tts_service import TTSService
from pipecat.utils.text.base_text_aggregator import Aggregation, TextType
from pipecat.utils.text.markdown_text_filter import MarkdownTextFilter
from pipecat.utils.text.simple_text_aggregator import SimpleTextAggregator

from voice_service.emotion import (
    CUSTOMVOICE_EMOTION_INSTRUCTIONS,
    DEFAULT_EMOTION,
    DEFAULT_EMOTION_INSTRUCTIONS,
    EmotionUpdateFrame,
    normalize_emotion,
)
from voice_service.hud_observer import SetLanguageSystemFrame, TurnLanguageFrame
from voice_service.i18n_voice import (
    MULTILINGUAL_EMOTION_INSTRUCTIONS,
    TTS_LANGUAGE_NAMES,
    detect_text_lang,
    normalize_voice_lang,
)

_CHUNK_READ_BYTES = 4096


@dataclass(frozen=True)
class Qwen3VoiceRef:
    """克隆音色的参考素材（二选一：预提取 spk+rvq 或原始 wav）。"""

    name: str
    ref_text: str = ""
    spk_bytes: bytes = b""
    rvq_bytes: bytes = b""
    wav_bytes: bytes = b""

    def to_payload(self) -> dict[str, str]:
        """转换为 POST /v1/audio/voices 请求体。"""
        body: dict[str, str] = {"name": self.name}
        if self.ref_text:
            body["ref_text"] = self.ref_text
        if self.spk_bytes and self.rvq_bytes:
            body["spk_b64"] = base64.b64encode(self.spk_bytes).decode("ascii")
            body["rvq_b64"] = base64.b64encode(self.rvq_bytes).decode("ascii")
        elif self.wav_bytes:
            body["wav_b64"] = base64.b64encode(self.wav_bytes).decode("ascii")
        else:
            raise ValueError(f"音色 '{self.name}' 缺少参考特征（.spk/.rvq）或参考音频（.wav）")
        return body


def load_voice_ref(ref_dir: str, stem: str, name: str) -> Qwen3VoiceRef | None:
    """从目录加载单个参考音色素材；未配置目录时返回 None。"""
    ref_dir = ref_dir.strip()
    if not ref_dir:
        return None
    base = Path(ref_dir)
    if not base.is_dir():
        raise FileNotFoundError(f"参考音色目录不存在：{base}")

    prefix = stem.strip() or name.strip()
    if not prefix:
        raise ValueError("启用参考音色目录时必须指定音色名或参考文件前缀")

    txt_path = base / f"{prefix}.txt"
    ref_text = txt_path.read_text(encoding="utf-8").strip() if txt_path.is_file() else ""

    spk_path = base / f"{prefix}.spk"
    rvq_path = base / f"{prefix}.rvq"
    if spk_path.is_file() and rvq_path.is_file():
        return Qwen3VoiceRef(
            name=name,
            ref_text=ref_text,
            spk_bytes=spk_path.read_bytes(),
            rvq_bytes=rvq_path.read_bytes(),
        )

    wav_path = base / f"{prefix}.wav"
    if wav_path.is_file():
        return Qwen3VoiceRef(
            name=name,
            ref_text=ref_text,
            wav_bytes=wav_path.read_bytes(),
        )

    raise FileNotFoundError(
        f"未在 {base} 中找到参考音色文件：{prefix}.spk/{prefix}.rvq 或 {prefix}.wav"
    )


def load_voice_refs(
    ref_dir: str,
    *,
    default_voice: str = "",
    default_stem: str = "",
    voice_stems: dict[str, str] | None = None,
) -> dict[str, Qwen3VoiceRef]:
    """批量加载多个参考音色（用于克隆模式的多情绪音色切换）。"""
    ref_dir = ref_dir.strip()
    if not ref_dir:
        return {}
    refs: dict[str, Qwen3VoiceRef] = {}
    if voice_stems:
        for voice_name, stem in voice_stems.items():
            ref = load_voice_ref(ref_dir, stem, voice_name)
            if ref is not None:
                refs[voice_name] = ref
    if default_voice and default_voice not in refs:
        ref = load_voice_ref(ref_dir, default_stem, default_voice)
        if ref is not None:
            refs[default_voice] = ref
    return refs


class LeadingSilenceTrimmer:
    """流式句首静音裁切器（仅作用于每句最开头，句中停顿与呼吸完全保留）。

    按 10ms 切片检查峰值振幅：低于阈值视为纯静音并丢弃，但保留最近 20ms 作为起音缓冲，
    避免把轻辅音（如 s/sh/f/h）切掉；一旦出现有效人声或超过最大裁切时长，立即关闭裁切并直通剩余字节。
    """

    def __init__(
        self,
        *,
        sample_rate: int = 24000,
        threshold: int = 260,
        frame_ms: int = 10,
        pre_roll_ms: int = 20,
        max_trim_ms: int = 600,
    ):
        self._frame_bytes = max(2, int(sample_rate * frame_ms / 1000) * 2)
        self._pre_roll_frames = max(0, pre_roll_ms // frame_ms)
        self._max_trim_bytes = max(0, int(sample_rate * max_trim_ms / 1000) * 2)
        self._threshold = threshold
        self._active = True
        self._trimmed_bytes = 0
        self._pending = bytearray()
        self._pre_roll: deque[bytes] = deque(maxlen=self._pre_roll_frames)

    @property
    def trimmed_ms(self) -> float:
        """累计裁掉的句首静音毫秒数（便于观测效果）。"""
        # 24kHz s16le 为 48 字节/毫秒，这里直接按帧尺寸推导比例
        return self._trimmed_bytes

    def feed(self, pcm: bytes) -> bytes:
        """输入偶数字节的 16 位 PCM，返回裁切后应立刻播放的 PCM。"""
        if not pcm:
            return b""
        if not self._active:
            return pcm

        self._pending.extend(pcm)
        out = bytearray()
        while self._active and len(self._pending) >= self._frame_bytes:
            frame = bytes(self._pending[: self._frame_bytes])
            del self._pending[: self._frame_bytes]
            samples = np.frombuffer(frame, dtype="<i2")
            peak = int(np.max(np.abs(samples))) if samples.size else 0

            if peak >= self._threshold or self._trimmed_bytes >= self._max_trim_bytes:
                # 检测到起音或达到最大裁切上限：先吐出前置起音缓冲，再吐出当前帧与剩余缓冲
                for prev in self._pre_roll:
                    out.extend(prev)
                self._pre_roll.clear()
                out.extend(frame)
                if self._pending:
                    out.extend(self._pending)
                    self._pending.clear()
                self._active = False
                break

            if self._pre_roll_frames > 0:
                if len(self._pre_roll) == self._pre_roll_frames:
                    self._trimmed_bytes += len(self._pre_roll[0])
                self._pre_roll.append(frame)
            else:
                self._trimmed_bytes += len(frame)

        return bytes(out)

    def flush(self) -> bytes:
        """流结束时若整句极短或音量极轻从未触发门限，仍吐出保留的尾段避免静默吞字。"""
        if not self._active:
            return b""
        self._active = False
        out = bytearray()
        for prev in self._pre_roll:
            out.extend(prev)
        self._pre_roll.clear()
        if self._pending:
            out.extend(self._pending)
            self._pending.clear()
        return bytes(out)


class ShortSentenceMergingAggregator(SimpleTextAggregator):
    """合并过短句段（如“你好！”“哎呀！”），减少多轮预填充耗时与句间朗读停顿。"""

    def __init__(self, *, min_chars: int = 10, **kwargs):
        super().__init__(**kwargs)
        self._min_chars = max(0, min_chars)
        self._carry = ""

    @staticmethod
    def _effective_len(text: str) -> int:
        return sum(1 for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    async def aggregate(self, text: str) -> AsyncIterator[Aggregation]:
        async for agg in super().aggregate(text):
            combined = f"{self._carry}{agg.text}" if self._carry else agg.text
            if self._min_chars > 0 and self._effective_len(combined) < self._min_chars:
                self._carry = combined
                continue
            self._carry = ""
            yield Aggregation(text=combined, type=agg.type)

    async def flush(self) -> Aggregation | None:
        tail = await super().flush()
        parts = [p for p in (self._carry, tail.text if tail else "") if p]
        self._carry = ""
        if not parts:
            return None
        return Aggregation(
            text="".join(parts),
            type=tail.type if tail else TextType.SENTENCE,
        )

    async def handle_interruption(self):
        self._carry = ""
        await super().handle_interruption()

    async def reset(self):
        self._carry = ""
        await super().reset()


class Qwen3TTSClient:
    """进程内共享的 Qwen3-TTS 流式 HTTP 客户端（支持多情绪指令/克隆音色 + 句首静音裁切）。"""

    def __init__(
        self,
        *,
        base_url: str,
        voice: str = "",
        mode: str = "clone",
        stream_mode: str = "raw",
        sample_rate: int = 24000,
        seed: int = -1,
        instructions: str = "",
        voice_ref: Qwen3VoiceRef | None = None,
        voice_refs: dict[str, Qwen3VoiceRef] | None = None,
        emotion_voices: dict[str, str] | None = None,
        emotion_instructions: dict[str, str] | None = None,
        verify_ssl: bool = False,
        api_key: str = "",
        timeout_secs: float = 45.0,
        warmup: bool = True,
        trim_silence: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.mode = (mode or "clone").strip().lower()
        self.stream_mode = (stream_mode or "raw").strip().lower()
        self.voice = voice.strip()
        self.sample_rate = sample_rate
        self.seed = seed
        self.instructions = instructions.strip()
        self.warmup = warmup
        self.trim_silence = trim_silence

        refs: dict[str, Qwen3VoiceRef] = dict(voice_refs or {})
        if voice_ref is not None:
            refs[voice_ref.name] = voice_ref
        self.voice_refs = refs
        # 向后兼容单参考音色属性访问
        self.voice_ref = voice_ref or (refs.get(self.voice) if self.voice else None)

        self.emotion_voices: dict[str, str] = dict(emotion_voices or {})
        if emotion_instructions is not None:
            self.emotion_instructions = dict(emotion_instructions)
        elif self.mode == "voicedesign":
            self.emotion_instructions = dict(DEFAULT_EMOTION_INSTRUCTIONS)
        elif self.mode == "customvoice":
            self.emotion_instructions = dict(CUSTOMVOICE_EMOTION_INSTRUCTIONS)
        else:
            self.emotion_instructions = {}

        self._reg_lock = asyncio.Lock()

        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            verify=verify_ssl,
            timeout=httpx.Timeout(connect=5.0, read=timeout_secs, write=15.0, pool=5.0),
            trust_env=False,
        )

    def resolve_params(
        self,
        emotion: str | None,
        *,
        voice_override: str = "",
        language: str = "zh",
    ) -> tuple[str, str]:
        """根据当前模式、情绪、会话音色与目标语种解析 (voice, instructions)。"""
        emo = normalize_emotion(emotion)
        norm_lang = normalize_voice_lang(language)
        foreign_instruct = (
            MULTILINGUAL_EMOTION_INSTRUCTIONS.get(norm_lang, {}).get(emo)
            if norm_lang in ("en", "ja", "ko")
            else None
        )
        if self.mode == "voicedesign":
            # VoiceDesign 模型无内置说话人且无声纹编码器，voice 必须留空，仅传情绪指令
            instruct = (
                foreign_instruct
                or self.emotion_instructions.get(emo)
                or self.instructions
                or DEFAULT_EMOTION_INSTRUCTIONS[DEFAULT_EMOTION]
            )
            return "", instruct

        override = voice_override.strip()
        target_voice = override or self.emotion_voices.get(emo) or self.voice
        if foreign_instruct and self.mode in ("customvoice", "voicedesign"):
            target_instruct = foreign_instruct
        else:
            target_instruct = self.emotion_instructions.get(emo) or self.instructions
        return target_voice, target_instruct

    async def check_health(self) -> int:
        """探测合成服务健康状态并返回 HTTP 状态码（部分网关仅暴露 /v1/audio/speech）。"""
        resp = await self._client.get("/health")
        return resp.status_code

    async def list_voices(self) -> list[str]:
        """获取服务端当前可用的音色名列表（内置说话人 + 已注册克隆音色）。"""
        resp = await self._client.get("/v1/audio/voices")
        if resp.status_code != 200:
            return []
        data = resp.json()
        items = data.get("voices") if isinstance(data, dict) else []
        names: list[str] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("name"):
                    names.append(str(item["name"]))
                elif isinstance(item, str):
                    names.append(item)
        return names

    async def ensure_voice_registered(
        self,
        *,
        force: bool = False,
        voice_name: str | None = None,
    ) -> bool:
        """若配置了参考音色且服务端尚未注册，则自动上传注册（支持单个或全部）。"""
        if not self.voice_refs or self.mode == "voicedesign":
            return False
        targets = (
            [self.voice_refs[voice_name]]
            if voice_name and voice_name in self.voice_refs
            else list(self.voice_refs.values())
        )
        if not targets:
            return False

        registered_any = False
        async with self._reg_lock:
            existing = set() if force else set(await self.list_voices())
            for ref in targets:
                if not force and ref.name in existing:
                    continue
                resp = await self._client.post("/v1/audio/voices", json=ref.to_payload())
                if resp.status_code != 200:
                    raise RuntimeError(
                        f"注册音色 '{ref.name}' 失败（HTTP {resp.status_code}）：{resp.text[:200]}"
                    )
                logger.info(f"Qwen3-TTS 已注册克隆音色：{ref.name}")
                registered_any = True
        return registered_any

    async def prepare(self) -> None:
        """启动阶段执行健康探测、音色注册和一次短句预热；失败仅警告不阻塞启动。"""
        try:
            health_status = await self.check_health()
            if health_status == 200:
                if self.voice_refs and self.mode != "voicedesign":
                    await self.ensure_voice_registered()
                voices = await self.list_voices()
                default_voice, _ = self.resolve_params(DEFAULT_EMOTION)
                if self.mode != "voicedesign" and voices and default_voice and default_voice not in voices:
                    logger.warning(
                        f"Qwen3-TTS 目标音色 '{default_voice}' 不在服务端可用列表中：{voices}"
                    )
            elif health_status in (401, 404, 405):
                # 远程反向代理可能仅暴露 /v1/audio/speech，直接靠后续短句预热探活
                logger.info(
                    f"Qwen3-TTS 未开放 /health（HTTP {health_status}），改用短句预热探测接口连通性"
                )
            else:
                logger.warning(f"Qwen3-TTS 健康检查返回 HTTP {health_status}：{self.base_url}")
                return

            default_voice, _ = self.resolve_params(DEFAULT_EMOTION)
            if self.warmup:
                t0 = time.monotonic()
                first_at: float | None = None
                total_bytes = 0
                async for pcm, _ in self.stream_pcm("好。", emotion=DEFAULT_EMOTION):
                    if first_at is None:
                        first_at = time.monotonic() - t0
                    total_bytes += len(pcm)
                elapsed = time.monotonic() - t0
                logger.info(
                    f"Qwen3-TTS 已就绪并完成预热：{self.base_url}，模式={self.mode}/{self.stream_mode}，"
                    f"默认音色={default_voice or '(指令生成)'}，首包={first_at or 0:.2f}s，"
                    f"总耗时={elapsed:.2f}s，收到={total_bytes}B"
                )
            else:
                logger.info(
                    f"Qwen3-TTS 已就绪：{self.base_url}，模式={self.mode}/{self.stream_mode}，"
                    f"默认音色={default_voice or '(指令生成)'}"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Qwen3-TTS 启动预检失败（启动不中断，请确认服务已启动）：{exc}")

    def _build_speech_payload(
        self,
        text: str,
        emotion: str | None = None,
        *,
        voice_override: str = "",
        language: str = "zh",
    ) -> tuple[dict[str, object], str]:
        norm_lang = normalize_voice_lang(language)
        voice, instruct = self.resolve_params(
            emotion, voice_override=voice_override, language=norm_lang
        )
        payload: dict[str, object] = {
            "input": text,
            "voice": voice,
            "response_format": "pcm",
        }
        if norm_lang in ("en", "ja", "ko") and norm_lang in TTS_LANGUAGE_NAMES:
            payload["language"] = TTS_LANGUAGE_NAMES[norm_lang]
        if self.stream_mode == "audio":
            payload["stream"] = True
            payload["stream_format"] = "audio"
        elif self.stream_mode == "sse":
            payload["stream"] = True
            payload["stream_format"] = "sse"
        if self.seed >= 0:
            payload["seed"] = self.seed
        if instruct:
            payload["instructions"] = instruct
        return payload, voice

    @staticmethod
    async def _iter_response_pcm(resp: httpx.Response) -> AsyncGenerator[bytes, None]:
        """统一解码二进制裸流与 text/event-stream（SSE）音频事件流。"""
        content_type = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type:
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                b64 = event.get("audio") or event.get("delta") or ""
                if isinstance(b64, str) and b64:
                    yield base64.b64decode(b64)
            return

        async for chunk in resp.aiter_bytes(chunk_size=_CHUNK_READ_BYTES):
            if chunk:
                yield chunk

    async def stream_pcm(
        self,
        text: str,
        *,
        emotion: str | None = None,
        voice_override: str = "",
        language: str = "zh",
    ) -> AsyncGenerator[tuple[bytes, int], None]:
        """流式拉取 16 位单声道 PCM 音频，保证偶数字节对齐并可选裁切句首静音。"""
        payload, target_voice = self._build_speech_payload(
            text, emotion=emotion, voice_override=voice_override, language=language
        )
        can_re_register = bool(target_voice and target_voice in self.voice_refs and self.mode != "voicedesign")
        max_attempts = 2 if can_re_register else 1

        for attempt in range(max_attempts):
            got_raw_audio = False
            tail = b""
            trimmer: LeadingSilenceTrimmer | None = None

            async with self._client.stream("POST", "/v1/audio/speech", json=payload) as resp:
                if resp.status_code != 200:
                    detail = (await resp.aread()).decode("utf-8", errors="replace")[:200]
                    raise RuntimeError(f"Qwen3-TTS 返回 HTTP {resp.status_code}：{detail}")
                sr = int(resp.headers.get("x-sample-rate") or self.sample_rate)
                if self.trim_silence:
                    trimmer = LeadingSilenceTrimmer(sample_rate=sr)

                async for chunk in self._iter_response_pcm(resp):
                    data = tail + chunk
                    if len(data) % 2 == 1:
                        tail = data[-1:]
                        data = data[:-1]
                    else:
                        tail = b""
                    if not data:
                        continue
                    got_raw_audio = True
                    out = trimmer.feed(data) if trimmer is not None else data
                    if out:
                        yield out, sr

                if trimmer is not None:
                    leftover = trimmer.flush()
                    if leftover:
                        yield leftover, sr

            if got_raw_audio:
                return
            # qwentts.cpp 在流式模式下遇到未注册音色会返回 HTTP 200 且空体；
            # 若配置了本地参考音色（例如 tts-server 曾重启丢失内存音色），自动补注册后重试一次
            if attempt + 1 < max_attempts and can_re_register:
                logger.warning(f"Qwen3-TTS 返回空音频，尝试重新注册音色 '{target_voice}' 后重试")
                await self.ensure_voice_registered(force=True, voice_name=target_voice)
                continue
            raise RuntimeError(
                f"Qwen3-TTS 未返回音频数据，请检查模式 '{self.mode}' 及音色 '{target_voice}' 配置"
            )

    async def aclose(self) -> None:
        await self._client.aclose()


class Qwen3HttpTTSService(TTSService):
    """基于 Qwen3-TTS 流式接口的 Pipecat 语音合成服务（支持实时情绪切换与短句合并）。"""

    def __init__(
        self,
        *,
        client: Qwen3TTSClient,
        min_sentence_chars: int = 10,
        voice_override: str = "",
        language: str = "zh",
        **kwargs,
    ):
        self._client = client
        self._current_emotion = DEFAULT_EMOTION
        self._voice_override = voice_override.strip()
        self._current_language = normalize_voice_lang(language)
        super().__init__(
            sample_rate=client.sample_rate,
            push_start_frame=True,
            push_stop_frames=True,
            # 去掉排版符号，避免把星号或井号念出来
            text_filters=[MarkdownTextFilter()],
            **kwargs,
        )
        if min_sentence_chars > 0:
            self._text_aggregator = ShortSentenceMergingAggregator(
                min_chars=min_sentence_chars,
                aggregation_type=self._text_aggregation_mode,
                language=self._text_aggregator.language,
            )

    def can_generate_metrics(self) -> bool:
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, SetLanguageSystemFrame):
            self._current_language = normalize_voice_lang(frame.language)
            logger.info(f"合成引擎会话语种切换为：{self._current_language}")
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, TurnLanguageFrame):
            self._current_language = normalize_voice_lang(frame.language)
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, EmotionUpdateFrame):
            self._current_emotion = normalize_emotion(frame.emotion)
            logger.debug(f"合成情绪切换为：{self._current_emotion}")
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, InputTransportMessageFrame):
            msg = frame.message if isinstance(frame.message, dict) else {}
            if msg.get("type") == "set_voice":
                self._voice_override = str(msg.get("voice") or "").strip()
                active_voice = self._voice_override or self._client.voice or "默认"
                logger.info(f"运行期热切换合成音色：{active_voice}")
                await self.push_frame(
                    OutputTransportMessageUrgentFrame(
                        message={"type": "voice_changed", "voice": active_voice}
                    ),
                    direction,
                )
                return
        if isinstance(frame, InterruptionFrame):
            self._current_emotion = DEFAULT_EMOTION
        await super().process_frame(frame, direction)

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        """按句流式合成并推送 16 位 PCM 音频帧。"""
        text = text.strip()
        if not text:
            return

        emotion = self._current_emotion
        base_lang = "zh" if self._current_language == "auto" else self._current_language
        # 逐句按实际输出文字脚本校验语种（如含假名必走日语、含谚文必走韩语、纯英文必走英语），防止跨语种声字错位
        eff_lang = detect_text_lang(text, fallback=base_lang)
        await self.start_tts_usage_metrics(text)
        try:
            async for pcm, sr in self._client.stream_pcm(
                text,
                emotion=emotion,
                voice_override=self._voice_override,
                language=eff_lang,
            ):
                await self.stop_ttfb_metrics()
                yield TTSAudioRawFrame(
                    audio=pcm,
                    sample_rate=sr,
                    num_channels=1,
                    context_id=context_id,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Qwen3-TTS 合成失败")
            yield ErrorFrame(error=f"语音合成失败：{exc}")
        finally:
            await self.stop_ttfb_metrics()
