"""Qwen3-TTS 与 Kokoro 合成对比：首包延迟、实时率，并保存样例音频。"""

import base64
import glob
import io
import os
import sys
import time
import wave

import httpx
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

ART = sys.argv[1]
VOICE_DIR = r"C:\Users\yuchen\Documents\chongwu\speech-to-speech\demo\assets\voices\cloned"
BASE = "http://127.0.0.1:8890"
TEXTS = [
    "好的，我查一下知识库。",
    "三号线伺服电机报警，最常见的原因有三个：接线松动、机械卡死，还有参数被误改。",
]


def save_wav(path, pcm: bytes, sr: int):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)


c = httpx.Client(base_url=BASE, timeout=120, trust_env=False)
print("health:", c.get("/health").status_code)
for stem, name in [("a-warm-reference", "warm"), ("b-cyber-reference", "cyber")]:
    body = {
        "name": name,
        "ref_text": open(f"{VOICE_DIR}/{stem}.txt", encoding="utf-8").read().strip(),
        "spk_b64": base64.b64encode(open(f"{VOICE_DIR}/{stem}.spk", "rb").read()).decode(),
        "rvq_b64": base64.b64encode(open(f"{VOICE_DIR}/{stem}.rvq", "rb").read()).decode(),
    }
    r = c.post("/v1/audio/voices", json=body)
    print("注册音色", name, r.status_code, r.text[:80])

for voice in ["warm", "cyber"]:
    for i, text in enumerate(TEXTS):
        t0 = time.time()
        first = None
        buf = bytearray()
        with c.stream("POST", "/v1/audio/speech", json={"input": text, "voice": voice, "response_format": "pcm", "seed": 42}) as r:
            sr = int(r.headers.get("x-sample-rate") or 24000)
            for chunk in r.iter_bytes():
                if chunk and first is None:
                    first = time.time() - t0
                buf.extend(chunk)
        total = time.time() - t0
        dur = len(buf) / 2 / sr
        save_wav(f"{ART}/qwen3tts_{voice}_{i}.wav", bytes(buf), sr)
        print(f"Qwen3-TTS[{voice}] 句{i}: 首包 {first:.2f}s 总耗时 {total:.2f}s 音频 {dur:.1f}s 实时率 {total/dur:.2f} 采样率 {sr}")

from voice_service.sherpa_tts import load_kokoro  # noqa: E402

eng = load_kokoro(glob.glob("models/kokoro-multi-lang*")[0], 6)
for i, text in enumerate(TEXTS):
    t0 = time.time()
    first = []
    a = eng.tts.generate(text, sid=50, speed=1.05, callback=lambda s, p: (first.append(time.time() - t0) if not first else None) or 1)
    total = time.time() - t0
    dur = len(a.samples) / a.sample_rate
    pcm = (np.clip(np.array(a.samples), -1, 1) * 32767).astype(np.int16).tobytes()
    save_wav(f"{ART}/kokoro_{i}.wav", pcm, a.sample_rate)
    print(f"Kokoro 句{i}: 首包 {first[0]:.2f}s 总耗时 {total:.2f}s 音频 {dur:.1f}s 实时率 {total/dur:.2f}")
