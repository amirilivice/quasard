"""Acoustic and intent regressions. Only synthetic signals, isolated voice adapters."""
import time
import unittest
from unittest.mock import patch

import numpy as np

from alice_server import asr, quiet_speech
from alice_server.config import AsrCfg
from alice_server.voice_intent import interpret_voice
from tests import test_schedule_followup as voice


class GainProbe:
    """Controlled acoustic confidence to isolate streaming and reset behaviour."""

    def __init__(self):
        self.states = []

    def new_state(self):
        state = []
        self.states.append(state)
        return state

    def probs(self, block, state):
        state.extend(block.tolist())
        frames = block.reshape(-1, 512)
        return np.where(np.max(abs(frames), axis=1) > .005, .95, .01)


def speech(windows):
    samples = np.arange(512 * windows) / 16000
    return (.0004 * np.sin(2 * np.pi * 166 * samples)).astype(np.float32)


class DetectorTests(unittest.TestCase):
    def detector(self, **kwargs):
        self.model = GainProbe()
        with patch.object(asr, "_get_silero", return_value=self.model):
            return asr.EndpointDetector(AsrCfg(**kwargs))

    def test_silence_clicks_and_narrow_tones_do_not_qualify(self):
        frames = np.zeros((8, 512), dtype=np.float32)
        frames[1, 121] = .002
        frames[2] = speech(1)
        frames[3] = .0002 * np.sin(2 * np.pi * 1700 * np.arange(512) / 16000)
        self.assertTrue(np.all(np.isfinite(quiet_speech.features(frames))))
        self.assertFalse(quiet_speech.supported(frames).any())
        d = self.detector()
        d.feed(np.tile(frames.ravel(), 20))
        self.assertFalse(d.has_speech())

    def test_quiet_path_requires_both_detectors(self):
        d = self.detector()
        d.feed(speech(12))
        self.assertFalse(d.has_speech())
        with patch.object(quiet_speech, "supported", lambda frames: np.ones(len(frames), bool)):
            d.feed(speech(3))
            self.assertFalse(d.has_speech())
            d.feed(speech(3))
            self.assertTrue(d.speech_started)
        self.assertTrue(d.has_speech())

    def test_quiet_path_respects_stricter_configured_threshold(self):
        d = self.detector(vad_threshold=.99)
        with patch.object(quiet_speech, "supported") as classify:
            d.feed(speech(10))
            classify.assert_not_called()
        self.assertFalse(d.has_speech())

    def test_packet_boundaries_do_not_change_evidence_or_pcm(self):
        audio = np.concatenate((speech(11), np.zeros(512 * 32, dtype=np.float32)))
        original = audio.copy()
        with patch.object(quiet_speech, "supported", lambda frames: np.ones(len(frames), bool)):
            batch = self.detector()
            batch.feed(audio)
            split = self.detector()
            for i in range(0, len(audio), 319):
                split.feed(audio[i:i+319])
        self.assertEqual(batch._flags, split._flags)
        self.assertTrue(split.speech_started)
        self.assertTrue(split.is_end())
        self.assertEqual(len(self.model.states), 2)
        np.testing.assert_array_equal(self.model.states[0], original)
        np.testing.assert_array_equal(audio, original)
        np.testing.assert_array_equal(batch.speech_only(audio), split.speech_only(audio))

    def test_wake_tail_is_excluded_and_quiet_evidence_starts_over(self):
        d = self.detector()
        with patch.object(quiet_speech, "supported", lambda frames: np.ones(len(frames), bool)):
            d.feed(speech(12))
            self.assertTrue(d.speech_started)
            d.mark_spotter_end()
            d.feed(speech(d.SPOTTER_TAIL + 3))
            self.assertFalse(d.has_speech())
            self.assertEqual(len(self.model.states[-1]), 3 * 512)
            d.feed(speech(3))
            self.assertTrue(d.speech_started)

    def test_preserve_first_soft_word_after_a_long_lead_in(self):
        d = self.detector()
        pcm = np.zeros(64 * 512, np.float32)
        pcm[31 * 512:34 * 512] = speech(3)
        pcm[44 * 512:50 * 512] = speech(6) * 100
        d.feed(pcm)
        trimmed = d.speech_only(pcm)
        self.assertTrue(d.speech_started)
        self.assertLess(len(trimmed), len(pcm))
        self.assertEqual(np.count_nonzero(trimmed), np.count_nonzero(pcm))

    def test_weak_hints_preserve_a_word_but_cannot_trigger_recognition(self):
        d = self.detector()
        audio = np.zeros(105 * 512, np.float32)
        audio[15 * 512:20 * 512] = speech(5)
        audio[78 * 512:84 * 512] = speech(6) * 100
        d.feed(audio[:60 * 512])
        self.assertFalse(d.has_speech())
        self.assertFalse(d.speech_started)
        d.feed(audio[60 * 512:])
        self.assertTrue(d.speech_started)
        result = d.speech_only(audio)
        self.assertEqual(np.count_nonzero(result), np.count_nonzero(audio))

    def test_sparse_evidence_needs_sustained_silero_confidence(self):
        d = self.detector()
        votes = np.array([True, False, False, False] * 4)
        with patch.object(quiet_speech, "supported", return_value=votes):
            d.feed(speech(16))
        self.assertTrue(d.speech_started)
        d = self.detector()
        with patch.object(quiet_speech, "supported", return_value=np.ones(4, bool)):
            d.feed((speech(16).reshape(16, 512) * votes[:, None]).ravel())
        self.assertFalse(d.has_speech())

    def test_regular_speech_independent_of_quiet_decisions(self):
        d = self.detector()
        d.feed(speech(6) * 100)
        self.assertTrue(d.speech_started)
        self.assertEqual(d._flags, [True] * 6)

    def test_energy_fallback_does_not_amplify_noise(self):
        with patch.object(asr, "_get_silero", return_value=None):
            d = asr.EndpointDetector(AsrCfg())
        d.feed(speech(7))
        self.assertFalse(d.has_speech())
        d.feed(speech(7) * 10)
        self.assertTrue(d.speech_started)


class MeaningTests(unittest.IsolatedAsyncioTestCase):
    def test_refusals_do_not_become_positive_commands(self):
        for phrase in ("Не ставь таймер на 5 минут.", "Не отменяй таймер-чай.", "Не буди меня завтра.",
                       "Не добавляй молоко в список покупок", "Пожалуйста, не выключай телевизор.",
                       "Не записывай заметку", "Не запускай пылесос", "Не продлевай таймер"):
            with self.subTest(phrase=phrase):
                self.assertTrue(interpret_voice(phrase).declined)

    def test_read_only_request_survives_a_prohibition(self):
        for phrase in ("Не добавляй ничего, покажи заметку про макет и прочитай",
                       "Не добавляй, найди заметку про макет"):
            result = interpret_voice(phrase)
            self.assertFalse(result.declined)
            self.assertEqual(result.text, phrase)
        self.assertTrue(interpret_voice("Не добавляй ничего, удали заметку про макет").declined)

    def test_dictated_text_and_reminder_are_not_refusals(self):
        for phrase in ("Запиши заметку не отменяй таймер", "Не забудь напомнить мне через час позвонить"):
            self.assertFalse(interpret_voice(phrase).declined)

    async def test_no_model_or_changes_on_spoken_refusal_and_time_question(self):
        fx = voice.ScheduleFollowupTests()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        self.addAsyncCleanup(fx.asyncTearDown)
        fx.store.add_job("speaker", "timer", "чай", time.time() + 300)
        before = fx.jobs()
        for question in ("На какое время поставлен таймер чай?", "В какое время установлен таймер чай?"):
            self.assertIn("сработает", await fx.say(question))
        for phrase in ("Не отменяй таймер чай.", "Не ставь таймер на 5 минут."):
            self.assertIn("ничего не меняю", await fx.say(phrase))
        self.assertEqual(fx.jobs(), before)
        self.assertFalse(fx.fx.model)
