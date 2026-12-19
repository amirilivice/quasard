"""Synthetic voice requests, bounded final VAD retry, and transactional timer changes."""
import time
from datetime import datetime, timedelta
import unittest
from unittest.mock import patch

import numpy as np

from alice_server import asr, quiet_speech
from alice_server.config import AsrCfg
from tests import test_schedule_followup as voice
from tests.test_quiet_speech import GainProbe


class Alignment(unittest.TestCase):
    def detector(self):
        self.model = GainProbe()
        with patch.object(asr, "_get_silero", return_value=self.model):
            return asr.EndpointDetector(AsrCfg())

    def test_silence_never_opens_retry(self):
        d = self.detector()
        audio = np.zeros(512 * 32, np.float32)
        d.feed(audio)
        d.speech_only(audio)
        self.assertEqual(len(self.model.states), 2)
        self.assertFalse(d.has_speech())

    def test_wake_tail_is_excluded_and_success_is_not_replayed(self):
        d = self.detector()
        d.feed(np.zeros(509, np.float32))
        d.mark_spotter_end()
        offset = (1 + d.SPOTTER_TAIL) * 512
        x = np.arange(offset + 512 * 11 + 73, dtype=np.float32)
        audio = (.0003 * np.sin(.35 * x)).astype(np.float32)
        untouched = audio.copy()
        with patch("alice_server.quiet_speech.supported", side_effect=lambda frames: np.zeros(len(frames), bool)):
            d.feed(audio[509:])
        self.assertFalse(d.has_speech())
        with patch("alice_server.quiet_speech.supported", side_effect=lambda frames: np.ones(len(frames), bool)):
            first = d.speech_only(d._audio)
            second = d.speech_only(d._audio)
        self.assertTrue(d.has_speech())
        self.assertFalse(any(d._flags[:1 + d.SPOTTER_TAIL]))
        self.assertEqual(len(self.model.states), 4)
        np.testing.assert_array_equal(self.model.states[-1], audio[offset + 256:offset + 256 + 512 * 10] * 96)
        np.testing.assert_array_equal(first, second)
        np.testing.assert_array_equal(audio, untouched)

    def test_recovered_short_answer_keeps_the_whole_clip(self):
        d = self.detector()
        audio = np.zeros(74 * 512, np.float32)
        t = np.arange(512 * 8) / 16000
        audio[5120:9216] = .0003 * (np.sin(2 * np.pi * 500 * t) + np.sin(2 * np.pi * 1050 * t))
        with patch("alice_server.quiet_speech.supported", side_effect=lambda frames: np.zeros(len(frames), bool)):
            d.feed(audio)
        self.assertFalse(d.has_speech())
        with patch("alice_server.quiet_speech.supported", side_effect=lambda frames: np.ones(len(frames), bool)):
            np.testing.assert_array_equal(d.speech_only(audio), audio)
        self.assertTrue(d.has_speech())
        self.assertFalse(d.speech_started)

    def test_hints_and_narrowband_audio_still_cannot_open_recognition(self):
        d = self.detector()
        x = np.arange(512 * 30 + 357) / 16000
        audio = (.0004 * np.sin(2 * np.pi * 166 * x)).astype(np.float32)
        d.feed(audio)
        flags = list(d._flags)
        np.testing.assert_array_equal(d.speech_only(audio), audio)
        self.assertEqual(flags, d._flags)
        self.assertEqual(len(self.model.states), 3)
        self.assertFalse(d.has_speech())

    def test_sweep_rejects_an_isolated_hit_but_keeps_a_voice_over_it(self):
        t = np.arange(512 * 32) / 16000
        tone = (.00035 * np.sin(2 * np.pi * (390 * t + 200 * t * t))).astype(np.float32)
        mixed = tone.copy()
        mixed[5120:8192] += (.00045 * np.sin(2 * np.pi * 140 * t[5120:8192])
                             + .0002 * np.sin(2 * np.pi * 980 * t[5120:8192]))
        for audio, expected in ((tone, False), (mixed, True)):
            self.assertEqual(quiet_speech.continuous_tone(audio.reshape(-1, 512)), not expected)
            d = self.detector()
            with patch.object(self.model, "probs", return_value=np.zeros(32)):
                d.feed(audio)
            d._flags[12] = True
            d.speech_only(audio)
            self.assertEqual(d.has_speech(), expected)

    def test_confirmed_speech_and_short_buffers_skip_retry(self):
        for size, amplitude in ((3, .0003), (10, .1)):
            d = self.detector()
            audio = np.full(512 * size, amplitude, np.float32)
            d.feed(audio)
            d.speech_only(audio)
            self.assertEqual(len(self.model.states), 2)


class Timing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.ScheduleFollowupTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.say, self.store = self.fx.say, self.fx.store
        self.now = time.time()
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        self.tea = self.add("timer", "чай", 300)
        self.egg = self.add("timer", "яйца", 600)
        self.store.update_job(self.egg, "speaker", status="paused", remaining=150)
        self.add("alarm", "первый", 60)
        self.add("alarm", "второй", 360)
        self.add("reminder", "код", 2300)
        self.add("reminder", "позвонить", 720)
        self.store.add_job("other", "timer", "чай", self.now + 40)
        self.store.add_job("other", "alarm", "раньше", self.now + 10)
        self.store.add_job("other", "reminder", "секрет", self.now + 12)
        self.protected = self.fx.jobs()[2:]

    def add(self, kind, label, seconds):
        return self.store.add_job("speaker", kind, label, self.now + seconds)

    def job(self, key):
        return self.store.job(key, "speaker")

    async def asyncTearDown(self):
        self.assertEqual(self.fx.jobs()[2:2 + len(self.protected)], self.protected)
        await self.fx.asyncTearDown()

    async def test_word_order_pause_and_replayed_delivery(self):
        before = self.job(self.egg)
        shift = 0
        self.clock.return_value += 20
        for text, delta in (("Продли все таймеры на две минуты", 120),
                            ("Добавь ко всем таймерам по сорок секунд", 40),
                            ("Прибавь по полминуты ко всем таймерам", 30),
                            ("Сократи все таймеры на минуту", -60),
                            ("Убавь по двадцать секунд у всех таймеров", -20)):
            with self.subTest(text=text):
                self.assertIn("два таймера", await self.say(text, "id" + str(shift)))
                await self.say(text, "id" + str(shift))
                shift += delta
                self.assertEqual(self.job(self.egg), dict(before, remaining=150 + shift))
                self.assertEqual(self.job(self.tea)["due"], self.now + 300 + shift)
                self.assertEqual(self.job(self.tea)["remaining"], 280 + shift)
        self.clock.return_value += 720
        await self.say("Возобнови все таймеры")
        self.assertEqual(self.job(self.egg)["due"], self.clock.return_value + 150 + shift)
        self.assertFalse(self.fx.fx.model)

    async def test_voice_case_ending_is_local_to_explicit_all_timers(self):
        before = self.fx.jobs()
        for text in ("Убавь по 20 секунд у всех таймерах, кроме чая", "Не убавляй у всех таймерах 20 секунд",
                     "Убавь по 20 секунд у таймерах", "Убавь по 20 секунд у всех таймерах?"):
            await self.say(text)
            self.assertEqual(self.fx.jobs(), before)
        await self.say("Убавь по 20 секунд у всех таймерах.")
        self.assertEqual(self.job(self.egg)["remaining"], 130)
        self.assertEqual(self.job(self.tea)["due"], self.now + 280)
        await self.say("Добавь на всех таймерах по десять секунд")
        self.assertEqual(self.job(self.egg)["remaining"], 140)
        self.assertEqual(self.job(self.tea)["due"], self.now + 290)

    async def test_invalid_interval_or_qualifier_changes_nothing(self):
        before = self.fx.jobs()
        for text in ("Сократи все таймеры на две с половиной минуты", "Сократи все таймеры на десять минут",
                     "Продли все таймеры на 366 дней", "Продли все таймеры на минуту кроме чая",
                     "Прибавь ко всем таймерам по две или три минуты", "Продли все таймеры на три четыре минуты",
                     "Сократи все таймеры на минуту?", "Не сокращай все таймеры", "Не прибавляй ко всем таймерам",
                     "Продли все таймеры на две минуты и включи телевизор", "Продли все таймеры на минус минуту",
                     "Продли все таймеры на секунду, хотя нет", "Продли все таймеры на час и"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertEqual(before, self.fx.jobs())

    async def test_claimed_due_and_other_jobs_are_skipped(self):
        expired = self.add("timer", "прошёл", -5)
        signal = self.add("timer", "кофе", -1)
        self.store.update_job(signal, "speaker", status="ringing")
        work = self.add("pomodoro", "работа", 900)
        before = self.job(expired), self.job(signal)
        self.assertIn("три таймера", await self.say("Продли все таймеры на полминуты"))
        self.assertEqual(before, (self.job(expired), self.job(signal)))
        self.assertEqual(self.job(work)["due"], self.now + 930)

    async def test_concurrent_edit_never_commits_partial_adjustment(self):
        stale = self.store.jobs("speaker", ("timer", "pomodoro"))
        self.store.update_job(self.egg, "speaker", remaining=60)
        before = self.fx.jobs()
        self.assertIsNone(self.store.shift_timers("speaker", stale, self.now, 120))
        self.assertEqual(before, self.fx.jobs())

    async def test_next_alarm_and_reminder_are_read_only(self):
        before = self.fx.jobs()
        await self.say("Отмени таймер")
        for text in ("Сколько осталось до будильника?", "Через сколько прозвенит будильник?"):
            self.assertIn("через одну минуту", await self.say(text))
            self.assertFalse(self.store.context("speaker").get("pending"))
        self.assertIn("Ближайший будильник", await self.say("Когда следующий будильник?"))
        for text in ("Какое у меня ближайшее напоминание?", "Когда следующее напоминание?",
                     "Сколько осталось до следующего напоминания?"):
            reply = await self.say(text)
            self.assertIn("позвонить", reply)
            self.assertNotIn("код", reply)
            self.assertNotIn("секрет", reply)
        self.assertEqual(before, self.fx.jobs())
        self.assertFalse(self.fx.fx.model)

    async def test_local_midnight_changes_the_spoken_day(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Europe/Moscow")
        day = datetime(2031, 2, 1, 23, 58, 0, tzinfo=zone)
        self.clock.return_value = day.timestamp()
        self.store.add_job("speaker", "alarm", "позже", (day + timedelta(minutes=5)).timestamp())
        self.store.add_job("speaker", "reminder", "сейчас", (day + timedelta(seconds=30)).timestamp())
        self.assertIn("завтра в", await self.say("Когда следующий будильник?"))
        self.assertIn("сегодня в", await self.say("Ближайшее напоминание"))

    async def test_tied_reminders_and_elapsed_events(self):
        self.add("reminder", "чайник", 720)
        reply = await self.say("Следующее напоминание")
        self.assertIn("чайник", reply)
        self.assertIn("позвонить", reply)
        self.clock.return_value += 2500
        self.assertIn("будильников нет", await self.say("Когда прозвенит будильник?"))
        self.assertIn("напоминаний нет", await self.say("Ближайшее напоминание"))
        self.assertFalse(self.fx.fx.model)

    async def test_clipped_ordinal_is_read_only_and_expires(self):
        before = self.fx.jobs()
        await self.say("Покажи таймеры")
        self.assertIn("яйца", await self.say("Торой."))
        for command in ("Отмени таймер", "Продли таймер на минуту", "Приостанови таймер"):
            await self.say(command)
            self.assertIn("не меняла", await self.say("Торой."))
        await self.say("Покажи таймеры")
        self.clock.return_value += 900
        self.assertNotIn("яйца", await self.say("Торой."))
        self.assertEqual(before, self.fx.jobs())

    async def test_ambiguous_prohibition_and_dictation(self):
        before = self.fx.jobs()
        self.assertIn("не меняла", await self.say("Нет меня таймер яйца."))
        await self.say("Запиши заметку продли все таймеры на минуту")
        self.assertIn("продли все таймеры на минуту", [n["title"] for n in self.store.items("speaker", "note")])
        self.assertEqual(before, self.fx.jobs())
        self.assertFalse(self.fx.fx.model)
