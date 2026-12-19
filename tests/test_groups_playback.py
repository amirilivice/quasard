"""Voice group controls and active-film commands. No live player or station."""
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from alice_server import emby, timer_speech, uniproxy
from alice_server.asr import Recognizer
from alice_server.config import AsrCfg
from tests import test_schedule_followup as voice, test_spoken_choices as choices, test_voice_intent as media


class Groups(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.ScheduleFollowupTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.store, self.say = self.fx.store, self.fx.say
        self.now = time.time()
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        self.tea = self.store.add_job("speaker", "timer", "чай", self.now + 180)
        self.rice = self.store.add_job("speaker", "timer", "рис", self.now + 240)
        self.work = self.store.add_job("speaker", "pomodoro", "работа", self.now + 600)
        self.store.update_job(self.rice, "speaker", status="paused", remaining=150)
        self.store.add_job("speaker", "alarm", "сигнал", self.now + 120)
        self.store.add_job("other", "timer", "чай", self.now + 30)
        self.before = self.fx.jobs()

    async def asyncTearDown(self):
        self.assertEqual(self.fx.jobs()[3:5], self.before[3:5])
        self.assertFalse(self.fx.fx.model)
        await self.fx.asyncTearDown()

    async def test_specific_state_and_case_endings(self):
        await self.say("Продли все работающие таймеры на минуту")
        a, b, c = self.fx.jobs()[:3]
        self.assertEqual((a["due"], c["due"]), (self.now + 240, self.now + 660))
        self.assertEqual(b, self.before[1])
        for amount, delta in (("минуте", 60), ("часу", 3600), ("секунде", 1)):
            before = self.fx.jobs()[1]
            await self.say(f"Добавь по {amount} ко всем таймерам на паузе")
            self.assertEqual(self.fx.jobs()[1], dict(before, remaining=before["remaining"] + delta))
        await self.say("Сократи все приостановленные таймеры на полминуты")
        self.assertEqual(self.fx.jobs()[:3], [a, dict(b, remaining=3781), c])

    async def test_pause_resume_filter_duplicates_and_preservation(self):
        await self.say("Поставь все запущенные таймеры на паузу", "p")
        paused = self.fx.jobs()
        self.assertEqual([j["remaining"] for j in paused[:3]], [180, 150, 600])
        await self.say("Запусти все таймеры на паузе")
        await self.say("Поставь все запущенные таймеры на паузу", "p")
        self.assertTrue(all(j["status"] == "active" for j in self.fx.jobs()[:3]))
        await self.say("Приостанови все работающие таймеры")
        await self.say("Возобнови все приостановленные таймеры")
        self.assertTrue(all(j["status"] == "active" for j in self.fx.jobs()[:3]))

    async def test_one_invalid_member_or_concurrent_edit_rejects_all(self):
        await self.say("Сократи все работающие таймеры на три минуты")
        self.assertEqual(self.before, self.fx.jobs())
        stale = self.store.jobs("speaker", ("timer", "pomodoro"))
        self.store.update_job(self.rice, "speaker", label="каша")
        before = self.fx.jobs()
        self.assertIsNone(self.store.shift_timers("speaker", stale, self.now, 60, status="active"))
        self.assertEqual(before, self.fx.jobs())

    async def test_restrictions_and_conflicts_are_never_dropped(self):
        for phrase in ("Не надо возобновлять все таймеры", "Запусти все таймеры на паузе кроме риса",
                       "Я продолжу все таймеры", "Не продлевай все работающие таймеры на минуту",
                       "Поставь все работающие таймеры на паузу?", "Продолжи все таймеры кроме чая",
                       "Сократи все приостановленные таймеры на полминуты и удали чай",
                       "Продли все работающие таймеры на минуту кроме работы",
                       "Добавь по минуте ко всем таймерам на паузе, кроме риса"):
            with self.subTest(phrase=phrase):
                await self.say(phrase)
                self.assertEqual(self.before, self.fx.jobs())

    async def test_uncertain_confirmation_cannot_rearm_or_apply_a_stale_request(self):
        for action in ("Нет", "Да?", "Отбой", "Стоп", "Не надо"):
            self.assertIn("Возобновить", await self.say("Продолжу все таймеры."))
            await self.say(action)
            self.assertEqual(self.before, self.fx.jobs())
            self.assertFalse(self.store.context("speaker").get("pending"))
        await self.say("Продолжу все таймеры")
        first = self.store.context("speaker")
        self.clock.return_value += 5
        await self.say("Повтори")
        self.assertEqual(self.store.context("speaker")["ts"], first["ts"])
        self.clock.return_value += 120
        self.assertIn("изменился", await self.say("Да"))
        self.assertEqual(self.before, self.fx.jobs())

    async def test_confirm_resume_only_for_fresh_snapshot(self):
        await self.say("Продолжу все таймеры")
        self.store.update_job(self.tea, "speaker", label="вода")
        self.assertIn("изменился", await self.say("Да"))
        await self.say("Продолжу все таймеры")
        ctx = self.store.context("speaker")
        self.store.set_context("speaker", **dict(ctx, dialog="other"))
        self.assertIn("изменился", await self.say("Да"))
        self.assertEqual(self.fx.jobs()[1], self.before[1])
        await self.say("Продолжу все таймеры")
        self.assertIn("Возобновила", await self.say("Да", "res"))
        self.assertEqual(self.fx.jobs()[1]["due"], self.now + 150)
        await self.say("Да", "res")

    async def test_double_check_local_only_strict_for_action_qualifiers_and_doubt(self):
        rec = Recognizer(AsrCfg(engine="openai"))
        rec._transcribe_openai = Mock(side_effect=AssertionError)
        raw = "Продолжу все таймеры."
        correct = "Продолжи все таймеры."
        pcm = np.zeros(48000, np.float32)

        async def refine(text):
            return await timer_speech.refine(rec, pcm, text, self.store, "speaker")

        for other in (raw, "", "Не продолжай все таймеры", "Отмени все таймеры",
                      "Продолжи все таймеры кроме чая", "Продолжи все таймеры?"):
            rec._transcribe_local = Mock(side_effect=[correct, other])
            self.assertEqual(await refine(raw), raw)
        rec._transcribe_local = Mock(side_effect=[correct, correct])
        for text in ("Я продолжу все таймеры", "Продолжу все таймеры?", "Запиши заметку продолжу все таймеры",
                     "Продолжу все таймеры кроме чая", "Не продолжай все таймеры", "«Продолжу все таймеры»"):
            self.assertEqual(await refine(text), text)
        rec._transcribe_local.assert_not_called()
        self.assertEqual(await refine(raw), correct)
        self.assertEqual(rec._transcribe_local.call_count, 2)
        rec._transcribe_openai.assert_not_called()
        self.assertEqual(self.before, self.fx.jobs())


class Selection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = choices.SpokenChoices()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.s = self.fx.s
        self.tv = self.fx.fx.tv
        self.tv.active_for = lambda _: True
        self.s.svc.music.player_states["speaker"] = {"PlayerState": "Playing"}

    async def test_stop_during_selection_is_not_a_transport_command(self):
        for word in ("Стоп", "Останови", "Stop.", "Останови выбор фильма", "Закрой список вариантов"):
            self.fx.offer()
            await self.fx.say(word)
            self.assertFalse(self.fx.store.context("speaker").get("pending"))
            await self.fx.say("Не второй, а первый")
            self.fx.no_device()

    async def test_clipped_pause_requires_two_agreeing_local_requests(self):
        rec = Recognizer(AsrCfg(engine="openai"))
        rec._transcribe_openai = Mock(side_effect=AssertionError)
        pcm = np.zeros(48000, np.float32)
        raw, request = "Поставь фильм на паузу?", "Поставишь фильм на паузу?"
        self.fx.offer()

        async def refine(text=raw):
            return await uniproxy._check_pause_request(rec, pcm, text, self.fx.store, "speaker")

        rec._transcribe_local = Mock(side_effect=[request, request])
        for explicit in ("Не ставь фильм на паузу?", "Поставь фильм на паузу через час?", "Поставь фильм «На паузу»?"):
            self.assertEqual(await refine(explicit), explicit)
        rec._transcribe_local.assert_not_called()
        self.assertEqual(await refine(), request)
        self.assertEqual(rec._transcribe_local.call_count, 2)
        for alt in (raw, "", "Поставишь фильм на паузу позже?", "Не поставишь фильм на паузу?", "Включи фильм На паузу"):
            rec._transcribe_local = Mock(side_effect=[request, alt])
            self.assertEqual(await refine(), raw)
        rec._transcribe_local = Mock(side_effect=[request, request])
        with patch.object(self.fx.store, "context", side_effect=[{}, {"pending": "timer_choice"}]):
            self.assertEqual(await refine(), raw)
        self.fx.store.set_context("speaker", pending="timer_choice")
        rec._transcribe_local.reset_mock()
        self.assertEqual(await refine(), raw)
        rec._transcribe_local.assert_not_called()
        rec._transcribe_openai.assert_not_called()
        self.tv.execute.assert_not_awaited()
        self.s._music_command.assert_not_awaited()

    async def test_explicit_target_wins_with_both_players_active(self):
        for word, action in (("Останови фильм", "pause"), ("Поставь фильм на паузу", "pause"),
                             ("Поставишь фильм на паузу?", "pause"), ("Поставишь фильм на паузу, пожалуйста?", "pause"),
                             ("Поставишь фильм на паузу", "pause"), ("Поставишь мне фильм на паузу", "pause"),
                             ("Поставь фильм на паузу, пожалуйста", "pause"),
                             ("Поставь фильм на паузу на телевизоре, пожалуйста", "pause"),
                             ("Продолжи фильм с паузы, пожалуйста", "resume"),
                             ("Стоп, я про фильм", "stop"), ("Сними фильм с паузы", "resume")):
            self.tv.execute.reset_mock()
            self.fx.offer()
            await self.fx.say(word)
            self.assertFalse(self.fx.store.context("speaker").get("pending"))
            self.tv.execute.assert_awaited_once()
            self.assertEqual(self.tv.execute.await_args.args[0].action, action)
            self.s._music_command.assert_not_awaited()
        self.tv.execute.reset_mock()
        for word in ("Останови музыку", "Стоп, я про музыку"):
            self.fx.offer()
            self.s._music_command.reset_mock()
            await self.fx.say(word)
            self.s._music_command.assert_awaited_once()
            self.assertEqual(self.s._music_command.await_args.args[1:], ("pause", ""))
            self.tv.execute.assert_not_awaited()


class Film(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = media.VoiceIntentTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.tv = self.fx.f.emby
        self.say = self.fx.say
        self.item = {"Id": "screen", "Type": "Movie", "Name": "Метель", "RunTimeTicks": 5400 * emby.TICKS}
        self.state = {"PositionTicks": 1200 * emby.TICKS, "IsPaused": False, "PlaybackRate": 1}
        self.tv.session = AsyncMock(side_effect=self.session)
        self.tv._request = AsyncMock(side_effect=self.request)
        self.posts = []

    async def session(self, **kw):
        self.assertFalse(kw.get("wake"))
        return dict(Id="tv-session", UserId="u1", NowPlayingItem=self.item.copy(), PlayState=self.state.copy())

    async def request(self, method, path, **kw):
        if method == "POST":
            self.assertIn(kw["body"]["Command"], ("Pause", "Unpause", "Stop"))
            self.posts.append(kw["body"]["Command"])
            self.state["IsPaused"] = self.posts[-1] == "Pause"
            if self.posts[-1] == "Stop":
                self.item.clear()
            return {}
        self.assertEqual((method, path), ("GET", "/Sessions"))
        return [dict(await self.fx.tv_session(), NowPlayingItem=self.item.copy(), PlayState=self.state.copy())]

    async def asyncTearDown(self):
        self.tv.tv.ensure_emby.assert_not_awaited()
        self.fx.session._music_command.assert_not_awaited()
        self.assertFalse(self.fx.model)

    async def test_live_item_pause_resume_exactly_once(self):
        for word in ("Поставь фильм на паузу", "Приостанови просмотр фильма", "Поставь на паузу фильм"):
            await self.say(word)
            self.assertEqual(self.posts, ["Pause"])
        for word in ("Продолжи фильм с паузы", "Продолжи просмотр фильма", "Сними фильм с паузы"):
            await self.say(word)
            self.assertEqual(self.posts, ["Pause", "Unpause"])
        await self.say("Закончи просмотр фильма")
        self.assertEqual(self.posts, ["Pause", "Unpause", "Stop"])

    async def test_query_elapsed_remaining_and_playback_rate(self):
        self.assertIn("Метель", await self.say("Какой фильм сейчас идёт?"))
        self.assertIn("двадцать минут", await self.say("На какой минуте фильм?"))
        self.state.update(IsPaused=True, PlaybackRate=2)
        self.assertIn("На паузе", await self.say("Что за фильм сейчас идёт?"))
        self.assertIn("тридцать пять минут", await self.say("Сколько осталось до конца фильма?"))
        self.assertIn("тридцать пять минут", await self.say("Не включай фильм, просто скажи сколько осталось"))
        self.assertIn("тридцать пять минут", await self.say("Не включай фильм, скажи сколько осталось до конца фильма"))
        self.assertIn("двадцать минут", await self.say("Сколько я уже смотрю фильм?"))
        self.assertFalse(self.posts)

    async def test_unknown_position_duration_and_no_active_video(self):
        self.item.pop("RunTimeTicks")
        self.assertIn("неизвестна", await self.say("Через сколько закончится фильм?"))
        self.state.pop("PositionTicks")
        self.assertIn("позицию", await self.say("На какой минуте фильм?"))
        self.item.clear()
        for word in ("Сними фильм с паузы", "Поставь фильм на паузу", "Какой фильм сейчас идёт?"):
            self.assertIn("ничего не играет", await self.say(word))
        self.tv._request.assert_not_awaited()

    async def test_different_item_never_confirms_an_operation(self):
        async def switched(predicate, **kw):
            other = await self.session()
            self.assertFalse(predicate({}))
            self.assertFalse(predicate(dict(other, UserId="another")))
            self.assertFalse(predicate(dict(other, Id="gone")))
            self.assertFalse(predicate(dict(other, NowPlayingItem={"Id": "another"})))
            return False
        with patch.object(self.tv, "_confirm", side_effect=switched):
            self.assertIn("не подтвердил", await self.say("Поставь фильм на паузу"))

    async def test_negations_and_literal_title(self):
        for phrase in ("Не останавливай фильм", "Не продолжай фильм", "Не ставь фильм на паузу",
                       "Поставь фильм на паузу, нет, не надо", "Поставь фильм на паузу?",
                       "Поставь фильм на паузу, пожалуйста?", "Поставишь фильм на паузу на пять минут",
                       "Поставишь фильм на паузу или нет?", "Поставишь фильм на паузу…",
                       "Поставь мне фильм на паузу через час на телевизоре", "Поставь видео на паузу кроме первого"):
            await self.say(phrase)
        self.assertFalse(self.posts)
        self.tv._request.assert_not_awaited()
        self.assertEqual(emby.match("Поставь фильм «На паузу»").action, "play")
        self.assertEqual(emby.match("Включи фильм На паузу").action, "play")
        self.assertEqual(emby.match("Продолжи фильм Солярис").action, "play")
