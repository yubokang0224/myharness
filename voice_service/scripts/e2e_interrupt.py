"""语音链路自动联调：模拟用户“说话”，验证识别 → 智能体 → 合成 → 打断 全流程。

步骤：
1. 用本地 TTS 合成两句“用户语音”；
2. 实时推送第一句，等待机器人开始播报；
3. 机器人说到一半时推送第二句（插话），检查：
   - 服务端下发 interrupt 消息；
   - 网关收到 abort（带正确的 run_id）；
   - 第二句被识别并开始新一轮回答。
输出各环节耗时。

用法：先启动 mock_gateway.py 和语音服务，再运行 python scripts/e2e_interrupt.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import numpy as np
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from voice_service.config import load_config  # noqa: E402
from voice_service.sherpa_tts import load_kokoro  # noqa: E402

VOICE_WS = "ws://127.0.0.1:2417/voice/ws"
MOCK = "http://127.0.0.1:2499"
CHUNK = 320  # 20ms @ 16kHz
BURST_GAP = 0.4  # 语音包间隔超过该值视为新一段播报


def synth_16k(engine, text: str, sid: int = 45) -> np.ndarray:
    audio = engine.tts.generate(text, sid=sid, speed=1.0)
    samples = np.array(audio.samples, dtype=np.float32)
    # 24k → 16k 线性插值重采样
    n_out = int(len(samples) * 16000 / audio.sample_rate)
    resampled = np.interp(np.linspace(0, len(samples) - 1, n_out), np.arange(len(samples)), samples)
    return (np.clip(resampled, -1, 1) * 32767).astype(np.int16)


async def stream_pcm(ws, pcm: np.ndarray):
    """按实时速度推送音频（每 20ms 一块）。"""
    for i in range(0, len(pcm), CHUNK):
        await ws.send(pcm[i:i + CHUNK].tobytes())
        await asyncio.sleep(0.02)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(16000 * seconds), dtype=np.int16)


async def main():
    cfg = load_config()
    engine = load_kokoro(cfg.tts_model_dir, cfg.tts_threads)
    # 真实网关模式：通过环境变量提供令牌、助手名和问题；未提供时使用模拟网关默认值
    token = os.getenv("E2E_TOKEN", "")
    agent_name = os.getenv("E2E_AGENT") or None
    utter1 = synth_16k(engine, os.getenv("E2E_Q1", "三号线今天的产量是多少？"))
    utter2 = synth_16k(engine, os.getenv("E2E_Q2", "等一下，我想问五号线。"))
    wait_secs = float(os.getenv("E2E_WAIT_SECS", "60"))
    reply_texts: list[str] = []

    t0 = time.time()
    events: list[tuple[float, str, object]] = []
    bursts: list[float] = []  # 每段播报的起始时间
    last_audio = [0.0]
    audio_secs = [0.0]

    def now() -> float:
        return time.time() - t0

    def log(kind: str, data: object = None):
        events.append((now(), kind, data))
        print(f"[{now():6.2f}s] {kind} {data if data is not None else ''}", flush=True)

    async with websockets.connect(VOICE_WS, max_size=None) as ws:
        await ws.send(json.dumps({"type": "start", "token": token, "agent_name": agent_name, "session_id": None}))

        async def reader():
            async for msg in ws:
                if isinstance(msg, bytes):
                    t = now()
                    audio_secs[0] += len(msg) / 2 / 24000
                    if t - last_audio[0] > BURST_GAP:
                        bursts.append(t)
                        log("机器人开始播报")
                    last_audio[0] = t
                    continue
                payload = json.loads(msg)
                if payload.get("type") == "assistant_delta":
                    if not reply_texts:
                        reply_texts.append("")
                    reply_texts[-1] += payload.get("text", "")
                    continue
                if payload.get("type") == "user_text":
                    reply_texts.append("")
                log(payload.get("type"), {k: v for k, v in payload.items() if k != "type"} or None)

        reader_task = asyncio.create_task(reader())
        await asyncio.sleep(1.0)

        await stream_pcm(ws, silence(0.5))
        log("用户开始说第一句")
        await stream_pcm(ws, utter1)
        speech_end_1 = now()
        log("用户第一句说完")

        # 推静音，直到机器人开始念正文超过 1.5 秒（工具播报不算）
        while not (reply_texts and reply_texts[-1].strip() and bursts and now() - bursts[-1] > 1.5 and now() - last_audio[0] < 0.3):
            await stream_pcm(ws, silence(0.1))
            if now() - speech_end_1 > wait_secs:
                log("超时：机器人没有开口")
                break

        insert_ts = now()
        log("用户插话（第二句）")
        await stream_pcm(ws, utter2)
        speech_end_2 = now()
        log("用户第二句说完")
        deadline = time.time() + wait_secs
        while time.time() < deadline and not (bursts and bursts[-1] > speech_end_2):
            await stream_pcm(ws, silence(0.1))
        # 再听 8 秒，收集第二轮回答文本
        await stream_pcm(ws, silence(8.0))
        reader_task.cancel()

    try:
        calls = httpx.get(f"{MOCK}/calls", timeout=2).json()
        mock_mode = True
    except httpx.HTTPError:
        calls, mock_mode = [], False
    messages = [c for c in calls if c["kind"] == "message"]
    aborts = [c for c in calls if c["kind"] == "abort"]
    user_texts = [e for e in events if e[1] == "user_text"]
    interrupt_after_insert = next((e[0] for e in events if e[1] == "interrupt" and e[0] >= insert_ts), None)
    first_turn_audio = next((b for b in bursts if b > speech_end_1), None)
    last_user_text = user_texts[-1][0] if user_texts else None
    final_audio = next((b for b in bursts if last_user_text and b > last_user_text), None)

    print(f"\n================ 联调结果（{'模拟网关' if mock_mode else '真实网关'}） ================")
    checks = {
        "第一句被识别为完整的一轮（未被切碎）": len([e for e in user_texts if e[0] < insert_ts]) == 1,
        "机器人第一轮开口": first_turn_audio is not None,
        "第一轮有正文回答（不只是工具播报）": bool(reply_texts) and bool(reply_texts[0].strip()),
        "插话时下发 interrupt": interrupt_after_insert is not None,
        "插话内容被识别并发起新一轮": len(user_texts) >= 2,
        "机器人对插话内容开口回答": final_audio is not None,
        "没有错误消息": not any(e[1] == "error" for e in events),
    }
    if mock_mode:
        checks["请求带 voice_mode=True"] = bool(messages) and messages[0].get("voice_mode") is True
        checks["网关收到 abort 且 run_id 匹配"] = (
            bool(aborts) and bool(messages) and aborts[0]["run_id"] == messages[0]["run_id"]
        )
    for name, ok in checks.items():
        print(f"{'通过' if ok else '失败'}  {name}")
    for m in messages:
        print(f"  发给智能体的内容：{m['content']!r}")
    for i, text in enumerate(t for t in reply_texts if t.strip()):
        print(f"  机器人回答 {i + 1}：{text.strip()[:300]}")
    if user_texts:
        print(f"用户第一句说完 → 识别出文本：{user_texts[0][0] - speech_end_1:.2f}s（人声检测 + 轮次判断 + 识别）")
    if first_turn_audio and user_texts:
        print(f"识别出文本 → 机器人开口：{first_turn_audio - user_texts[0][0]:.2f}s（工具播报 + 合成首包）")
    if interrupt_after_insert is not None:
        print(f"用户开口插话 → 机器人停下：{interrupt_after_insert - insert_ts:.2f}s")
    if final_audio and last_user_text:
        print(f"最后一轮：识别出文本 → 机器人开口：{final_audio - last_user_text:.2f}s")
    print(f"共收到语音 {audio_secs[0]:.1f}s")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    asyncio.run(main())
