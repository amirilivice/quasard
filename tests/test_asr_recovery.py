"""Validate the ASR result before allowing it to reach voice dispatch."""
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from alice_server.asr import Recognizer
from alice_server.config import AsrCfg
from alice_server.uniproxy import UniproxySession
import tests.test_voice_intent as voice


class ParallelQuestionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rec = Recognizer(AsrCfg(engine="openai", quick_questions=True))
        self.rec._local_ready = True
        self.pcm = np.ones(32000, dtype=np.float32) * 0.1
        self.release = threading.Event()
        self.local_done = threading.Event()
        self.online_done = threading.Event()

        def slow_cloud(pcm):
            self.release.wait(3)
            self.online_done.set()
            return "Облачный ответ"

        def local(pcm):
            self.local_done.set()
            return self.text

        self.text = "Кто написал роман «Война и мир»?"
        self.rec._transcribe_local = Mock(side_effect=local)
        self.rec._transcribe_openai = Mock(side_effect=slow_cloud)

    async def asyncTearDown(self):
        self.release.set()

    async def test_short_question_can_finish_before_cloud_and_late_result_is_ignored(self):
        result = await asyncio.wait_for(self.rec.transcribe(self.pcm), 1)
        self.assertEqual(result, self.text)
        self.assertFalse(self.online_done.is_set())
        self.release.set()
        await asyncio.to_thread(self.online_done.wait, 1)
        self.assertEqual(self.rec.diagnostics()["last"]["backend"], "gigaam")
        self.rec._transcribe_local.assert_called_once()
        self.rec._transcribe_openai.assert_called_once()
        np.testing.assert_array_equal(self.rec._transcribe_local.call_args.args[0],
                                      self.rec._transcribe_openai.call_args.args[0])

    async def test_local_command_never_overrides_cloud(self):
        self.text = "Убери кухню"
        pending = asyncio.create_task(self.rec.transcribe(self.pcm))
        self.assertTrue(await asyncio.to_thread(self.local_done.wait, 1))
        await asyncio.sleep(.02)
        self.assertFalse(pending.done())
        self.release.set()
        self.assertEqual(await pending, "Облачный ответ")
        self.assertEqual(self.rec.last_decode["backend"], "openai")

    def test_only_plain_information_questions_are_eligible(self):
        from alice_server.asr import _quick_question
        for text in ("Почему лёд плавает?", "Какая столица Италии?", "Как работает двигатель?"):
            self.assertTrue(_quick_question(text), text)
        for text in ("Поставь таймер", "Включи фильм Дюна", "Почему не выключи свет",
                     "Как работает таймер", "Что такое дождь, потом убери пол", "Кто написал это и помой кухню",
                     "Что такое сон? Включи музыку!", "Почему ты не отвечаешь", "Кто написал «Стоп»"):
            self.assertFalse(_quick_question(text), text)

    async def test_cloud_failure_reuses_same_local_decode_and_cooldown(self):
        self.text = "Останови пылесос"
        self.rec._transcribe_openai.side_effect = TimeoutError
        self.assertEqual(await self.rec.transcribe(self.pcm), self.text)
        self.assertGreater(self.rec.diagnostics()["cooldown_s"], 0)
        self.rec._transcribe_local.assert_called_once()
        self.assertEqual(await self.rec.transcribe(self.pcm), self.text)
        self.rec._transcribe_openai.assert_called_once()
        self.assertEqual(self.rec._transcribe_local.call_count, 2)

    async def test_local_failure_keeps_cloud_and_cold_decoder_is_not_started(self):
        self.rec._transcribe_local.side_effect = RuntimeError
        self.release.set()
        self.assertEqual(await self.rec.transcribe(self.pcm), "Облачный ответ")
        self.rec._transcribe_local.reset_mock()
        self.rec._local_ready = False
        self.assertEqual(await self.rec.transcribe(self.pcm), "Облачный ответ")
        self.rec._local_ready = True
        self.assertEqual(await self.rec.transcribe(np.ones(8 * 16000)), "Облачный ответ")
        self.rec.cfg.quick_questions = False
        self.assertEqual(await self.rec.transcribe(self.pcm), "Облачный ответ")
        self.rec._transcribe_local.assert_not_called()

    async def test_voice_warmup_uses_only_synthetic_pcm_without_changing_diagnostics(self):
        from alice_server.assistant import Assistant
        self.rec.cfg.preload_local = True
        svc = SimpleNamespace(recognizer=self.rec, cfg=SimpleNamespace(asr=self.rec.cfg),
                              tts=SimpleNamespace(warm_local=AsyncMock(return_value=(self.pcm, 48000))))
        await Assistant._warm_voice(SimpleNamespace(svc=svc))
        self.rec._transcribe_openai.assert_not_called()
        self.rec._transcribe_local.assert_called_once()
        self.assertEqual(self.rec._transcribe_local.call_args.args[0].size, self.pcm[::3].size)
        self.assertIsNone(self.rec.last_decode)


class CloudTranscriptTests(unittest.TestCase):
    def recognizer(self, cloud, local="Включи Форсаж"):
        rec = Recognizer(AsrCfg(engine="openai", language="ru-RU"))
        rec._transcribe_openai = Mock(return_value=cloud)
        rec._transcribe_local = Mock(return_value=local)
        return rec

    def test_bad_output_has_one_retry_without_disabling_cloud(self):
        for invalid in ("और सर्च", "", "...", "Спасибо за просмотр.", "سریع و خشن"):
            with self.subTest(invalid=invalid):
                rec = self.recognizer(invalid)
                self.assertEqual(rec.transcribe_sync(np.zeros(16000)), "Включи Форсаж")
                rec._transcribe_openai.assert_called_once()
                rec._transcribe_local.assert_called_once()
                self.assertEqual(rec._cloud_down_until, 0)

    def test_russian_english_titles_and_short_choices_are_kept(self):
        for text in ("Включи озвучку Red Head Sound", "Fast and Furious", "2", "Субтитры английские"):
            with self.subTest(text=text):
                rec = self.recognizer(text)
                self.assertEqual(rec.transcribe_sync(np.zeros(16000)), text)
                rec._transcribe_local.assert_not_called()

    def test_bad_reserve_cannot_pass_through_to_voice_dispatch(self):
        rec = self.recognizer("और सर्च", "और सर्च")
        self.assertEqual(rec.transcribe_sync(np.zeros(16000)), "")
        rec._transcribe_local.assert_called_once()

    def test_non_speech_markers_do_not_become_a_chat_turn(self):
        for marker in ("[тишина]", "Вас не слышно.", "[no speech]", "Речь не обнаружена"):
            rec = self.recognizer(marker, "[шум]")
            self.assertEqual(rec.transcribe_sync(np.zeros(16000)), "")
            rec._transcribe_local.assert_called_once()
        for text in ("Запиши заметку вас не слышно", "Включи песню Тишина", "Тишина"):
            self.assertEqual(self.recognizer(text).transcribe_sync(np.zeros(16000)), text)

    def test_language_gate_follows_configuration(self):
        rec = self.recognizer("नमस्ते")
        rec.cfg.language = "hi"
        self.assertEqual(rec.transcribe_sync(np.zeros(16000)), "नमस्ते")
        rec._transcribe_local.assert_not_called()


class VoiceAsrRecoveryTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def request(speech=True):
        return SimpleNamespace(ref="ref", request_id="req", sequence_number=1, partial_no=0,
            stream_id=2, wake_ack=False, spotter_validation=False, decoder=SimpleNamespace(pcm=np.zeros(16000)),
            detector=SimpleNamespace(speech_started=speech, has_speech=lambda: False,
                                     speech_only=lambda pcm: pcm, duration_ms=1000))

    async def test_observed_foreign_transcript_does_not_reach_chat_and_recovers_film(self):
        fixture = voice.VoiceIntentTests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.f.tmp.cleanup)
        self.addAsyncCleanup(fixture.f.a.close)
        session = fixture.session
        session.send_json = AsyncMock()
        rec = CloudTranscriptTests().recognizer("और सर्च")
        session.svc.recognizer = rec
        with patch("alice_server.uniproxy._speaker_female", return_value=False):
            await session._process_voice(self.request(), "vad")
        self.assertEqual(fixture.played, ["fast2001"])
        self.assertEqual(fixture.model, [])
        self.assertIn("Включаю: Форсаж", fixture.f.said())

    async def check_idle(self, request, reason, transcript=""):
        session = UniproxySession.__new__(UniproxySession)
        session.device_id, session.session_id = "speaker", "dialog"
        session.send_json = AsyncMock()
        recognize = AsyncMock(return_value=transcript)
        session.svc = SimpleNamespace(recognizer=SimpleNamespace(transcribe=recognize))
        session._speak_sentences = AsyncMock()
        session._answer = AsyncMock()
        session._timer_offer = ("dialog", 123)
        await session._process_voice(request, reason)
        session._speak_sentences.assert_not_awaited()
        session._answer.assert_not_awaited()
        self.assertIsNone(session._timer_offer)
        frames = [c.args[0] for c in session.send_json.await_args_list]
        self.assertEqual(len(frames), 4 if request.spotter_validation else 3)
        result = frames[0]["directive"]["payload"]
        self.assertTrue(result["endOfUtt"])
        self.assertTrue(result["recognition"][0]["normalized"].strip())
        self.assertEqual(frames[1]["streamcontrol"]["streamId"], request.stream_id)
        self.assertEqual(frames[-1]["directive"]["header"]["name"], "VinsResponse")
        data = frames[-1]["directive"]["payload"]
        self.assertEqual(data["header"]["request_id"], request.request_id)
        self.assertEqual(data["response"]["directives"], [])
        self.assertNotIn("card", data["response"])
        self.assertFalse(data["voice_response"]["should_listen"])
        self.assertFalse(data["voice_response"]["has_voice_response"])
        self.assertNotIn("output_speech", data["voice_response"])
        return recognize

    async def test_unusable_transcript_never_reaches_a_command_or_retry_loop(self):
        for text in ("", "  ", "Алиса"):
            recognize = await self.check_idle(self.request(), "vad", text)
            recognize.assert_awaited_once()

    async def test_silence_is_terminal_with_or_without_a_wake(self):
        for reason in ("client_no_speech", "timeout", "vad", "client_close:1"):
            for activated in (False, True):
                req = self.request(speech=False)
                req.wake_ack = req.spotter_validation = activated
                recognize = await self.check_idle(req, reason)
                recognize.assert_not_awaited()
