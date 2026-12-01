"""语音服务配置：全部通过环境变量覆盖，便于在不同环境部署。"""

from __future__ import annotations

import glob
import os
from dataclasses import dataclass, field
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_MODELS = _ROOT / "models"


def _first_dir(pattern: str) -> str:
    """在模型目录中按通配符查找第一个匹配的子目录，找不到时返回空串。"""
    hits = sorted(glob.glob(str(_MODELS / pattern)))
    return hits[0] if hits else ""


def _env(name: str, default: str) -> str:
    value = os.getenv(name, "").strip()
    return value or default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class VoiceConfig:
    """语音服务运行参数。"""

    # 智能体网关地址（含 /agent/api/v1 前缀）
    gateway_base_url: str = field(
        default_factory=lambda: _env("VOICE_GATEWAY_BASE_URL", "http://localhost:2416/agent/api/v1")
    )
    # 后端鉴权服务地址（用于测试页转发正式 /Auth/Login 登录请求）
    auth_base_url: str = field(
        default_factory=lambda: _env("VOICE_AUTH_BASE_URL", "http://127.0.0.1:2415")
    )
    # 神经语音台默认绑定的数字员工名称（客户端未显式指定时自动接入小明）
    default_agent_name: str = field(
        default_factory=lambda: _env("VOICE_DEFAULT_AGENT", "小明")
    )
    # 语音服务监听地址
    host: str = field(default_factory=lambda: _env("VOICE_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("VOICE_PORT", "2417")))

    # 语音识别引擎：remote = 远程服务器 ASR（默认，最快、免本地加载大模型）；
    #               paraformer = 本地 SeACo-Paraformer large（支持热词）；
    #               sensevoice = 本地 SenseVoice（轻量、无需 PyTorch）
    asr_engine: str = field(default_factory=lambda: _env("VOICE_ASR_ENGINE", "remote"))
    remote_asr_base_url: str = field(
        default_factory=lambda: _env("VOICE_ASR_BASE_URL", "https://58.216.139.134:27517")
    )
    remote_asr_lang: str = field(default_factory=lambda: _env("VOICE_ASR_LANG", "zh-CN"))
    # 默认关闭证书校验以兼容当前自签 HTTPS 证书；正式证书上线后可设为 true
    remote_asr_verify_ssl: bool = field(
        default_factory=lambda: _env_bool("VOICE_ASR_VERIFY_SSL", False)
    )
    remote_asr_api_key: str = field(default_factory=lambda: os.getenv("VOICE_ASR_API_KEY", "").strip())
    remote_asr_timeout_secs: float = field(
        default_factory=lambda: float(_env("VOICE_ASR_TIMEOUT_SECS", "15.0"))
    )
    paraformer_model_dir: str = field(
        default_factory=lambda: _env("VOICE_PARAFORMER_MODEL_DIR", _first_dir("seaco-paraformer*"))
    )
    hotwords_file: str = field(
        default_factory=lambda: _env("VOICE_HOTWORDS_FILE", str(_ROOT / "hotwords.txt"))
    )

    # 语音识别：sherpa-onnx SenseVoice 模型目录
    asr_model_dir: str = field(
        default_factory=lambda: _env("VOICE_ASR_MODEL_DIR", _first_dir("sherpa-onnx-sense-voice*"))
    )
    asr_language: str = field(default_factory=lambda: _env("VOICE_ASR_LANGUAGE", "zh"))
    asr_threads: int = field(default_factory=lambda: int(_env("VOICE_ASR_THREADS", "4")))

    # 语音合成引擎：qwen3 = HTTP 流式 Qwen3-TTS（默认连远程推理服务器，也可切本地）；
    #               kokoro = 本地 sherpa-onnx Kokoro（纯离线备选）
    tts_engine: str = field(default_factory=lambda: _env("VOICE_TTS_ENGINE", "qwen3"))
    qwen3_tts_base_url: str = field(
        default_factory=lambda: _env("VOICE_TTS_BASE_URL", "http://58.216.139.134:27517")
    )
    # Qwen3-TTS 模型模式：
    #   customvoice = 固定内置说话人 + 逐句情感指令（远程 GPU 服务器默认，音色稳且有情感）
    #   voicedesign = 1.7B 情感/风格指令模式（按情绪动态传入 instructions，无需 voice）
    #   clone       = 0.6B/1.7B Base 克隆模式（支持多情绪参考音色切换）
    qwen3_tts_mode: str = field(default_factory=lambda: _env("VOICE_TTS_MODE", "customvoice"))
    qwen3_tts_voice: str = field(default_factory=lambda: _env("VOICE_TTS_VOICE", "vivian"))
    # 流式传输模式：
    #   audio = 传 stream=true + stream_format=audio（远程服务器首包 ~40ms 原生裸流，默认）
    #   sse   = 传 stream=true + stream_format=sse（OpenAI 音频 SSE 事件流）
    #   raw   = 不传 stream 字段（兼容本地 qwentts.cpp 的默认流式 pcm）
    qwen3_tts_stream_mode: str = field(
        default_factory=lambda: _env("VOICE_TTS_STREAM_MODE", "audio")
    )
    qwen3_tts_sample_rate: int = field(
        default_factory=lambda: int(_env("VOICE_TTS_SAMPLE_RATE", "24000"))
    )
    # 采样种子：远程严格模式不接受 seed，默认 -1（不发送）；本地 qwentts.cpp 可设为 42
    qwen3_tts_seed: int = field(default_factory=lambda: int(_env("VOICE_TTS_SEED", "-1")))
    qwen3_tts_instructions: str = field(
        default_factory=lambda: os.getenv("VOICE_TTS_INSTRUCTIONS", "").strip()
    )
    # 多情绪音色映射（clone / customvoice 模式生效），例如：日常:warm,开心:happy,抱歉:gentle,认真:serious
    qwen3_tts_emotion_voices: str = field(
        default_factory=lambda: os.getenv("VOICE_TTS_EMOTION_VOICES", "").strip()
    )
    # 克隆模式多音色参考文件映射，例如：warm:a-warm-reference,happy:d-taiwan-reference
    qwen3_tts_emotion_refs: str = field(
        default_factory=lambda: os.getenv("VOICE_TTS_EMOTION_REFS", "").strip()
    )
    # 可选：克隆音色参考目录与默认文件前缀（自动上传注册 .spk/.rvq/.txt 或 .wav/.txt）
    qwen3_tts_ref_dir: str = field(
        default_factory=lambda: os.getenv("VOICE_TTS_REF_DIR", "").strip()
    )
    qwen3_tts_ref_stem: str = field(
        default_factory=lambda: os.getenv("VOICE_TTS_REF_STEM", "").strip()
    )
    qwen3_tts_verify_ssl: bool = field(
        default_factory=lambda: _env_bool("VOICE_TTS_VERIFY_SSL", False)
    )
    qwen3_tts_api_key: str = field(default_factory=lambda: os.getenv("VOICE_TTS_API_KEY", "").strip())
    qwen3_tts_timeout_secs: float = field(
        default_factory=lambda: float(_env("VOICE_TTS_TIMEOUT_SECS", "45.0"))
    )
    # 启动时预热一句以提前建立缓存，消除首轮对话冷启动延迟
    qwen3_tts_warmup: bool = field(default_factory=lambda: _env_bool("VOICE_TTS_WARMUP", True))
    # 裁切每句话开头的纯静音（减少句间停顿、消除朗读感）
    qwen3_tts_trim_silence: bool = field(
        default_factory=lambda: _env_bool("VOICE_TTS_TRIM_SILENCE", True)
    )
    # 短句合并阈值：少于该字数的短句自动拼到下一句一起合成（0 表示关闭）
    qwen3_tts_min_sentence_chars: int = field(
        default_factory=lambda: int(_env("VOICE_TTS_MIN_SENTENCE_CHARS", "10"))
    )

    # 本地备选语音合成：sherpa-onnx Kokoro 多语种模型目录
    tts_model_dir: str = field(
        default_factory=lambda: _env("VOICE_TTS_MODEL_DIR", _first_dir("kokoro-multi-lang*"))
    )
    tts_speaker_id: int = field(default_factory=lambda: int(_env("VOICE_TTS_SPEAKER_ID", "50")))
    tts_speed: float = field(default_factory=lambda: float(_env("VOICE_TTS_SPEED", "1.05")))
    tts_threads: int = field(default_factory=lambda: int(_env("VOICE_TTS_THREADS", "6")))

    # 人声检测：开口多久算开始说话、静音多久切出一个语音段
    vad_start_secs: float = field(default_factory=lambda: float(_env("VOICE_VAD_START_SECS", "0.25")))
    vad_stop_secs: float = field(default_factory=lambda: float(_env("VOICE_VAD_STOP_SECS", "0.5")))
    vad_confidence: float = field(default_factory=lambda: float(_env("VOICE_VAD_CONFIDENCE", "0.7")))

    # 轮次判断：timeout = 静音超时（中文更稳）；smart = Smart Turn v3 语义模型（英文效果好）
    turn_mode: str = field(default_factory=lambda: _env("VOICE_TURN_MODE", "timeout"))
    # timeout 模式下，最后一段识别结果之后再静音多久判定说完
    turn_timeout_secs: float = field(default_factory=lambda: float(_env("VOICE_TURN_TIMEOUT_SECS", "0.8")))

    # 上行音频采样率（浏览器端会重采样到该值）
    audio_in_sample_rate: int = 16000


def load_config() -> VoiceConfig:
    """读取配置。"""
    return VoiceConfig()
