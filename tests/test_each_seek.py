"""Synthetic voice sessions and isolated playback. No physical devices."""
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from alice_server import emby, timer_speech
from alice_server.asr import Recognizer
from alice_server.config import AsrCfg
from tests import test_schedule_followup as schedule, test_voice_intent as voice


class EachTimer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = schedule.ScheduleFollowupTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.store, self.say = self.fx.store, self.fx.say
        self.now = time.time()
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        self.tea = self.store.add_job("speaker", "timer", "чай", self.now + 180)
        self.rice = self.store.add_job("speaker", "timer", "рис", self.now + 240)
        self.eggs = self.store.add_job("speaker", "timer", "яйца", self.now + 300)
        self.store.update_job(self.rice, "speaker", status="paused", remaining=150)
        self.store.add_job("speaker", "alarm", "сигнал", self.now + 60)
        self.store.add_job("other", "timer", "чай", self.now + 30)
        self.before = self.fx.jobs()

    async def asyncTearDown(self):
        self.assertEqual(self.fx.jobs()[3:5], self.before[3:5])
        self.assertFalse(self.fx.fx.model)
        await self.fx.asyncTearDown()

    async def test_each_filtered_and_mixed(self):
        await self.say("Добавь по минуте к каждому таймеру")
        await self.say("Прибавь полминуты каждому работающему таймеру")
        await self.say("Сократи каждый таймер на паузе на десять секунд")
        a, b, c = self.fx.jobs()[:3]
        self.assertEqual((a["due"], c["due"]), (self.now + 270, self.now + 390))
        self.assertEqual(b, dict(self.before[1], remaining=200))

    async def test_last_includes_ties_ignores_paused(self):
        self.store.update_job(self.tea, "speaker", due=self.now + 300)
        first = self.fx.jobs()
        answer = await self.say("Какой таймер сработает последним?")
        for fragment in ("чай", "яйца", "пять минут"):
            self.assertIn(fragment, answer)
        self.assertNotIn("рис", answer)
        self.assertIn("два таймера", await self.say("Сколько работающих таймеров?"))
        self.assertIn("один таймер", await self.say("Сколько приостановленных таймеров?"))
        self.assertIn("рис", await self.say("Сколько осталось на каждом таймере?"))
        self.assertEqual(self.fx.jobs(), first)

    async def test_except_requires_confirmation_and_preserves_excluded_job(self):
        prompt = await self.say("Добавь по минуте ко всем таймерам, кроме чая")
        self.assertIn("«чай»", prompt)
        self.assertIn("два таймера", prompt)
        self.assertEqual(self.fx.jobs(), self.before)
        self.assertEqual(await self.say("Повтори"), prompt)
        await self.say("Да", "yes")
        await self.say("Да", "yes")
        a, b, c = self.fx.jobs()[:3]
        self.assertEqual(a, self.before[0])
        self.assertEqual(b, dict(self.before[1], remaining=210))
        self.assertEqual(c["due"], self.now + 360)

    async def test_except_pause_and_resume(self):
        self.assertIn("«яйца»", await self.say("Поставь все таймеры на паузу кроме яиц"))
        await self.say("Подтверждаю")
        a, b, c = self.fx.jobs()[:3]
        self.assertEqual(a, dict(self.before[0], status="paused", remaining=180))
        self.assertEqual([b, c], self.before[1:3])
        await self.say("Возобнови все таймеры кроме чая")
        await self.say("Да")
        self.assertEqual(self.fx.jobs()[0], a)
        self.assertEqual(self.fx.jobs()[1]["due"], self.now + 150)

    async def test_uncertain_resume_keeps_the_exclusion(self):
        await self.say("Приостанови все таймеры")
        frozen = self.fx.jobs()
        phrase = "Продолжу все таймеры, кроме чая."
        for unsafe in ("Я продолжу все таймеры кроме чая", "Продолжу все таймеры кроме чая?",
                       "Продолжу все таймеры кроме чая и риса", "Не продолжай все таймеры кроме чая"):
            await self.say(unsafe)
            self.assertFalse(self.store.context("speaker").get("pending"))
            self.assertEqual(self.fx.jobs(), frozen)
        self.assertIn("«чай»", await self.say(phrase))
        self.assertEqual(self.fx.jobs(), frozen)
        await self.say("Нет")
        self.assertEqual(self.fx.jobs(), frozen)
        self.assertIn("Возобновить два таймера", await self.say(phrase))
        await self.say("Да")
        self.assertEqual(self.fx.jobs()[0], frozen[0])
        self.assertTrue(all(j["status"] == "active" for j in self.fx.jobs()[1:3]))

    async def test_declined_expired_or_replaced(self):
        phrase = "Продли все таймеры на минуту кроме чая"
        for answer in ("Нет", "Да?", "Отмена", "Стоп"):
            await self.say(phrase)
            await self.say(answer)
            self.assertFalse(self.store.context("speaker").get("pending"))
            self.assertEqual(self.before, self.fx.jobs())
        await self.say(phrase)
        self.clock.return_value += 120
        self.assertIn("изменился", await self.say("Да"))
        await self.say(phrase)
        ctx = self.store.context("speaker")
        self.store.set_context("speaker", **dict(ctx, dialog="another"))
        self.assertIn("изменился", await self.say("Да"))
        self.assertEqual(self.before, self.fx.jobs())
        await self.say(phrase)
        self.store.update_job(self.tea, "speaker", label="кофе")
        before = self.fx.jobs()
        self.assertIn("изменился", await self.say("Да"))
        self.assertEqual(before, self.fx.jobs())

    async def test_ambiguous_names_and_atomic_rejection(self):
        for phrase in ("Продли все таймеры на минуту кроме супа", "Поставь все таймеры на паузу кроме чая и риса",
                       "Не продлевай каждый таймер на минуту", "Добавь по минуте каждому таймеру?",
                       "Продли каждый таймер на две или три минуты", "Отмени все таймеры кроме чая"):
            await self.say(phrase)
            self.assertFalse(self.store.context("speaker").get("pending"))
            self.assertEqual(self.before, self.fx.jobs())
        await self.say("Сократи все таймеры на три минуты кроме яиц")
        await self.say("Да")
        self.assertEqual(self.before, self.fx.jobs())
        self.store.update_job(self.eggs, "speaker", label="чая")
        before = self.fx.jobs()
        await self.say("Продли все таймеры на минуту кроме чая")
        self.assertFalse(self.store.context("speaker").get("pending"))
        self.assertEqual(self.fx.jobs(), before)

    async def test_dative_correction_is_bounded(self):
        rec = Recognizer(AsrCfg(engine="openai"))
        rec._transcribe_local = Mock(side_effect=AssertionError)
        pcm = np.zeros(48000, np.float32)

        async def refine(text):
            return await timer_speech.refine(rec, pcm, text, self.store, "speaker")

        raw = "Добавь всем таймером по полминуты."
        self.assertEqual(await refine(raw), "Добавь всем таймерам по полминуты.")
        for text in ("Запиши заметку " + raw, "Добавь таймером по минуте", "Добавь всем таймером по минуте?",
                     "Не добавляй всем таймером по минуте", "Добавь всем таймером по минуте кроме чая"):
            self.assertEqual(await refine(text), text)
        self.store.set_context("speaker", pending="note_text")
        self.assertEqual(await refine(raw), raw)
        rec._transcribe_local.assert_not_called()


class CurrentFilm(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.VoiceIntentTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.tv, self.say = self.fx.f.emby, self.fx.say
        self.fx.session.svc.music.player_states["speaker"] = {"PlayerState": "Playing"}
        self.tv.active_for = lambda _: True
        self.tv.play = AsyncMock(return_value="unexpected")
        self.item = dict(Id="screen", Type="Movie", Name="Метель", RunTimeTicks=5400 * emby.TICKS)
        self.state = dict(CanSeek=True, IsPaused=True, PositionTicks=1200 * emby.TICKS, PlaybackRate=1)
        self.tv.session = AsyncMock(side_effect=self.session)
        self.tv._request = AsyncMock(side_effect=self.request)
        self.posts = []

    async def session(self, **kw):
        self.assertFalse(kw.get("wake"))
        return dict(Id="tv-session", UserId="u1", NowPlayingItem=self.item.copy(), PlayState=self.state.copy())

    async def request(self, method, path, **kw):
        if method == "POST":
            self.assertEqual(path, "/Sessions/tv-session/Playing/Seek")
            self.assertEqual(kw["body"]["Command"], "Seek")
            pos = kw["body"]["SeekPositionTicks"]
            self.posts.append(pos)
            self.state["PositionTicks"] = pos
            return {}
        self.assertEqual((method, path), ("GET", "/Sessions"))
        return [dict(await self.fx.tv_session(), **await self.session())]

    async def asyncTearDown(self):
        self.tv.tv.ensure_emby.assert_not_awaited()
        self.tv.play.assert_not_awaited()
        self.fx.session._music_command.assert_not_awaited()
        self.assertFalse(self.fx.model)

    async def test_seek_directions_and_landmarks(self):
        for word, target in (("Отмотай фильм на полминуты", 1170), ("Промотай фильм на две минуты", 1290),
                             ("Верни фильм на минуту назад", 1230), ("Перемотай фильм на середину", 2700),
                             ("Поставь фильм с начала", 0)):
            await self.say(word)
            self.assertEqual(self.posts.pop(), target * emby.TICKS)
            self.assertFalse(self.posts)
            self.assertTrue(self.state["IsPaused"])

    async def test_no_seek_no_selection(self):
        for phrase in ("Не начинай фильм сначала", "Не перематывай фильм", "Начни фильм сначала?",
                       "Отмотай фильм на три четыре минуты", "Отмотай фильм на минуту вперед",
                       "Перемотай фильм на середину?", "Поставь фильм сначала, нет, не надо"):
            await self.say(phrase)
        self.assertFalse(self.posts)
        self.assertEqual(emby.match("Поставь фильм «Сначала»").action, "play")
        self.assertEqual(emby.match("Включи фильм Дальше").action, "play")
        self.assertEqual(emby.match("Перемотай фильм на отметку 1:20").value, 80)

    async def test_readonly_and_unavailable(self):
        self.assertIn("час тридцать минут", await self.say("Сколько длится фильм?"))
        self.assertIn("обычной", await self.say("Какая сейчас скорость фильма?"))
        self.item.pop("RunTimeTicks")
        self.assertIn("неизвестна", await self.say("Перемотай фильм на середину"))
        self.state.pop("PositionTicks")
        self.assertIn("позицию", await self.say("Отмотай фильм на минуту"))
        self.item.clear()
        self.assertIn("ничего", await self.say("Начни фильм сначала"))
        self.assertFalse(self.posts)

    async def test_no_wrong_item_or_position_confirmation(self):
        async def switched(predicate, **kw):
            other = await self.session()
            self.assertTrue(predicate(other))
            for attr in ({"UserId": "other"}, {"Id": "gone"}, {"NowPlayingItem": {"Id": "another"}},
                         {"PlayState": {}}, {"PlayState": {"PositionTicks": 0}}):
                self.assertFalse(predicate(dict(other, **attr)))
            return False
        with patch.object(self.tv, "_confirm", side_effect=switched):
            self.assertIn("не подтвердил", await self.say("Отмотай фильм на минуту"))
        self.assertEqual(self.posts, [1140 * emby.TICKS])

class ExplicitPlayer(unittest.IsolatedAsyncioTestCase):
    async def test_pause_one_of_two_while_choosing(self):
        from tests.test_spoken_choices import SpokenChoices
        fx = SpokenChoices()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        fx.fx.tv.active_for = lambda _: True
        fx.s.svc.music.player_states["speaker"] = {"PlayerState": "Playing"}
        for text, movie in (("Останови не музыку, а фильм", True), ("Поставь фильм на паузу, а не музыку", True),
                            ("Не трогай музыку, поставь фильм на паузу", True),
                            ("Останови не фильм, а музыку", False), ("Поставь на паузу музыку, а не фильм", False),
                            ("Не останавливай фильм, поставь музыку на паузу", False)):
            with self.subTest(text=text):
                fx.offer()
                fx.fx.tv.execute.reset_mock()
                fx.s._music_command.reset_mock()
                await fx.say(text)
                self.assertFalse(fx.store.context("speaker").get("pending"))
                if movie:
                    fx.s._music_command.assert_not_awaited()
                    fx.fx.tv.execute.assert_awaited_once()
                    cmd = fx.fx.tv.execute.await_args.args[0]
                    self.assertEqual((cmd.action, cmd.kind), ("pause", "current"))
                else:
                    fx.fx.tv.execute.assert_not_awaited()
                    fx.s._music_command.assert_awaited_once()
                    self.assertEqual(fx.s._music_command.await_args.args[1:], ("pause", ""))
