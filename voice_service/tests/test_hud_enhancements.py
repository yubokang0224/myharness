"""全息界面后端增强单元测试：音频级情绪对齐、链路耗时遥测、高优授权穿透与声控审批拦截。"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock

import httpx
from pipecat.frames.frames import (
    Frame,
    InputTransportMessageFrame,
    MetricsFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
    SystemFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    UserStartedSpeakingFrame,
)
from pipecat.metrics.metrics import ProcessingMetricsData, TTFBMetricsData
from pipecat.processors.frame_processor import FrameDirection

from voice_service.agent_bridge import _classify_tool
from voice_service.chart_parser import VoiceChartStreamSplitter, parse_chart_json
from voice_service.emotion import EmotionUpdateFrame
from voice_service.hud_observer import (
    ClientApproveFrame,
    ManualInterruptSystemFrame,
    SetLanguageSystemFrame,
    TurnLanguageFrame,
    VoiceHudObserver,
    VoicePermissionInterceptor,
    match_voice_approval,
)
from voice_service.i18n_voice import (
    detect_text_lang,
    get_tool_narration,
    normalize_voice_lang,
    resolve_turn_lang,
)
from voice_service.qwen3_tts import Qwen3HttpTTSService, Qwen3TTSClient
from voice_service.serializer import BrowserVoiceSerializer


class TestHudEnhancements(unittest.TestCase):
    def test_hud_observer_emits_emotion_sync_right_before_audio(self):
        emitted: list[Frame] = []
        observer = VoiceHudObserver()

        async def capture(frame: Frame, _direction: FrameDirection = FrameDirection.DOWNSTREAM):
            emitted.append(frame)

        observer.push_frame = capture  # type: ignore[method-assign]

        async def run():
            await observer.process_frame(EmotionUpdateFrame(emotion="开心"), FrameDirection.DOWNSTREAM)
            sync_before = [f for f in emitted if isinstance(f, OutputTransportMessageFrame)]
            self.assertEqual(len(sync_before), 0)

            audio1 = TTSAudioRawFrame(audio=b"\x01\x02", sample_rate=24000, num_channels=1)
            audio2 = TTSAudioRawFrame(audio=b"\x03\x04", sample_rate=24000, num_channels=1)
            await observer.process_frame(audio1, FrameDirection.DOWNSTREAM)
            await observer.process_frame(audio2, FrameDirection.DOWNSTREAM)

        asyncio.run(run())
        self.assertIsInstance(emitted[1], OutputTransportMessageFrame)
        assert isinstance(emitted[1], OutputTransportMessageFrame)
        self.assertEqual(emitted[1].message, {"type": "emotion_sync", "emotion": "开心"})
        self.assertEqual(len([f for f in emitted if isinstance(f, OutputTransportMessageFrame)]), 1)

    def test_hud_observer_extracts_asr_llm_tts_telemetry_and_vad(self):
        urgent: list[dict] = []
        observer = VoiceHudObserver()

        async def capture(frame: Frame, _direction: FrameDirection = FrameDirection.DOWNSTREAM):
            if isinstance(frame, OutputTransportMessageUrgentFrame):
                urgent.append(frame.message)

        observer.push_frame = capture  # type: ignore[method-assign]

        async def run():
            await observer.process_frame(UserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
            mf = MetricsFrame(
                data=[
                    ProcessingMetricsData(processor="RemoteHttpSTTService#0", value=0.184),
                    TTFBMetricsData(processor="OpenHarnessAgentService#0", value=0.312),
                    TTFBMetricsData(processor="Qwen3HttpTTSService#0", value=0.236),
                ]
            )
            await observer.process_frame(mf, FrameDirection.DOWNSTREAM)

        asyncio.run(run())
        self.assertEqual(
            urgent,
            [
                {"type": "vad", "speaking": True},
                {"type": "telemetry", "stage": "asr", "ms": 184},
                {"type": "telemetry", "stage": "llm", "ms": 312},
                {"type": "telemetry", "stage": "tts", "ms": 236},
            ],
        )

    def test_serializer_elevates_approve_and_manual_interrupt_to_system_frames(self):
        ser = BrowserVoiceSerializer(audio_in_sample_rate=16000)

        async def run():
            f_int = await ser.deserialize(json.dumps({"type": "manual_interrupt"}))
            f_app = await ser.deserialize(
                json.dumps({"type": "approve", "request_id": "req-9", "approved": True})
            )
            f_txt = await ser.deserialize(json.dumps({"type": "text_input", "text": "查一下常州天气"}))
            return f_int, f_app, f_txt

        f_int, f_app, f_txt = asyncio.run(run())
        self.assertIsInstance(f_int, ManualInterruptSystemFrame)
        self.assertIsInstance(f_int, SystemFrame)
        self.assertIsInstance(f_app, ClientApproveFrame)
        self.assertIsInstance(f_app, SystemFrame)
        assert isinstance(f_app, ClientApproveFrame)
        self.assertEqual(f_app.request_id, "req-9")
        self.assertTrue(f_app.approved)
        self.assertIsInstance(f_txt, InputTransportMessageFrame)

    def test_voice_permission_matching_and_interceptor(self):
        self.assertIs(match_voice_approval("嗯，确认操作！"), True)
        self.assertIs(match_voice_approval("同意执行"), True)
        self.assertIs(match_voice_approval("可以"), True)
        self.assertIs(match_voice_approval("算了取消吧"), False)
        self.assertIs(match_voice_approval("不要执行"), False)
        self.assertIsNone(match_voice_approval("别查那个了帮我查一下电气装配标准有哪些要求"))

        fake_agent = AsyncMock()
        fake_agent.pending_permission_id = "perm-123"
        interceptor = VoicePermissionInterceptor(agent=fake_agent)
        downstream: list[Frame] = []

        async def capture(frame: Frame, _direction: FrameDirection = FrameDirection.DOWNSTREAM):
            downstream.append(frame)

        interceptor.push_frame = capture  # type: ignore[method-assign]

        async def run():
            # 1. 口头确认：应直接触发审批并消费识别帧
            await interceptor.process_frame(
                TranscriptionFrame("嗯确认操作", "u1", "2026-11-28T00:00:00Z"),
                FrameDirection.DOWNSTREAM,
            )
            self.assertEqual(len(downstream), 0)
            fake_agent.resolve_pending_permission.assert_awaited_once_with(
                approved=True, source="voice", spoken_text="嗯确认操作"
            )

            # 2. 长句换话题：应先取消挂起旧轮次，再放行新识别帧
            await interceptor.process_frame(
                TranscriptionFrame("帮我查一下三号线伺服电机常见报警代码", "u1", "2026-11-28T00:00:01Z"),
                FrameDirection.DOWNSTREAM,
            )
            fake_agent.cancel_pending_permission_turn.assert_awaited_once()
            self.assertEqual(len(downstream), 1)

        asyncio.run(run())

    def test_hot_swap_voice_override_at_runtime(self):
        captured_voices: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/audio/speech":
                captured_voices.append(json.loads(request.content)["voice"])
                return httpx.Response(200, content=b"\x10\x00\x10\x00")
            return httpx.Response(404)

        async def run():
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="vivian",
                mode="customvoice",
                trim_silence=False,
            )
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                base_url="http://tts.test",
                transport=httpx.MockTransport(handler),
            )
            try:
                svc = Qwen3HttpTTSService(client=client)
                _ = [f async for f in svc.run_tts("第一句默认音色", "c1")]
                await svc.process_frame(
                    InputTransportMessageFrame(message={"type": "set_voice", "voice": "uncle_fu"}),
                    FrameDirection.DOWNSTREAM,
                )
                _ = [f async for f in svc.run_tts("第二句切换为沉稳男声", "c2")]
            finally:
                await client.aclose()

        asyncio.run(run())
        self.assertEqual(captured_voices, ["vivian", "uncle_fu"])

    def test_tool_classification_labels(self):
        self.assertEqual(_classify_tool("kb_search"), ("kb", "企业知识库检索"))
        self.assertEqual(_classify_tool("production_issue_query"), ("issue", "生产现场异常库"))
        self.assertEqual(_classify_tool("ask_agent_electrical"), ("expert", "多专家协同会诊"))

    def test_multilingual_voice_approval_and_serializer(self):
        # 英语、日语、韩语、中文唤醒口头确认与拒绝
        self.assertIs(match_voice_approval("小明，确认"), True)
        self.assertIs(match_voice_approval("Yes, confirm please."), True)
        self.assertIs(match_voice_approval("Cancel that."), False)
        self.assertIs(match_voice_approval("はい、確認します"), True)
        self.assertIs(match_voice_approval("キャンセルしてください"), False)
        self.assertIs(match_voice_approval("네, 확인합니다"), True)
        self.assertIs(match_voice_approval("아니요 취소할게요"), False)
        # 外语长句换话题不应误判为审批词
        self.assertIsNone(
            match_voice_approval("Please check the electrical wiring rules in our enterprise knowledge base right now.")
        )

        ser = BrowserVoiceSerializer(audio_in_sample_rate=16000)
        frame = asyncio.run(ser.deserialize(json.dumps({"type": "set_language", "language": "ja-JP"})))
        self.assertIsInstance(frame, SetLanguageSystemFrame)
        self.assertIsInstance(frame, SystemFrame)
        assert isinstance(frame, SetLanguageSystemFrame)
        self.assertEqual(frame.language, "ja")

    def test_multilingual_detection_and_tts_payload(self):
        self.assertEqual(normalize_voice_lang("<|ko|>"), "ko")
        self.assertEqual(detect_text_lang("今日の常州の天気はどうですか？"), "ja")
        self.assertEqual(detect_text_lang("오늘 창저우 날씨는 어때요?"), "ko")
        self.assertEqual(detect_text_lang("How is the weather today?"), "en")
        self.assertEqual(resolve_turn_lang("auto", "What is the wiring standard?", "<|en|>"), "en")
        self.assertTrue(len(get_tool_narration("kb_search", "ja")) > 0)
        self.assertTrue(len(get_tool_narration("kb_search", "ko")) > 0)

        captured_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/audio/speech":
                captured_payloads.append(json.loads(request.content))
                return httpx.Response(200, content=b"\x10\x00\x10\x00")
            return httpx.Response(404)

        async def run():
            client = Qwen3TTSClient(
                base_url="http://tts.test",
                voice="vivian",
                mode="customvoice",
                trim_silence=False,
            )
            await client._client.aclose()
            client._client = httpx.AsyncClient(
                base_url="http://tts.test",
                transport=httpx.MockTransport(handler),
            )
            try:
                svc = Qwen3HttpTTSService(client=client, language="zh")
                _ = [f async for f in svc.run_tts("默认中文句子", "c1")]
                await svc.process_frame(TurnLanguageFrame(language="ja"), FrameDirection.DOWNSTREAM)
                _ = [f async for f in svc.run_tts("こんにちは、シャオミンです。", "c2")]
                await svc.process_frame(SetLanguageSystemFrame(language="ko"), FrameDirection.DOWNSTREAM)
                _ = [f async for f in svc.run_tts("안녕하세요, 샤오밍입니다.", "c3")]
            finally:
                await client.aclose()

        asyncio.run(run())
        self.assertNotIn("language", captured_payloads[0])
        self.assertEqual(captured_payloads[1]["language"], "Japanese")
        self.assertIn("日本語", captured_payloads[1]["instructions"])
        self.assertEqual(captured_payloads[2]["language"], "Korean")
        self.assertIn("한국어", captured_payloads[2]["instructions"])

    def test_mes_route_classification_and_chart_stream_splitter(self):
        # 1. 验证制造系统虚拟路由精准映射到六大业务子脑
        self.assertEqual(
            _classify_tool("internal_api_request", {"path": "/mes-api/StandardMaterial/GetListPaged"}),
            ("supply", "物料采购与发票模块"),
        )
        self.assertEqual(
            _classify_tool("internal_api_request", {"path": "/mes-api/QualityInspectionRecord/GetListPaged"}),
            ("mfg", "制造工单与质检模块"),
        )

        # 2. 验证流式图表剥离器：跨分片反引号拦截、口语透传、JSON 静音剥离与尾逗号容错
        splitter = VoiceChartStreamSplitter()
        chunks = [
            "我已经查好各模块条数啦，标准物料最多有十万四千多条，图表放在对话框里供你查看。\n`",
            "``ech",
            'arts\n{"title":{"text":"核心模块数据量对比"},"xAxis":{"type":"category","data":["标准物料","质检记录"]},',
            '"yAxis":{"type":"value"},"series":[{"name":"条数","type":"bar","data":[104677,2012],}]}\n``',
            "`\n还需要看哪一项明细可以直接告诉我。",
        ]
        spoken_out: list[str] = []
        charts_out = []
        for ck in chunks:
            sp, chs = splitter.feed(ck)
            if sp:
                spoken_out.append(sp)
            charts_out.extend(chs)
        tail_sp, tail_chs = splitter.flush()
        if tail_sp:
            spoken_out.append(tail_sp)
        charts_out.extend(tail_chs)

        full_spoken = "".join(spoken_out)
        self.assertNotIn("```", full_spoken)
        self.assertNotIn("xAxis", full_spoken)
        self.assertIn("我已经查好各模块条数啦", full_spoken)
        self.assertIn("还需要看哪一项明细可以直接告诉我。", full_spoken)
        self.assertEqual(len(charts_out), 1)
        self.assertEqual(charts_out[0].title, "核心模块数据量对比")
        self.assertEqual(charts_out[0].chart_type, "bar")
        self.assertEqual(charts_out[0].option["series"][0]["data"], [104677, 2012])

        # 3. 验证流末尾漏写闭合反引号时的 flush 容错提取
        splitter2 = VoiceChartStreamSplitter()
        sp1, ch1 = splitter2.feed('好的，占比图如下。\n```echarts\n{"title":{"text":"占比"},"series":[{"type":"pie","data":[{"name":"合格","value":98}]}]}')
        sp2, ch2 = splitter2.flush()
        self.assertEqual((sp1 + sp2).strip(), "好的，占比图如下。")
        self.assertEqual(len(ch1), 0)
        self.assertEqual(len(ch2), 1)
        self.assertEqual(ch2[0].chart_type, "pie")
        self.assertIsNone(parse_chart_json("not json at all"))


if __name__ == "__main__":
    unittest.main()
