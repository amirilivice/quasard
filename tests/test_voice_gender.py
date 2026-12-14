"""Пол говорящего по тону речи, обращение «сестра» и лимит пустых фраз в разговоре."""
import array
import math
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np

from alice_server.config import LlmCfg
from alice_server.llm import Dialog
from alice_server.uniproxy import UniproxySession, _speaker_female


def _sine(freq: float, seconds: float = 1.5, amp: int = 4000) -> bytes:
    a = array.array("h")
    for i in range(int(16000 * seconds)):
        a.append(int(amp * math.sin(2 * math.pi * freq * i / 16000)))
    return a.tobytes()


class SpeakerGenderTests(unittest.TestCase):
    def test_female_pitch_detected(self):
        self.assertTrue(_speaker_female(_sine(210)))

    def test_male_pitch_not_female(self):
        self.assertFalse(_speaker_female(_sine(110)))

    def test_silence_not_female(self):
        self.assertFalse(_speaker_female(np.zeros(16000, dtype=np.int16).tobytes()))


class AddressHintTests(unittest.IsolatedAsyncioTestCase):
    def dialog(self):
        d = Dialog(LlmCfg(base_url="http://x/v1", fallback_base_url="http://x/v1", fallback_model="m"))
        self.addAsyncCleanup(d._client.aclose)
        return d

    def test_female_speaker_gets_sister_address(self):
        msgs = self.dialog()._messages("dev", "привет", speaker="f")
        self.assertIn("сестра", msgs[0]["content"])

    def test_without_voice_hint(self):
        msgs = self.dialog()._messages("dev", "привет")
        self.assertNotIn("сестра", msgs[0]["content"])


class EmptyPhraseTests(unittest.IsolatedAsyncioTestCase):
    def session(self, conversing=True):
        req = SimpleNamespace(
            ref="ref", request_id="request", stream_id=1, partial_no=0, sequence_number=0,
            spotter_validation=False, finalized=False, wake_ack=False,
            detector=SimpleNamespace(speech_started=False, duration_ms=0,
                                    has_speech=lambda: False, speech_only=lambda pcm: pcm),
            decoder=SimpleNamespace(pcm=np.zeros(16000, dtype=np.int16).tobytes()))
        session = UniproxySession.__new__(UniproxySession)
        session.device_id = "speaker"
        session._voice = {1: req}
        session._current = None
        session.session_id = "dialog"
        session._clear_offers = Mock()
        session._last_female = False
        session.send_json = AsyncMock()
        session._speak_sentences = AsyncMock()
        session.cancel_dialog = AsyncMock()
        session._answer = AsyncMock()
        session.svc = SimpleNamespace(
            assistant=SimpleNamespace(conversational=lambda dev: conversing,
                                      conversation_silence=Mock(),
                                      store=SimpleNamespace(setting=lambda *a: False)),
            recognizer=SimpleNamespace(transcribe=AsyncMock(return_value="")))
        return session, req

    async def test_conversation_closes_silently_on_first_empty(self):
        session, req = self.session()
        await session._process_voice(req, "client_no_speech")
        session._speak_sentences.assert_not_awaited()
        session._answer.assert_not_awaited()
        session.svc.assistant.conversation_silence.assert_called_once_with("speaker")
        session._clear_offers.assert_called_once_with()
        self.assertFalse(session.send_json.await_args.args[0]["directive"]["payload"]["voice_response"]["should_listen"])

    async def test_silence_outside_conversation_has_no_prompt(self):
        session, req = self.session(conversing=False)
        await session._process_voice(req, "timeout")
        session._speak_sentences.assert_not_awaited()
        session._answer.assert_not_awaited()
        session.svc.recognizer.transcribe.assert_not_awaited()

    async def test_spoken_text_after_silence_is_handled(self):
        session, req = self.session()
        await session._process_voice(req, "client_no_speech")
        req.detector.speech_started = True
        session.svc.recognizer.transcribe = AsyncMock(return_value="привет")
        await session._process_voice(req, "client_no_speech")
        session._answer.assert_awaited_once_with("ref", "request", 0, "Привет")
