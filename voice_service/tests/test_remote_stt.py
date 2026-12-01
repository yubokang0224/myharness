"""远程 ASR 适配器与热词同音替换单元测试。"""

from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from voice_service.hotwords import apply_corrections, load_hotwords
from voice_service.remote_stt import RemoteAsrClient, RemoteHttpSTTService


def _make_wav(duration_ms: int = 200) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * duration_ms / 1000))
    return buf.getvalue()


class TestHotwords(unittest.TestCase):
    def test_load_and_apply_corrections(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "hw.txt"
            p.write_text(
                "# 注释\n设备点检\n家具=>夹具\n四伏电机=>伺服电机\n",
                encoding="utf-8",
            )
            words, corrections = load_hotwords(str(p))
            self.assertEqual(words, ["设备点检", "夹具", "伺服电机"])
            self.assertEqual(corrections, {"家具": "夹具", "四伏电机": "伺服电机"})
            fixed = apply_corrections("三号线四伏电机和二号家具异常", corrections)
            self.assertEqual(fixed, "三号线伺服电机和二号夹具异常")


class TestRemoteAsr(unittest.TestCase):
    def test_transcribe_applies_corrections_and_sends_wav(self):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["content_type"] = request.headers.get("content-type")
            captured["auth"] = request.headers.get("authorization")
            captured["size"] = len(request.content)
            return httpx.Response(
                200,
                json={"ok": True, "text": "三号线四伏电机报警", "hallucinationFiltered": False},
            )

        async def run():
            client = RemoteAsrClient(
                base_url="https://asr.example.test",
                lang="zh-CN",
                api_key="tok-1",
                corrections={"四伏电机": "伺服电机"},
            )
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                base_url="https://asr.example.test",
                headers={"Authorization": "Bearer tok-1"},
                transport=httpx.MockTransport(handler),
            )
            try:
                return await client.transcribe_wav(_make_wav())
            finally:
                await client.aclose()

        text = asyncio.run(run())
        self.assertEqual(text, "三号线伺服电机报警")
        self.assertEqual(captured["url"], "https://asr.example.test/api/asr/transcribe?lang=zh-CN")
        self.assertEqual(captured["content_type"], "audio/wav")
        self.assertEqual(captured["auth"], "Bearer tok-1")
        self.assertGreater(captured["size"], 44)

    def test_hallucination_filtered_returns_empty(self):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "text": "谢谢观看", "hallucinationFiltered": True})

        async def run():
            client = RemoteAsrClient(base_url="https://asr.example.test")
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                base_url="https://asr.example.test",
                transport=httpx.MockTransport(handler),
            )
            try:
                return await client.transcribe_wav(_make_wav())
            finally:
                await client.aclose()

        self.assertEqual(asyncio.run(run()), "")

    def test_stt_service_wants_wav_at_16k(self):
        fake = AsyncMock(spec=RemoteAsrClient)
        fake.lang = "zh-CN"
        stt = RemoteHttpSTTService(client=fake)
        self.assertTrue(stt.wants_wav_segments)
        self.assertEqual(stt.segment_sample_rate, 16000)


if __name__ == "__main__":
    unittest.main()
