"""Short speech, scope and atomicity through synthetic voice and local storage."""
import time
import unittest
from unittest.mock import patch

import numpy as np

from alice_server import quiet_speech
from tests import test_schedule_followup as voice
from tests.test_quiet_speech import GainProbe


class ShortSpeech(unittest.TestCase):
    def vowel(self):
        t = np.arange(512 * 3) / 16000
        return sum(.0001 * np.sin(2 * np.pi * 170 * h * t) for h in (1, 2, 4, 6, 8)).astype(np.float32)

    def test_brief_evidence_spans_packets_without_modifying_recognizer_pcm(self):
        x = self.vowel()
        original = x.copy()
        q = quiet_speech.QuietSpeech(GainProbe(), .5)
        self.assertTrue(quiet_speech.supported(x.reshape(3, -1)).all())
        self.assertEqual(q.detect(x[:1024]), [False, False])
        self.assertEqual(q.detect(x[1024:]), [True])
        self.assertEqual(quiet_speech.QuietSpeech(GainProbe(), .5).detect(x), [False, False, True])
        np.testing.assert_array_equal(x, original)

    def test_no_accumulation_across_a_pause_or_low_confidence(self):
        x = self.vowel()
        q = quiet_speech.QuietSpeech(GainProbe(), .5)
        self.assertFalse(any(q.detect(np.concatenate((x[:1024], np.zeros(512 * 4), x[1024:])))))
        self.assertFalse(any(quiet_speech.QuietSpeech(GainProbe(), .99).detect(x)))
        with patch.object(quiet_speech, "supported", return_value=np.array([True, False, False])):
            self.assertFalse(any(quiet_speech.QuietSpeech(GainProbe(), .5).detect(x)))


class GroupCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fx = self.fx = voice.ScheduleFollowupTests()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        self.store, self.say = fx.store, fx.say
        self.now = time.time()
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        self.egg = self.store.add_job("speaker", "timer", "яйца", self.now + 600)
        self.tea = self.store.add_job("speaker", "timer", "чай", self.now + 300)
        self.other = self.store.add_job("kitchen", "timer", "чай", self.now + 10)
        self.alarm = self.store.add_job("speaker", "alarm", "утро", self.now + 20)
        self.note = self.store.add_job("speaker", "reminder", "текст", self.now + 5)
        self.untouched = self.protected()

    def protected(self):
        return [self.store.job(self.other, "kitchen"), self.job(self.alarm), self.job(self.note)]

    def job(self, key):
        return self.store.job(key, "speaker")

    async def asyncTearDown(self):
        self.assertEqual(self.protected(), self.untouched)
        await self.fx.asyncTearDown()

    async def test_next_timer_and_tie_ignore_other_devices(self):
        before = self.fx.jobs()
        for text in ("Какой таймер сработает первым?", "Сколько осталось до ближайшего таймера?",
                     "Когда прозвенит следующий таймер?", "Через сколько сработает ближайший таймер?"):
            self.assertEqual(await self.say(text), "Таймер чай сработает через пять минут.")
        self.assertIn("час", await self.say("Во сколько сработает ближайший таймер?"))
        self.assertEqual(before, self.fx.jobs())
        self.store.update_job(self.egg, "speaker", due=self.now + 300)
        result = await self.say("Ближайший таймер")
        self.assertIn("яйца", result)
        self.assertIn("чай", result)
        self.assertIn("сработают", result)
        self.assertFalse(self.store.context("speaker").get("schedule_focus"))
        self.assertFalse(self.fx.fx.model)

    async def test_filtered_results_and_selection_are_separate(self):
        self.store.update_job(self.tea, "speaker", status="paused", remaining=150)
        before = self.fx.jobs()
        await self.say("Отмени таймер")
        for text in ("Какие таймеры на паузе?", "Покажи таймеры на паузе"):
            reply = await self.say(text)
            self.assertIn("чай", reply)
            self.assertNotIn("яйца", reply)
            self.assertFalse(self.store.context("speaker").get("pending"))
        for question in ("Сколько таймеров на паузе?", "Сколько активных таймеров?", "Сколько таймеров работает?"):
            self.assertIn("один таймер", await self.say(question))
        self.assertIn("два таймера", await self.say("Сколько всего таймеров?"))
        for text in ("Покажи мои активные таймеры", "Какие таймеры сейчас идут?", "Следующий таймер"):
            reply = await self.say(text)
            self.assertNotIn("чай", reply)
            self.assertIn("яйца", reply)
        self.assertEqual(before, self.fx.jobs())
        self.assertFalse(self.fx.fx.model)

    async def test_elapsed_time_and_distinct_counts_survive_resume(self):
        self.clock.return_value += 42
        self.assertIn("два таймера", await self.say("Поставь все таймеры на паузу", "pause-event"))
        self.assertEqual([self.job(i)["remaining"] for i in (self.tea, self.egg)], [258, 558])
        before = self.fx.jobs()
        self.clock.return_value += 900
        await self.say("Приостанови все таймеры")
        self.assertIn("не идёт", await self.say("Какой таймер сработает первым?"))
        self.assertEqual(before, self.fx.jobs())
        self.assertIn("два таймера", await self.say("Сними все таймеры с паузы"))
        self.assertEqual([self.job(i)["due"] - self.clock.return_value for i in (self.tea, self.egg)], [258, 558])
        after = self.fx.jobs()
        await self.say("Продолжи все таймеры")
        await self.say("Поставь все таймеры на паузу", "pause-event")
        self.assertEqual(after, self.fx.jobs())
        self.assertFalse(self.fx.fx.model)

    async def test_mixed_statuses_and_pending_notifications(self):
        self.store.update_job(self.tea, "speaker", status="paused", remaining=45)
        expired = self.store.add_job("speaker", "timer", "рис", self.now - 1)
        ring = self.store.add_job("speaker", "timer", "кофе", self.now - 5)
        self.store.update_job(ring, "speaker", status="ringing")
        work = self.store.add_job("speaker", "pomodoro", "работа", self.now + 90)
        before = self.job(expired), self.job(ring)
        self.store.enqueue("speaker", "кофе", ring)
        self.store.enqueue("speaker", "яйца", self.egg)
        await self.say("Поставь на паузу все таймеры")
        self.assertEqual(self.job(work)["status"], "paused")
        self.assertEqual(self.job(self.tea)["remaining"], 45)
        self.assertEqual(self.job(self.egg)["status"], "paused")
        self.assertEqual(dict(self.store.db.execute("SELECT job_id,status FROM outbox")),
                         {ring: "pending", self.egg: "cancelled"})
        await self.say("Возобнови все таймеры")
        self.assertEqual(self.job(work)["status"], "active")
        self.assertEqual(self.job(self.tea)["due"], self.now + 45)
        self.assertEqual((self.job(expired), self.job(ring)), before)

    async def test_concurrent_change_aborts_the_whole_group(self):
        stale = self.store.jobs("speaker", ("timer", "pomodoro"))
        self.store.update_job(self.egg, "speaker", due=self.now + 42)
        before = self.fx.jobs()
        self.assertIsNone(self.store.set_timers_paused("speaker", stale, self.now, paused=True))
        self.assertEqual(before, self.fx.jobs())

    async def test_ambiguity_refusals_and_partial_targets_are_safe(self):
        before = self.fx.jobs()
        for text in ("Не ставь все таймеры на паузу", "Не приостанавливай таймеры",
                     "Поставь все таймеры на паузу, кроме чая", "Поставь все таймеры на паузу?",
                     "Приостанови все таймеры или отмени их", "«Приостанови все таймеры»",
                     "Приостанови все таймеры и возобнови все таймеры"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertEqual(before, self.fx.jobs())
        await self.say("Приостанови все таймеры")
        paused = self.fx.jobs()
        self.assertNotEqual(before, paused)
        for text in ("Не возобновляй все таймеры", "Не продолжай таймеры", "Продолжи таймеры",
                     "Продолжу все таймеры.", "Продолжи все таймеры?", "Сними все таймеры с паузы кроме чая"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertEqual(paused, self.fx.jobs())
        await self.say("Продолжи все таймеры")
        self.assertEqual(self.job(self.tea)["status"], "active")

    async def test_latin_stop_closes_pending_question_only(self):
        before = self.fx.jobs()
        for command in ("Stop.", "Алиса, STOP!", "stop"):
            await self.say("Отмени таймер")
            self.assertEqual(self.store.context("speaker").get("pending"), "timer_choice")
            self.assertEqual(await self.say(command), "")
            self.assertFalse(self.store.context("speaker").get("pending"))
        self.assertEqual(before, self.fx.jobs())
        self.assertFalse(self.fx.fx.model)

    async def test_note_dictation_is_literal_even_across_two_turns(self):
        before = self.fx.jobs()
        await self.say("Запиши заметку Don't Stop")
        await self.say("Запиши заметку")
        await self.say("Stop.")
        await self.say("Запиши заметку поставь все таймеры на паузу")
        titles = [item["title"] for item in self.store.items("speaker", "note")]
        self.assertIn("stop", titles)
        self.assertIn("don't stop", titles)
        self.assertIn("поставь все таймеры на паузу", titles)
        self.assertEqual(before, self.fx.jobs())

    async def test_music_query_is_not_a_standalone_stop(self):
        from unittest.mock import AsyncMock
        from tests.test_media_replies import SyntheticMusic

        music = self.fx.s.svc.music = SyntheticMusic()
        music.song_candidates = AsyncMock(return_value=[])
        await self.say("Включи песню Don't Stop")
        music.song_candidates.assert_awaited_once()
        self.assertIn("stop", music.song_candidates.await_args.args[0].lower())
        music.play_directives.assert_not_awaited()
