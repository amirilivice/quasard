"""Intent precision and adapter effects at the real text entry, using fake devices."""
import time
import unittest

from tests import test_voice_intent as fixture


class SpokenMeaningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.v = fixture.VoiceIntentTests()
        self.v.addCleanup, self.v.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.v.asyncSetUp()
        self.say = self.v.say

    def timers(self):
        return {j["id"]: j for j in self.v.f.a.store.jobs("speaker", ("timer",))}

    async def test_last_explicit_interval_replaces_the_first(self):
        for phrase, seconds in (
            ("Поставь таймер на пять минут, нет, на десять", 600),
            ("Алиса, таймер на 20 минут нет лучше на 12 минут", 720),
            ("Мне нужен таймер на десять, точнее на пятнадцать минут", 900),
            ("Таймер на две минуты, вернее на тридцать секунд", 30),
            ("Поставь таймер не на пять минут, а на семь", 420),
            ("Таймер минут на двадцать пять", 1500),
            ("Можно мне таймер минут на пять?", 300),
            ("Таймер на 25 минут, ой нет, давай на полчаса", 1800),
            ("Таймер на 4 минуты 30 секунд", 270),
        ):
            with self.subTest(phrase=phrase):
                before, now = self.timers(), time.time()
                reply = await self.say(phrase)
                jobs = [job for k, job in self.timers().items() if k not in before]
                self.assertEqual(len(jobs), 1, reply)
                self.assertAlmostEqual(jobs[0]["due"] - now, seconds, delta=2, msg=reply)
                self.assertEqual(jobs[0]["label"], "таймер", reply)
        self.assertEqual(self.v.model, [])
        self.v.session._music_command.assert_not_awaited()

    async def test_ambiguous_duration_asks_and_waits_for_a_real_duration(self):
        for phrase in ("Таймер на пять или десять минут", "Поставь таймер на 5 минут или на 10 минут",
                       "Таймер на 5 минут, нет, на ноль", "Таймер на 5 минут нет на минус две",
                       "Поставь таймер на пять минут, нет, на…"):
            with self.subTest(phrase=phrase):
                before = self.timers()
                reply = await self.say(phrase)
                self.assertEqual(before, self.timers(), reply)
                self.assertIn("?", reply)
                self.assertIn("время", reply.lower())
                answer = await self.say("На три минуты")
                jobs = [j for k,j in self.timers().items() if k not in before]
                self.assertEqual(len(jobs), 1, answer)
                self.assertAlmostEqual(jobs[0]["due"]-time.time(),180,delta=2)
        self.assertEqual(self.v.model, [])

    async def test_timer_withdrawal_is_not_a_command_to_cancel_existing_jobs(self):
        await self.say("Таймер на пять минут")
        before = self.timers()
        for phrase in ("Поставь таймер на 10 минут, нет, не надо", "Таймер на полчаса, я передумал",
                       "Поставь таймер на десять минут нет отбой", "Таймер на две минуты, не ставь"):
            with self.subTest(phrase=phrase):
                reply = await self.say(phrase)
                self.assertEqual(before, self.timers(), reply)
                self.assertIn("ничего не меняю", reply)
        self.assertEqual(self.v.model, [])

    async def test_literal_dictation_and_named_timer_are_preserved(self):
        await self.say("Запиши заметку таймер на пять минут нет на десять")
        item = self.v.f.a.store.items("speaker", "note")[0]
        self.assertEqual(item["title"], "таймер на пять минут нет на десять")
        self.assertEqual(self.timers(), {})
        await self.say("Таймер на семь минут под названием паста")
        self.assertEqual(next(iter(self.timers().values()))["label"], "паста")

    async def offer(self):
        self.v.session.svc.music.has_exact_catalog_title.return_value = True
        self.assertIn("в Эмби или музыку в ЗГПД", await self.say("Включи Форсаж"))
        self.v.f.emby.execute.assert_not_awaited()
        self.v.session._music_command.assert_not_awaited()

    async def test_contrastive_video_reply_uses_the_offered_title_only_once(self):
        for phrase in ("Нет, я имел в виду фильм", "Не музыку, а фильм", "Давай лучше на телевизоре",
                       "Фильм, пожалуйста", "Я про кино", "Первый вариант"):
            with self.subTest(phrase=phrase):
                await self.offer()
                reply = await self.say(phrase)
                self.assertEqual(self.v.played, ["fast2001"], reply)
                self.assertIsNone(self.v.session._media_domain_offer)
                self.v.played.clear()
                self.v.f.emby.execute.reset_mock()
        self.v.session._music_command.assert_not_awaited()
        self.assertEqual(self.v.model, [])

    async def test_contrastive_music_reply_preserves_query(self):
        for phrase in ("Я имела в виду песню", "Не фильм, а музыку", "Лучше музыку, пожалуйста",
                       "Второй вариант", "Давай трек"):
            with self.subTest(phrase=phrase):
                await self.offer()
                reply = await self.say(phrase)
                self.assertIn("Музыка принята", reply)
                call = self.v.session._music_command.await_args
                self.assertEqual(call.args[1], "search")
                self.assertIn("форсаж", str(call).lower())
                self.v.session._music_command.reset_mock()
        self.assertEqual(self.v.played, [])
        self.assertEqual(self.v.model, [])

    async def test_no_guessing_or_stale_offer(self):
        for phrase in ("Да", "Не фильм", "Не включай", "Ни то ни другое", "Передумал",
                       "А о чём фильм?", "Я про фильм, но пока не включай"):
            with self.subTest(phrase=phrase):
                await self.offer()
                reply = await self.say(phrase)
                self.assertEqual(self.v.played, [], reply)
                self.v.session._music_command.assert_not_awaited()
                self.assertIsNone(self.v.session._media_domain_offer)
        for sid, until in (("other", time.monotonic()+60), (self.v.session.session_id, time.monotonic()-1)):
            self.v.session._media_domain_offer = (sid, until, "Форсаж")
            await self.say("Я про фильм")
            self.assertEqual(self.v.played, [])
            self.v.session._music_command.assert_not_awaited()
        self.v.f.emby.execute.assert_not_awaited()
