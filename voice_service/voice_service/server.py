"""语音服务入口：FastAPI + WebSocket，每个连接一条 Pipecat 流水线。

流水线：
  浏览器麦克风 → 人声检测(Silero) → 轮次判断(静音超时/Smart Turn) → 语音识别(远程/本地)
  → OpenHarness 智能体(网关 SSE) → 按句流式合成(Qwen3-TTS / Kokoro) → 浏览器播放
用户在机器人说话时开口，Pipecat 会广播打断信号：停止合成、终止本轮智能体调用、
并通知前端清空播放队列。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.turns.user_stop.speech_timeout_user_turn_stop_strategy import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from voice_service.agent_bridge import OpenHarnessAgentService
from voice_service.config import VoiceConfig, load_config
from voice_service.hud_observer import VoiceHudObserver, VoicePermissionInterceptor
from voice_service.i18n_voice import SUPPORTED_VOICE_LANGS, normalize_voice_lang
from voice_service.serializer import BrowserVoiceSerializer

_STATIC = Path(__file__).resolve().parent.parent / "static"
_engines: dict[str, Any] = {}


@asynccontextmanager
async def lifespan(_: FastAPI):
    cfg = load_config()
    _engines["config"] = cfg
    # 识别引擎按需加载，所有会话共享
    if cfg.asr_engine == "remote":
        from voice_service.hotwords import load_hotwords
        from voice_service.remote_stt import RemoteAsrClient

        _, corrections = load_hotwords(cfg.hotwords_file)
        asr_client = RemoteAsrClient(
            base_url=cfg.remote_asr_base_url,
            lang=cfg.remote_asr_lang,
            verify_ssl=cfg.remote_asr_verify_ssl,
            api_key=cfg.remote_asr_api_key,
            timeout_secs=cfg.remote_asr_timeout_secs,
            corrections=corrections,
        )
        await asr_client.check_health()
        _engines["asr"] = asr_client
        # 若本地存在多语种 SenseVoice 模型，一并加载共享实例以支撑英/日/韩及自动语种识别
        if cfg.asr_model_dir and Path(cfg.asr_model_dir).is_dir():
            from voice_service.sherpa_stt import load_sense_voice

            try:
                _engines["asr_multilingual"] = await asyncio.to_thread(
                    load_sense_voice, cfg.asr_model_dir, "auto", cfg.asr_threads
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"加载本地多语种辅助识别模型失败（仅保留远程识别）：{exc}")
    elif cfg.asr_engine == "paraformer":
        from voice_service.paraformer_stt import ParaformerEngine, load_hotwords

        hotwords, corrections = load_hotwords(cfg.hotwords_file)
        _engines["asr"] = await asyncio.to_thread(
            ParaformerEngine, cfg.paraformer_model_dir, hotwords, "cpu", corrections
        )
    else:
        from voice_service.sherpa_stt import load_sense_voice

        _engines["asr"] = await asyncio.to_thread(
            load_sense_voice, cfg.asr_model_dir, cfg.asr_language, cfg.asr_threads
        )

    # 合成引擎按需加载，所有会话共享
    if cfg.tts_engine == "qwen3":
        from voice_service.emotion import parse_kv_mapping
        from voice_service.qwen3_tts import Qwen3TTSClient, load_voice_refs

        emotion_voices = parse_kv_mapping(cfg.qwen3_tts_emotion_voices)
        voice_stems = parse_kv_mapping(cfg.qwen3_tts_emotion_refs)
        voice_refs = (
            {}
            if cfg.qwen3_tts_mode == "voicedesign"
            else load_voice_refs(
                cfg.qwen3_tts_ref_dir,
                default_voice=cfg.qwen3_tts_voice,
                default_stem=cfg.qwen3_tts_ref_stem,
                voice_stems=voice_stems,
            )
        )
        tts_client = Qwen3TTSClient(
            base_url=cfg.qwen3_tts_base_url,
            voice=cfg.qwen3_tts_voice,
            mode=cfg.qwen3_tts_mode,
            stream_mode=cfg.qwen3_tts_stream_mode,
            sample_rate=cfg.qwen3_tts_sample_rate,
            seed=cfg.qwen3_tts_seed,
            instructions=cfg.qwen3_tts_instructions,
            voice_refs=voice_refs,
            emotion_voices=emotion_voices,
            verify_ssl=cfg.qwen3_tts_verify_ssl,
            api_key=cfg.qwen3_tts_api_key,
            timeout_secs=cfg.qwen3_tts_timeout_secs,
            warmup=cfg.qwen3_tts_warmup,
            trim_silence=cfg.qwen3_tts_trim_silence,
        )
        await tts_client.prepare()
        _engines["tts"] = tts_client
    elif cfg.tts_engine == "kokoro":
        from voice_service.sherpa_tts import load_kokoro

        _engines["tts"] = await asyncio.to_thread(load_kokoro, cfg.tts_model_dir, cfg.tts_threads)
    else:
        raise ValueError(f"不支持的语音合成引擎：{cfg.tts_engine}")

    logger.info(
        f"语音服务就绪，识别引擎={cfg.asr_engine}，合成引擎={cfg.tts_engine}，网关地址：{cfg.gateway_base_url}"
    )
    yield
    for key in ("asr", "tts"):
        eng = _engines.get(key)
        if hasattr(eng, "aclose"):
            await eng.aclose()
    _engines.clear()


app = FastAPI(title="HSJM 语音对话服务", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")


@app.get("/")
async def index():
    return FileResponse(_STATIC / "index.html")


@app.get("/health")
async def health():
    cfg: VoiceConfig | None = _engines.get("config")
    return JSONResponse(
        {
            "ok": "tts" in _engines,
            "asr_engine": cfg.asr_engine if cfg else None,
            "asr_url": cfg.remote_asr_base_url if cfg and cfg.asr_engine == "remote" else None,
            "tts_engine": cfg.tts_engine if cfg else None,
            "tts_mode": cfg.qwen3_tts_mode if cfg and cfg.tts_engine == "qwen3" else None,
            "tts_stream_mode": cfg.qwen3_tts_stream_mode if cfg and cfg.tts_engine == "qwen3" else None,
            "tts_url": cfg.qwen3_tts_base_url if cfg and cfg.tts_engine == "qwen3" else None,
            "tts_voice": (
                (cfg.qwen3_tts_voice or "(指令生成)")
                if cfg and cfg.tts_engine == "qwen3"
                else (str(cfg.tts_speaker_id) if cfg else None)
            ),
            "tts_trim_silence": cfg.qwen3_tts_trim_silence if cfg and cfg.tts_engine == "qwen3" else None,
            "supported_languages": list(SUPPORTED_VOICE_LANGS),
            "multilingual_asr_ready": ("asr_multilingual" in _engines) or (cfg.asr_engine == "sensevoice" if cfg else False),
            "default_agent": cfg.default_agent_name if cfg else "小明",
            "gateway": cfg.gateway_base_url if cfg else None,
        }
    )


class _LoginRequest(BaseModel):
    """测试页登录入参（原样转发至后端正式登录接口）。"""

    account: str
    password: str


@app.post("/auth/login")
async def auth_login(body: _LoginRequest):
    """转发账号密码到正式后端 /Auth/Login 获取访问令牌，避免浏览器跨域并省去手动复制。"""
    cfg: VoiceConfig | None = _engines.get("config")
    auth_base = (cfg.auth_base_url if cfg else "http://127.0.0.1:2415").rstrip("/")
    account = body.account.strip()
    if not account or not body.password:
        raise HTTPException(status_code=400, detail="请输入账号和密码")

    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(
                f"{auth_base}/Auth/Login",
                json={"account": account, "password": body.password},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"无法连接登录后端（{auth_base}）：{exc}") from exc

    try:
        data = resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"登录接口返回异常（HTTP {resp.status_code}）") from exc

    back = data.get("backResult") if isinstance(data, dict) else None
    token = ""
    if isinstance(back, dict) and back.get("token"):
        token = str(back["token"])
    elif isinstance(data, dict) and data.get("token"):
        token = str(data["token"])

    if resp.status_code >= 400 or not token:
        msg = (
            (data.get("msg") or data.get("message") or data.get("detail"))
            if isinstance(data, dict)
            else None
        ) or f"登录失败（HTTP {resp.status_code}）"
        raise HTTPException(status_code=401, detail=str(msg))

    return JSONResponse({"token": token, "account": account})


async def _ensure_session(cfg: VoiceConfig, token: str, session_id: str | None, agent_name: str | None) -> str:
    """复用已有会话，或在网关上新建一个语音会话。"""
    if session_id:
        return session_id
    # 必须显式指定 session 模式：网关默认是 log（接口调用日志），不保留多轮对话历史
    body: dict[str, Any] = {"title": "语音对话", "persist_mode": "session"}
    if agent_name:
        body["agent_name"] = agent_name
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
        resp = await client.post(
            f"{cfg.gateway_base_url.rstrip('/')}/sessions",
            json=body,
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"创建会话失败（{resp.status_code}）：{resp.text[:200]}")
    return str(resp.json()["id"])


@app.websocket("/voice/ws")
async def voice_ws(websocket: WebSocket):
    await websocket.accept()
    cfg: VoiceConfig = _engines["config"]
    tts_engine = _engines["tts"]

    # 第一条消息必须是 start，携带令牌和会话信息（不放在 URL 里，避免令牌进入访问日志）
    try:
        start = await asyncio.wait_for(websocket.receive_json(), timeout=15.0)
        if not isinstance(start, dict) or start.get("type") != "start":
            raise ValueError("第一条消息必须是 start")
        token = str(start.get("token") or "")
        requested_voice = str(start.get("voice") or "").strip()
        requested_lang = normalize_voice_lang(str(start.get("language") or "zh"))
        requested_agent = str(start.get("agent_name") or "").strip() or cfg.default_agent_name
        session_id = await _ensure_session(cfg, token, start.get("session_id"), requested_agent)
    except WebSocketDisconnect:
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"语音会话初始化失败：{exc}")
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close()
        return

    await websocket.send_json(
        {
            "type": "ready",
            "session_id": session_id,
            "agent_name": requested_agent,
            "sample_rate": tts_engine.sample_rate,
            "language": requested_lang,
        }
    )
    logger.info(f"语音会话开始：{session_id}（数字员工={requested_agent}，语种={requested_lang}）")

    transport = FastAPIWebsocketTransport(
        websocket,
        FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=BrowserVoiceSerializer(audio_in_sample_rate=cfg.audio_in_sample_rate),
        ),
    )
    if cfg.asr_engine == "remote":
        from voice_service.remote_stt import RemoteHttpSTTService

        stt = RemoteHttpSTTService(
            client=_engines["asr"],
            language=requested_lang,
            multilingual_recognizer=_engines.get("asr_multilingual"),
        )
    elif cfg.asr_engine == "paraformer":
        from voice_service.paraformer_stt import ParaformerSTTService

        stt = ParaformerSTTService(engine=_engines["asr"])
    else:
        from voice_service.sherpa_stt import SherpaSenseVoiceSTTService

        stt = SherpaSenseVoiceSTTService(recognizer=_engines["asr"], language=requested_lang)
    context = LLMContext()
    agent = OpenHarnessAgentService(
        gateway_base_url=cfg.gateway_base_url,
        token=token,
        session_id=session_id,
        agent_name=requested_agent,
        language=requested_lang,
        llm_context=context,
    )
    if cfg.tts_engine == "qwen3":
        from voice_service.qwen3_tts import Qwen3HttpTTSService

        tts = Qwen3HttpTTSService(
            client=tts_engine,
            min_sentence_chars=cfg.qwen3_tts_min_sentence_chars,
            voice_override=requested_voice,
            language=requested_lang,
        )
    else:
        from voice_service.sherpa_tts import SherpaKokoroTTSService

        tts = SherpaKokoroTTSService(engine=tts_engine, speaker_id=cfg.tts_speaker_id, speed=cfg.tts_speed)

    turn_strategies = None
    if cfg.turn_mode == "timeout":
        # 中文口语句中停顿多，语义模型容易把半句话判成说完；改用“识别结果后静音超时”判定
        turn_strategies = UserTurnStrategies(
            stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=cfg.turn_timeout_secs)]
        )
    aggregators = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=turn_strategies,
            empty_user_turn=None,
            vad_analyzer=SileroVADAnalyzer(
                params=VADParams(
                    confidence=cfg.vad_confidence,
                    start_secs=cfg.vad_start_secs,
                    stop_secs=cfg.vad_stop_secs,
                )
            ),
        ),
    )

    perm_interceptor = VoicePermissionInterceptor(agent=agent)
    hud_observer = VoiceHudObserver()
    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            perm_interceptor,
            aggregators.user(),
            agent,
            tts,
            hud_observer,
            transport.output(),
            aggregators.assistant(),
        ]
    )
    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=cfg.audio_in_sample_rate,
            audio_out_sample_rate=tts_engine.sample_rate,
            enable_metrics=True,
        ),
        idle_timeout_secs=600,
    )

    @transport.event_handler("on_client_disconnected")
    async def _on_disconnected(_transport, _client):
        logger.info(f"语音会话结束：{session_id}")
        await task.cancel()

    await PipelineRunner(handle_sigint=False).run(task)


def main() -> None:
    cfg = load_config()
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
