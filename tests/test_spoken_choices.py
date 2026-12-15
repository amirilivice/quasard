"""Voice choices against synthetic Emby and music. Check the actual command, not just speech."""
import time
import unittest
from unittest.mock import AsyncMock

from alice_server import media_choices
from tests import test_media_replies as media


class SpokenChoices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fx = self.fx = media.MediaReplies()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        self.s = fx.s
        self.s._music_command = AsyncMock(return_value=("Пауза.", [], None))
        self.store = fx.a.store
        self.say = fx.say

    def offer(self, **changes):
        self.fx.movie_request()
        context = self.store.context("speaker")
        context.update(changes)
        self.store.set_context("speaker", **context)
        return context

    def no_device(self):
        self.fx.no_play()
        self.s._music_command.assert_not_awaited()
        self.s.svc.vacuum.execute.assert_not_awaited()
        self.s.svc.lotok.clean.assert_not_awaited()

    def age(self, seconds):
        with self.store.db:
            self.store.db.execute("UPDATE context SET updated=updated-? WHERE device=?", (seconds, "speaker"))

    async def test_cancel_only_the_pending_question(self):
        for phrase in ("Стоп", "Останови", "Хватит", "Алиса, стоп, пожалуйста", "Нет, стоп"):
            with self.subTest(phrase=phrase):
                self.offer()
                self.fx.a.continue_conversation("speaker")
                self.s.svc.tts.synth_pcm.reset_mock()
                self.assertEqual(await self.say(phrase), "")
                self.s.svc.tts.synth_pcm.assert_not_awaited()
                self.assertFalse(self.fx.a.conversational("speaker"))
                self.assertFalse(self.fx.listen)
                self.assertEqual(self.store.context("speaker"), {})
                self.no_device()
                await self.say("Не второй, а первый")
                self.no_device()

    async def test_timer_offer_repeat_reasks_interval(self):
        self.s._timer_offer = ("A", time.monotonic() + 60)
        again = await self.say("Повтори")
        self.assertIn("На какое время поставить таймер?", again)
        self.assertIsNotNone(self.s._timer_offer)
        answer = await self.say("На пять минут")
        self.assertIn("Таймер на пять минут запущен.", answer)

    async def test_command_offer_survives_timer_repeat_turn(self):
        import time as _time

        from alice_server.command_plan import Plan

        s = self.s
        s._timer_offer = (s.session_id, _time.monotonic() + 60)
        s._command_offer = (s.session_id, _time.monotonic() + 45, "evt-1",
                            Plan(command="поставь таймер на семь минут", action=True, voice_only=False))
        await self.say("Повтори")
        self.assertIsNotNone(s._command_offer)
        await self.say("На пять минут")
        await self.say("Да")
        # bind недоступен в фикстуре: yes без bind больше не сжирает offer
        self.assertIsNotNone(s._command_offer)
        await self.say("нет")
        self.assertIsNone(s._command_offer)

    async def test_search_offer_survives_empty_turn(self):
        import time as _time

        s = self.s
        s._search_offer = (s.session_id, _time.monotonic() + 30)
        await self.say("")
        self.assertIsNotNone(s._search_offer)

    async def test_command_offer_kept_after_bind_failure(self):
        import time as _time

        from alice_server.command_plan import Plan

        s = self.s
        s._command_offer = (s.session_id, _time.monotonic() + 45, "evt-1",
                            Plan(command="поставь таймер на семь минут", action=True, voice_only=False))
        answer = await self.say("да")
        self.assertIn("Сейчас не могу", answer)
        self.assertIsNotNone(s._command_offer)

    async def test_track_offer_reasks_on_non_number_reply(self):
        import time as _time

        s = self.s
        s._track_offer = (s.session_id, _time.monotonic() + 60, "audio_index", "item-1",
                          ["1. Русская", "2. Английская"])
        answer = await self.say("давай другое")
        self.assertIn("Назови номер дорожки", answer)
        self.assertIsNotNone(s._track_offer)

    async def test_stop_without_offer_and_explicit_transport_keep_pause(self):
        for command in ("Стоп", "Останови"):
            with self.subTest(command=command):
                self.s._music_command.reset_mock()
                self.assertEqual(await self.say(command), "")
                self.s._music_command.assert_not_awaited()
                self.fx.tv.execute.assert_not_awaited()
        for command in ("Останови музыку", "Музыку на паузу", "Пауза"):
            with self.subTest(command=command):
                self.offer()
                self.s._music_command.reset_mock()
                await self.say(command)
                self.s._music_command.assert_awaited_once()
                self.assertEqual(self.s._music_command.await_args.args[1:], ("pause", ""))
                self.fx.tv.execute.assert_not_awaited()

    async def test_stop_forms_silent_when_conversational_and_playing(self):
        self.s.svc.music.player_states = {"speaker": {"PlayerState": "Playing"}}
        for phrase in ("Стоп", "Хватит", "Останови"):
            with self.subTest(phrase=phrase):
                self.fx.a.continue_conversation("speaker")
                self.s._music_command.reset_mock()
                self.assertEqual(await self.say(phrase), "")
                self.s._music_command.assert_not_awaited()
                self.assertFalse(self.fx.a.conversational("speaker"))

    async def test_stop_with_active_video_does_not_stop_tv_during_selection(self):
        self.fx.tv.active_for = lambda _: True
        self.offer()
        await self.say("Стоп")
        self.no_device()
        await self.say("Стоп")
        self.fx.tv.execute.assert_awaited_once()
        self.assertEqual(self.fx.tv.execute.await_args.args[0].action, "stop")

    async def test_expired_stop_is_silent_when_idle(self):
        self.offer()
        self.age(61)
        self.s.svc.music.player_states = {}
        self.assertEqual(await self.say("Останови"), "")
        self.s._music_command.assert_not_awaited()

    async def test_ringing_timer_wins_over_the_list(self):
        other = self.store.add_job("speaker", "timer", "Запасной", time.time() + 600)
        alarm = self.store.add_job("speaker", "timer", "Чай", time.time() + 1)
        self.store.update_job(alarm, "speaker", status="ringing")
        self.offer()
        await self.say("Стоп")
        self.assertEqual(self.store.job(alarm, "speaker")["status"], "done")
        self.assertEqual(self.store.job(other, "speaker")["status"], "active")
        self.assertEqual(self.store.context("speaker"), {})
        self.no_device()

    async def test_cancel_songs_and_series_is_not_a_title(self):
        await self.say("Включи песню Сильный дождь")
        self.assertIsNotNone(self.s._song_offer)
        await self.say("Повтори варианты")
        self.assertTrue(self.fx.listen)
        self.fx.m._search_all.assert_awaited_once()
        await self.say("Стоп")
        self.assertIsNone(self.s._song_offer)
        await self.say("Включи вторую серию первого сезона")
        self.assertIn("speaker", self.fx.a.media_dialogue.pending)
        await self.say("Останови")
        self.assertNotIn("speaker", self.fx.a.media_dialogue.pending)
        self.no_device()

    async def test_repeat_and_year_questions_do_not_requery_or_rearm_playback(self):
        self.offer()
        for question, wanted in (("Повтори варианты", ("2001", "2002")), ("Первый какого года?", ("2001",)),
                                 ("А что за второй вариант?", ("2002",)), ("Какой из них новее?", ("2002",)),
                                 ("Какая версия постарше?", ("2001",)), ("А 2002 года есть?", ("2002",))):
            answer = await self.say(question)
            for value in wanted:
                self.assertIn(value, answer)
            self.assertTrue(self.fx.listen)
            self.assertTrue(self.store.context("speaker")["require_explicit_play"])
        await self.say("Не второй, а первый")
        await self.say("Первый")
        self.no_device()
        await self.say("Включи первый")
        self.fx.tv.execute.assert_awaited_once()
        self.assertEqual(self.fx.tv.execute.await_args.args[0].item_id, "1")

    async def test_explicit_version_uses_only_the_offered_id(self):
        for phrase, target in (("Включи версию 2001 года", "1"), ("Включи версию 2002-го года", "2"),
                               ("Запусти тот, что поновее", "2"), ("Поставь старую версию", "1"),
                               ("Включи версию две тысячи второго года", "2")):
            with self.subTest(phrase=phrase):
                self.fx.tv.execute.reset_mock()
                self.offer()
                await self.say(phrase)
                self.fx.tv.execute.assert_awaited_once()
                command = self.fx.tv.execute.await_args.args[0]
                self.assertEqual((command.action, command.item_id), ("play", target))
                self.assertNotIn("pending", self.store.context("speaker"))
                await self.say(phrase)
                self.fx.tv.execute.assert_awaited_once()
                self.s._music_command.assert_not_awaited()

    async def test_newest_needs_one_clear_comparison(self):
        for edit in ({"ProductionYear": 2001}, {"ProductionYear": None}, {"Type": "Series"},
                     {"Name": "Другое название"}, {"Id": "1"}, {"Id": ""}):
            with self.subTest(edit=edit):
                ctx = self.offer()
                ctx["choices"][1].update(edit)
                self.store.set_context("speaker", **ctx)
                await self.say("Включи тот, который поновее")
                self.no_device()

    async def test_unknown_duplicate_and_uncertain_years(self):
        for phrase in ("Включи версию 1999 года", "Алиса? Включи версию 2001 года",
                       "Включи версию 2002 года?", "Включи версию 2002 года…", "«Включи версию 2001 года»",
                       "Поставь версию 2001 или 2002 года", "Включи версию две тысячи второго второго года",
                       "Включи версию 2001 года, хотя нет", "Включи версию 2001 года, стоп",
                       "Включи версию 2002 года есть", "Поставь 2001 года, но не сейчас"):
            with self.subTest(phrase=phrase):
                self.offer()
                await self.say(phrase)
                self.no_device()
        ctx = self.offer()
        ctx["choices"][1]["ProductionYear"] = 2001
        self.store.set_context("speaker", **ctx)
        await self.say("Включи версию 2001 года")
        self.no_device()

    async def test_missing_stale_foreign_and_cancelled_list_never_starts_music(self):
        for boundary in ("absent", "age", "foreign", "cancel", "stop"):
            for selection in ("Включи второй", "Включи вторую", "Включи второй, стоп", "Включи версию 2001 года", "Поставь тот, что поновее"):
                with self.subTest(boundary=boundary, selection=selection):
                    self.store.set_context("speaker")
                    if boundary != "absent":
                        self.offer(dialog="B" if boundary == "foreign" else "A")
                    if boundary == "age":
                        self.age(61)
                    if boundary == "cancel":
                        await self.fx.cancel(self.s)
                    if boundary == "stop":
                        await self.say("Стоп")
                    await self.say(selection)
                    self.no_device()

    async def test_question_and_two_numbers_cannot_change_audio_track(self):
        for phrase in ("Вторую?", "Вторую…", "Первую первую", "Алиса? Вторую", "Алиса? Выбери вторую дорожку", "«Первую»"):
            self.s._track_offer = ("A", time.monotonic() + 60, "audio_index", "video")
            await self.say(phrase)
            self.no_device()
            self.assertTrue(self.fx.listen)
        await self.say("Выбери вторую дорожку")
        self.fx.tv.execute.assert_awaited_once()
        cmd = self.fx.tv.execute.await_args.args[0]
        self.assertEqual((cmd.value, cmd.item_id), (2, "video"))

    async def test_repeated_song_list_needs_explicit_selection(self):
        await self.say("Включи песню Сильный дождь")
        answer = await self.say("Повтори")
        self.assertIn("Весна", answer)
        await self.say("Первую")
        self.no_device()
        await self.say("Включи вторую")
        self.s._music_command.assert_awaited_once()
        self.assertEqual(self.s._music_command.await_args.args[2].id, "12")
        self.fx.m._search_all.assert_awaited_once()

    async def test_questions_about_the_player_are_not_commands(self):
        for question in ("Музыку?", "Алиса? Телевизор", "Повтори варианты"):
            offer = ("A", time.monotonic() + 30, "pause")
            self.s._player_offer = offer
            await self.say(question)
            self.no_device()
            self.assertTrue(self.fx.listen)
            self.assertEqual(self.s._player_offer, offer)
        await self.say("Музыку")
        self.s._music_command.assert_awaited_once()
        self.assertEqual(self.s._music_command.await_args.args[1], "pause")

    async def test_question_about_the_domain_repeats_without_second_lookup(self):
        offer = ("A", time.monotonic() + 30, "Город")
        self.s._media_domain_offer = offer
        await self.say("Фильм?")
        self.no_device()
        self.assertEqual(self.s._media_domain_offer, offer)
        await self.say("Стоп")
        self.assertIsNone(self.s._media_domain_offer)
        self.no_device()

    def test_title_and_unrelated_utterances_keep_normal_routes(self):
        for phrase in ("Включи фильм 1917", "Включи 2012", "Включи первый канал", "Включи песню Стоп",
                       "Включи песню Две тысячи лет", "Включи первый Форсаж", "Запиши заметку стоп",
                       "Включи фильм 2001 Космическая одиссея", "Поставь таймер на 2 минуты"):
            self.assertFalse(media_choices.selection_request(phrase), phrase)
            self.assertIsNone(media_choices.resolve(phrase, self.offer()), phrase)
