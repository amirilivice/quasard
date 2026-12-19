"""One final decision even when a short question is decoded during the end pause."""
import asyncio
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from alice_server.asr import EndpointDetector, Recognizer, _quick_question
from alice_server.audio import frame_stream
from alice_server.config import Config
from alice_server.uniproxy import (
    REASON_CANCEL, STREAM_CLOSE, STREAM_SPOTTER_END, UniproxySession, VoiceRequest,
)


class Decoder:
    def __init__(self):
        self.pcm = np.empty(0, dtype=np.float32)

    def feed(self, data):
        chunk = np.frombuffer(data, dtype=np.float32)
        self.pcm = np.concatenate((self.pcm, chunk))
        return chunk


class QuestionPreviewTests(IsolatedAsyncioTestCase):
    def setUp(self):
        session = self.session = UniproxySession.__new__(UniproxySession)
        session.cfg = Config()
        cfg = session.cfg.asr
        cfg.engine, cfg.quick_questions, cfg.preview_questions = "openai", True, True
        cfg.vad_silence_ms = 1000
        self.rec = Recognizer(cfg)
        self.rec._local_ready = True
        self.rec._transcribe_local = Mock(return_value="Почему птицы летают?")
        self.rec._transcribe_openai = Mock(return_value="Полная запись")
        session.svc = SimpleNamespace(recognizer=self.rec)
        session.session_id = session.device_id = "test"
        session._tasks = set()
        session._answer = AsyncMock()
        session.send_json = AsyncMock()
        with patch("alice_server.asr._get_silero", return_value=None):
            detector = EndpointDetector(cfg)
        self.req = VoiceRequest("ref", 1, "id", 1, False, Decoder(), detector)
        session._voice = {1: self.req}

    async def feed(self, frames, amplitude=0.):
        data = np.full(frames * 512, amplitude, dtype=np.float32)
        await self.session._on_binary(frame_stream(1, data.tobytes()))

    async def pause(self):
        await self.feed(25, .1)
        await self.feed(9)
        self.assertIsNone(self.req.preview)
        await self.feed(1)
        self.assertFalse(self.req.finalized)

    async def finish(self):
        await self.feed(21)
        self.assertTrue(self.req.finalized)
        await self.session._current

    async def test_no_response_or_cloud_before_normal_end(self):
        await self.pause()
        await self.req.preview.task
        self.assertIsNone(self.rec.last_decode)
        self.session._answer.assert_not_awaited()
        self.session.send_json.assert_not_awaited()
        await self.finish()
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Почему птицы летают?")
        self.rec._transcribe_openai.assert_not_called()
        self.rec._transcribe_local.assert_called_once()
        self.assertTrue(self.rec.last_decode["prepared"])
        self.assertNotIn("reply_ms", self.rec.last_decode)
        self.assertEqual(self.rec.last_decode["quiet_ms"], 992)

    async def test_continuation_in_final_packet_replaces_complete_draft(self):
        await self.pause()
        await self.req.preview.task
        extra = np.r_[np.full(5 * 512, .1), np.zeros(31 * 512)].astype(np.float32)
        await self.session._on_binary(frame_stream(1, extra.tobytes()))
        await self.session._current
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Полная запись")
        self.assertNotIn("prepared", self.rec.last_decode)

    async def test_short_correction_and_second_pause(self):
        await self.pause()
        await self.req.preview.task
        self.rec._transcribe_local.return_value = "Сколько сейчас времени?"
        self.rec._cloud_down_until = time.monotonic() + 60
        await self.feed(1, .1)
        self.assertIsNone(self.req.preview)
        await self.feed(10)
        self.assertIsNone(self.req.preview)
        await self.finish()
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Сколько сейчас времени?")
        self.assertEqual(self.rec._transcribe_local.call_count, 2)

    async def test_quiet_hint_invalidates_draft(self):
        await self.pause()
        await self.req.preview.task
        detector = self.req.detector
        detector._quiet = SimpleNamespace(hints=[False] * 34 + [True])
        self.session._prepare_question(self.req)
        self.assertIsNone(self.req.preview)

    async def test_cancel_during_pause(self):
        await self.pause()
        task = self.req.preview.task
        await self.session._on_stream_control({"streamId": 1, "action": STREAM_CLOSE, "reason": REASON_CANCEL})
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.session._answer.assert_not_awaited()
        self.assertIsNone(self.req.preview)
        self.assertIsNone(self.rec.last_decode)

    async def test_spotter_buffer_cannot_be_used(self):
        await self.pause()
        await self.req.preview.task
        await self.session._on_stream_control({"streamId": 1, "action": STREAM_SPOTTER_END})
        self.assertIsNone(self.req.preview)
        self.assertIsNone(self.req.detector.pause_marker())
        self.session._answer.assert_not_awaited()

    async def test_client_close_requires_final_decode(self):
        await self.pause()
        await self.req.preview.task
        self.rec._transcribe_local.return_value = "Команда"
        await self.session._on_stream_control({"streamId": 1, "action": STREAM_CLOSE, "reason": 99})
        await self.session._current
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Полная запись")

    async def test_command_must_use_full_recording(self):
        self.rec._transcribe_local.return_value = "Включи телевизор"
        await self.pause()
        size = self.req.preview.pcm.size
        self.assertEqual(await self.req.preview.task, "")
        await self.finish()
        self.assertGreater(self.rec._transcribe_openai.call_args.args[0].size, size)
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Полная запись")

    async def test_pending_question_loses_race_to_good_cloud_text(self):
        async def late():
            await asyncio.Event().wait()

        task = asyncio.create_task(late())
        pcm = np.full(24000, .1, np.float32)
        self.assertEqual(await self.rec.transcribe(pcm, prepared=task), "Полная запись")
        self.assertTrue(task.cancelled())
        self.rec._transcribe_local.assert_not_called()
        self.assertEqual(self.rec.last_decode["backend"], "openai")

    async def test_cloud_failure_during_pending_command_gets_final_local_audio(self):
        released = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def pending_command():
            await released.wait()
            return ""

        def failed_cloud(pcm):
            loop.call_soon_threadsafe(released.set)
            raise TimeoutError

        self.rec._transcribe_openai.side_effect = failed_cloud
        self.rec._transcribe_local.return_value = "Выключи телевизор"
        pcm = np.full(24000, .1, np.float32)
        task = asyncio.create_task(pending_command())
        text = await asyncio.wait_for(self.rec.transcribe(pcm, prepared=task), 2)
        self.assertEqual(text, "Выключи телевизор")
        self.rec._transcribe_local.assert_called_once()
        np.testing.assert_array_equal(self.rec._transcribe_local.call_args.args[0], self.rec._normalize(pcm))
        self.assertNotIn("prepared", self.rec.last_decode)

    async def test_back_to_back_voices_share_no_timing(self):
        await self.pause()
        await self.req.preview.task

        async def new_voice(*args):
            last = self.rec.last_decode
            self.rec._result(time.monotonic(), "openai", "Другая запись")
            self.assertIsNot(self.rec.last_decode, last)
            self.assertIs(self.session._voice_timing.stats, last)

        self.session._answer = new_voice
        await self.finish()
        self.assertNotIn("quiet_ms", self.rec.last_decode)
        self.assertIsNone(self.session._voice_timing)

    async def test_changed_audio_prefix_requires_new_decode(self):
        await self.pause()
        await self.req.preview.task
        self.req.decoder.pcm[0] = .2
        self.rec._transcribe_local.return_value = "Новый текст"
        self.rec._cloud_down_until = time.monotonic() + 60
        await self.finish()
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Новый текст")

    async def test_no_preview_with_playback_or_interruption(self):
        self.session._note_player_state({"PlayerState": "Playing"})
        await self.pause()
        self.assertIsNone(self.req.preview)
        self.session._note_player_state({"PlayerState": "Stopped"})
        self.req.interrupted = True
        await self.feed(1)
        self.assertIsNone(self.req.preview)
        self.req.interrupted = False
        self.req.reference = np.ones(512)
        await self.feed(1)
        self.assertIsNone(self.req.preview)
        self.req.reference = None
        self.rec.cfg.preview_questions = False
        await self.feed(1)
        self.assertIsNone(self.req.preview)

    async def test_preview_error_is_not_an_empty_final_result(self):
        self.rec._transcribe_local.side_effect = RuntimeError("no draft")
        await self.pause()
        self.assertEqual(await self.req.preview.task, "")
        await self.finish()
        self.session._answer.assert_awaited_once_with("ref", "id", 1, "Полная запись")

    def test_short_questions_are_full_matches(self):
        for phrase in ("Сколько сейчас времени?", "Какая погода на завтра?", "Какое сегодня число?",
                       "Привет! Как дела?", "Добрый вечер!", "Как у тебя дела сегодня?"):
            self.assertTrue(_quick_question(phrase))
            self.assertFalse(_quick_question(phrase + " включи свет"))

    async def test_notice_is_not_counted_as_an_answer(self):
        session = self.session
        session._next_out_stream = 2
        session._speaker_busy = Mock()
        session.svc.tts = SimpleNamespace(synth_pcm=AsyncMock(return_value=(np.ones(48000, np.float32), 48000)))
        sent = asyncio.Event()
        session._send_audio = AsyncMock(side_effect=lambda *_: sent.set())

        async def sentences():
            await asyncio.wait_for(sent.wait(), 2)
            self.assertNotIn("reply_ms", self.rec.last_decode)
            yield "Благодаря крыльям."
            yield "И форме тела."

        async def answer(ref, rid, seq, text):
            await session._speak_sentences(ref, rid, seq, sentences(), [], False, notice_after=.01)

        session._answer = answer
        await self.pause()
        await self.req.preview.task
        await self.finish()
        self.assertEqual(session.svc.tts.synth_pcm.await_args_list[0].args, ("Секунду.",))
        self.assertGreaterEqual(self.rec.last_decode["reply_ms"], 10)
        self.assertIsNone(session._voice_timing)
        session._forget_reference()
