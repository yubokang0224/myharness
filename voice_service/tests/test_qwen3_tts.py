"""Qwen3-TTS 流式合成、情绪标签解析、静音裁切与短句合并单元测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx
import numpy as np
from pipecat.frames.frames import ErrorFrame, TTSAudioRawFrame

from voice_service.emotion import (
    CUSTOMVOICE_EMOTION_INSTRUCTIONS,
    DEFAULT_EMOTION_INSTRUCTIONS,
    EmotionTagParser,
    EmotionUpdateFrame,
    parse_kv_mapping,
)
from voice_service.qwen3_tts import (
    LeadingSilenceTrimmer,
    Qwen3HttpTTSService,
    Qwen3TTSClient,
    Qwen3VoiceRef,
    ShortSentenceMergingAggregator,
    load_voice_ref,
)


class _ChunkedStream(httpx.AsyncByteStream):
    """按指定切片序列异步吐出字节，用于模拟网络奇数拆包。"""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class TestEmotionParser(unittest.TestCase):
    def test_streaming_tag_stripped_across_split_chunks(self):
        parser = EmotionTagParser()
        out_parts: list[str] = []
        emotions: list[str] = []
        for piece in ["[", "开", "心", "] ", "你好呀！", "今天状态不错。"]:
            emo, txt = parser.feed(piece)
            if emo:
                emotions.append(emo)
            if txt:
                out_parts.append(txt)
        _, tail = parser.flush()
        if tail:
            out_parts.append(tail)
        self.assertEqual(emotions, ["开心"])
        self.assertEqual("".join(out_parts), "你好呀！今天状态不错。")

    def test_fullwidth_and_inline_tags_removed(self):
        parser = EmotionTagParser()
        emo, txt = parser.feed("【抱歉】哎呀没查到，[认真]你可以稍后再试。")
        self.assertEqual(emo, "抱歉")
        self.assertEqual(txt, "哎呀没查到，你可以稍后再试。")

    def test_non_emotion_brackets_preserved(self):
        parser = EmotionTagParser()
        emo, txt = parser.feed("[12345]这是一条普通文本")
        self.assertIsNone(emo)
        self.assertEqual(txt, "[12345]这是一条普通文本")

    def test_parse_kv_mapping(self):
        m = parse_kv_mapping("日常:warm, 开心:happy；抱歉=gentle")
        self.assertEqual(m, {"日常": "warm", "开心": "happy", "抱歉": "gentle"})


class TestLeadingSilenceTrimmer(unittest.TestCase):
    def test_trims_leading_silence_and_keeps_pre_roll(self):
        sr = 24000
        # 300ms 静音 + 100ms 有效人声
        silence = np.zeros(int(sr * 0.3), dtype="<i2").tobytes()
        voice = np.full(int(sr * 0.1), 5000, dtype="<i2").tobytes()
        trimmer = LeadingSilenceTrimmer(
            sample_rate=sr, threshold=260, frame_ms=10, pre_roll_ms=20, max_trim_ms=600
        )
        out = trimmer.feed(silence + voice) + trimmer.flush()
        # 预期保留 20ms 起音缓冲 + 100ms 人声 = 120ms（即 5760 字节）
        expected_bytes = int(sr * 0.12) * 2
        self.assertEqual(len(out), expected_bytes)
        self.assertTrue(out.endswith(voice))

    def test_pure_silence_beyond_cap_is_released(self):
        sr = 24000
        silence = np.zeros(int(sr * 0.8), dtype="<i2").tobytes()
        trimmer = LeadingSilenceTrimmer(
            sample_rate=sr, threshold=260, frame_ms=10, pre_roll_ms=20, max_trim_ms=300
        )
        out = trimmer.feed(silence) + trimmer.flush()
        self.assertGreater(len(out), 0)
        self.assertLess(len(out), len(silence))


class TestShortSentenceMerging(unittest.TestCase):
    def test_merges_short_first_sentence_with_next(self):
        async def run():
            agg = ShortSentenceMergingAggregator(min_chars=10)
            emitted: list[str] = []
            async for item in agg.aggregate("你好！有什么可以帮你的吗？明天天气不错。"):
                emitted.append(item.text)
            tail = await agg.flush()
            if tail:
                emitted.append(tail.text)
            return emitted

        emitted = asyncio.run(run())
        self.assertEqual(emitted[0], "你好！有什么可以帮你的吗？")
        self.assertEqual("".join(emitted), "你好！有什么可以帮你的吗？明天天气不错。")


class TestLoadVoiceRef(unittest.TestCase):
    def test_load_spk_rvq_and_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a-warm.txt").write_text("参考文本内容\n", encoding="utf-8")
            (base / "a-warm.spk").write_bytes(b"\x01\x02\x03\x04")
            (base / "a-warm.rvq").write_bytes(b"\x05\x06")

            ref = load_voice_ref(str(base), "a-warm", "warm")
            self.assertIsNotNone(ref)
            assert ref is not None
            payload = ref.to_payload()
            self.assertEqual(payload["name"], "warm")
            self.assertEqual(payload["ref_text"], "参考文本内容")
            self.assertEqual(base64.b64decode(payload["spk_b64"]), b"\x01\x02\x03\x04")
            self.assertEqual(base64.b64decode(payload["rvq_b64"]), b"\x05\x06")

    def test_load_wav_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "xiaojin.wav").write_bytes(b"RIFFdemo")

            ref = load_voice_ref(str(base), "", "xiaojin")
            self.assertIsNotNone(ref)
            assert ref is not None
            payload = ref.to_payload()
            self.assertEqual(payload["name"], "xiaojin")
            self.assertEqual(base64.b64decode(payload["wav_b64"]), b"RIFFdemo")
            self.assertNotIn("ref_text", payload)


class TestQwen3TTSClient(unittest.TestCase):
    def _attach_mock(self, client: Qwen3TTSClient, handler) -> None:
        client._client = httpx.AsyncClient(
            base_url=client.base_url,
            transport=httpx.MockTransport(handler),
        )

    def test_prepare_registers_voice_and_warms_up(self):
        registered: list[str] = []
        speech_calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            if request.url.path == "/v1/audio/voices" and request.method == "GET":
                return httpx.Response(
                    200,
                    json={"voices": [{"name": n, "kind": "registered"} for n in registered]},
                )
            if request.url.path == "/v1/audio/voices" and request.method == "POST":
                body = json.loads(request.content)
                registered.append(body["name"])
                return httpx.Response(200, json={"name": body["name"], "status": "registered"})
            if request.url.path == "/v1/audio/speech":
                speech_calls.append(json.loads(request.content))
                return httpx.Response(200, content=b"\x10\x10\x20\x10")
            return httpx.Response(404)

        async def run():
            ref = Qwen3VoiceRef(
                name="warm",
                ref_text="你好",
                spk_bytes=b"\x01\x02\x03\x04",
                rvq_bytes=b"\x05\x06",
            )
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="warm",
                mode="clone",
                seed=42,
                voice_ref=ref,
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, handler)
            try:
                await client.prepare()
            finally:
                await client.aclose()

        asyncio.run(run())
        self.assertEqual(registered, ["warm"])
        self.assertEqual(len(speech_calls), 1)
        self.assertEqual(speech_calls[0]["voice"], "warm")
        self.assertEqual(speech_calls[0]["response_format"], "pcm")
        self.assertEqual(speech_calls[0]["seed"], 42)

    def test_voicedesign_routes_emotion_instructions_with_empty_voice(self):
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/audio/speech":
                captured.append(json.loads(request.content))
                return httpx.Response(200, content=b"\x00\x20\x00\x20")
            return httpx.Response(404)

        async def run():
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="should-be-ignored",
                mode="voicedesign",
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, handler)
            try:
                svc = Qwen3HttpTTSService(client=client)
                await svc.process_frame(EmotionUpdateFrame(emotion="开心"), None)
                _ = [f async for f in svc.run_tts("太好了！", "c1")]
                await svc.process_frame(EmotionUpdateFrame(emotion="抱歉"), None)
                _ = [f async for f in svc.run_tts("不好意思没查到。", "c2")]
            finally:
                await client.aclose()

        asyncio.run(run())
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["voice"], "")
        self.assertEqual(captured[0]["instructions"], DEFAULT_EMOTION_INSTRUCTIONS["开心"])
        self.assertEqual(captured[1]["voice"], "")
        self.assertEqual(captured[1]["instructions"], DEFAULT_EMOTION_INSTRUCTIONS["抱歉"])

    def test_clone_mode_routes_multiple_emotion_voices(self):
        captured: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/audio/speech":
                captured.append(json.loads(request.content)["voice"])
                return httpx.Response(200, content=b"\x00\x20\x00\x20")
            return httpx.Response(404)

        async def run():
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="warm",
                mode="clone",
                emotion_voices={"日常": "warm", "开心": "happy", "抱歉": "gentle"},
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, handler)
            try:
                _ = [c async for c in client.stream_pcm("嗨", emotion="开心")]
                _ = [c async for c in client.stream_pcm("抱歉", emotion="抱歉")]
                _ = [c async for c in client.stream_pcm("认真汇报", emotion="认真")]
            finally:
                await client.aclose()

        asyncio.run(run())
        self.assertEqual(captured, ["happy", "gentle", "warm"])

    def test_stream_pcm_aligns_odd_chunks_and_recovers_after_restart(self):
        attempts = {"speech": 0, "register": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/audio/voices" and request.method == "POST":
                attempts["register"] += 1
                return httpx.Response(200, json={"name": "warm", "status": "registered"})
            if request.url.path == "/v1/audio/speech":
                attempts["speech"] += 1
                if attempts["speech"] == 1:
                    return httpx.Response(200, stream=_ChunkedStream([]))
                return httpx.Response(
                    200,
                    headers={"x-sample-rate": "24000"},
                    stream=_ChunkedStream([b"\x01\x02\x03", b"\x04\x05", b"\x06"]),
                )
            return httpx.Response(404)

        async def run():
            ref = Qwen3VoiceRef(name="warm", wav_bytes=b"RIFFdemo")
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="warm",
                mode="clone",
                seed=42,
                voice_ref=ref,
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, handler)
            chunks: list[bytes] = []
            try:
                async for pcm, sr in client.stream_pcm("测试三号线伺服电机"):
                    self.assertEqual(sr, 24000)
                    self.assertEqual(len(pcm) % 2, 0)
                    chunks.append(pcm)
            finally:
                await client.aclose()
            return chunks

        chunks = asyncio.run(run())
        self.assertEqual(attempts["register"], 1)
        self.assertEqual(attempts["speech"], 2)
        self.assertEqual(b"".join(chunks), b"\x01\x02\x03\x04\x05\x06")

    def test_tts_service_yields_audio_and_error_frames(self):
        def ok_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_ChunkedStream([b"\x01\x10\x02\x10"]))

        def err_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="synthesis failed")

        async def run():
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="vivian",
                mode="customvoice",
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, ok_handler)
            svc = Qwen3HttpTTSService(client=client)
            ok_frames = [f async for f in svc.run_tts("你好", "ctx-1")]

            await client._client.aclose()
            self._attach_mock(client, err_handler)
            err_frames = [f async for f in svc.run_tts("你好", "ctx-2")]
            await client.aclose()
            return ok_frames, err_frames

        ok_frames, err_frames = asyncio.run(run())
        self.assertEqual(len(ok_frames), 1)
        self.assertIsInstance(ok_frames[0], TTSAudioRawFrame)
        assert isinstance(ok_frames[0], TTSAudioRawFrame)
        self.assertEqual(ok_frames[0].audio, b"\x01\x10\x02\x10")
        self.assertEqual(ok_frames[0].sample_rate, 24000)
        self.assertEqual(len(err_frames), 1)
        self.assertIsInstance(err_frames[0], ErrorFrame)

    def test_remote_customvoice_audio_stream_omits_seed_and_handles_404_health(self):
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(404, text="nginx 404")
            if request.url.path == "/v1/audio/speech":
                captured.append(json.loads(request.content))
                return httpx.Response(
                    200,
                    headers={"content-type": "audio/pcm"},
                    stream=_ChunkedStream([b"\x10\x10\x20\x10"]),
                )
            return httpx.Response(404)

        async def run():
            client = Qwen3TTSClient(
                base_url="http://remote-tts.test",
                voice="vivian",
                mode="customvoice",
                stream_mode="audio",
                seed=-1,
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, handler)
            try:
                await client.prepare()
                svc = Qwen3HttpTTSService(client=client, voice_override="serena")
                await svc.process_frame(EmotionUpdateFrame(emotion="开心"), None)
                _ = [f async for f in svc.run_tts("设备一切正常！", "c-remote")]
            finally:
                await client.aclose()

        asyncio.run(run())
        self.assertEqual(len(captured), 2)
        # 预热 + 正式请求都不带 seed，且带 stream=true + stream_format=audio
        for body in captured:
            self.assertNotIn("seed", body)
            self.assertIs(body["stream"], True)
            self.assertEqual(body["stream_format"], "audio")
        self.assertEqual(captured[0]["voice"], "vivian")
        self.assertEqual(captured[1]["voice"], "serena")
        self.assertEqual(captured[1]["instructions"], CUSTOMVOICE_EMOTION_INSTRUCTIONS["开心"])

    def test_sse_stream_decodes_base64_audio_chunks(self):
        pcm1 = b"\x01\x10\x02\x10"
        pcm2 = b"\x03\x10\x04\x10"
        sse_body = (
            "event: speech.audio.delta\n"
            f'data: {{"type":"speech.audio.delta","audio":"{base64.b64encode(pcm1).decode()}"}}\n\n'
            "event: speech.audio.delta\n"
            f'data: {{"type":"speech.audio.delta","audio":"{base64.b64encode(pcm2).decode()}"}}\n\n'
            'data: {"type":"speech.audio.done"}\n\n'
        ).encode("utf-8")

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                content=sse_body,
            )

        async def run():
            client = Qwen3TTSClient(
                base_url="http://remote-tts.test",
                voice="vivian",
                mode="customvoice",
                stream_mode="sse",
                trim_silence=False,
            )
            await client._client.aclose()
            self._attach_mock(client, handler)
            try:
                chunks = [pcm async for pcm, _ in client.stream_pcm("测试")]
            finally:
                await client.aclose()
            return b"".join(chunks)

        self.assertEqual(asyncio.run(run()), pcm1 + pcm2)


if __name__ == "__main__":
    unittest.main()
