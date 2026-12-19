"""Exercise indirect requests at the real voice entry, with synthetic adapters."""
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from alice_server.voice_intent import interpret_voice
import tests.test_emby_suggest as existing


class VoiceIntentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = existing.SuggestE2ETests()
        await self.f.asyncSetUp()
        self.addCleanup(self.f.tmp.cleanup)
        self.addAsyncCleanup(self.f.a.close)
        self.session = self.f.s
        self.session.cfg = self.session.svc.cfg
        self.session._last_female = False
        self.f.emby.execute = AsyncMock(wraps=self.f.real_execute)
        self.f.emby.session = AsyncMock(side_effect=self.tv_session)
        self.session._music_command = AsyncMock(return_value=("Музыка принята", [], None))
        self.session.svc.music.enabled = True
        self.session.svc.music.has_exact_catalog_title = AsyncMock(return_value=False)
        self.session.svc.vacuum.last_ok = True
        self.session.svc.vacuum.execute.return_value = "Команда пылесоса принята."
        self.session.svc.lotok = SimpleNamespace(clean=AsyncMock(return_value="Лоток очищен."))
        self.model = []
        def stream(*args, **kwargs):
            self.model.append(args[1])
            async def responses():
                yield "Ответ свободного чата."
            return responses()
        self.session.svc.dialog.stream = stream
        self.original = {"Id": "fast2001", "Name": "Форсаж", "Type": "Movie", "ProductionYear": 2001}
        self.sequel = {"Id": "fast2023", "Name": "Форсаж 10", "Type": "Movie", "ProductionYear": 2023}
        self.played = []
        self.f.emby._request = AsyncMock(side_effect=self.request)

    async def tv_session(self, **kwargs):
        return {"Id": "tv-session", "UserId": "u1", "InternalDeviceId": 51, "RemoteEndPoint": "192.168.200.33",
                "SupportsRemoteControl": True, "LastActivityDate": datetime.now(timezone.utc).isoformat(),
                "NowPlayingItem": {"Id": self.played[-1]} if self.played else {}, "PlayState": {"IsPaused": False}}

    async def request(self, method, path, **kwargs):
        if method == "GET" and path == "/Users/u1/Items":
            title = kwargs["params"]["SearchTerm"]
            return {"Items": [self.sequel, self.original] if title == "форсаж" else []}
        if method == "GET" and path == "/Users/u1/Items/fast2001":
            return self.original
        if method == "GET" and path == "/Sessions":
            return [await self.tv_session()]
        if method == "POST" and path == "/Sessions/tv-session/Playing":
            self.played.extend(kwargs["body"]["ItemIds"])
            return {}
        raise AssertionError((method, path))

    async def say(self, utterance):
        self.session.spoken.clear()
        await self.f.answer(utterance)
        return self.f.said()

    async def test_real_asr_forms_and_indirect_play_use_first_movie(self):
        for utterance in ("Оформить просмотр фильма Форсаж.",
                          "А Хулио недоступен-то? Включи мне Форсаж, заебало.",
                          "Включи Форсаж", "Включи первый Форсаж",
                          "Хочу посмотреть Форсаж", "Давай глянем первый Форсаж",
                          "Не могла бы ты включить фильм Форсаж?"):
            with self.subTest(utterance=utterance):
                self.played.clear()
                self.assertIn("Включаю: Форсаж", await self.say(utterance))
                self.assertEqual(self.played, ["fast2001"])
        self.session._music_command.assert_not_awaited()
        self.assertEqual(self.model, [])

    async def test_identical_music_title_requires_clarification_then_uses_prior_title(self):
        self.session.svc.music.has_exact_catalog_title.return_value = True
        self.assertIn("в Эмби или музыку в ЗГПД", await self.say("Включи Форсаж"))
        self.assertEqual(self.played, [])
        self.session._music_command.assert_not_awaited()
        self.assertIn("Включаю: Форсаж", await self.say("фильм"))
        self.assertEqual(self.played, ["fast2001"])

    async def test_generic_music_search_falls_back_and_explicit_music_skips_video(self):
        self.assertIn("Музыка принята", await self.say("Включи Земфиру"))
        self.assertEqual(self.played, [])
        self.f.emby._request.reset_mock()
        self.assertIn("Музыка принята", await self.say("Я бы хотела послушать песню Форсаж"))
        self.f.emby._request.assert_not_awaited()
        self.assertEqual(self.model, [])

    async def test_timers_reminders_notes_and_purchases_share_indirect_phrases(self):
        await self.say("Мне нужен таймер на пять минут")
        await self.say("Хочу, чтобы ты напомнила завтра в девять позвонить маме")
        await self.say("Не могла бы ты записать в заметки проверить фильтр?")
        await self.say("Надо купить хлеб")
        self.assertEqual(len(self.f.a.store.jobs("speaker", ("timer",))), 1)
        self.assertEqual(len(self.f.a.store.jobs("speaker", ("reminder",))), 1)
        self.assertEqual(self.f.a.store.items("speaker", "note")[0]["title"], "проверить фильтр")
        self.assertEqual(self.f.a.store.items("speaker", "shopping")[0]["title"], "хлеб")
        self.assertIn("хлеб", await self.say("Список покупок покажи"))
        self.assertEqual(self.model, [])

    async def test_cancelled_device_request_never_reuses_previous_destination(self):
        await self.say("Уберись")
        robot = self.session.svc.vacuum.execute
        self.assertEqual(robot.await_args.args[0].room, "все")
        robot.reset_mock()
        for phrase in ("Убери кухню. Нет, не надо.", "Помой кухню, я передумала",
                       "Убери спальню, хотя нет", "Отправь пылесос, отбой",
                       "Убери лоток нет не нужно", "Почисти лоток, не надо",
                       "Выключи телевизор. Нет, не надо.", "Включи телевизор, отбой"):
            with self.subTest(phrase=phrase):
                self.assertIn("ничего не меняю", await self.say(phrase))
                self.assertNotEqual(self.f.a.store.context("speaker").get("pending"), "vacuum_room")
        robot.assert_not_awaited()
        self.session.svc.lotok.clean.assert_not_awaited()
        self.f.emby.execute.assert_not_awaited()
        self.assertEqual(self.model, [])

    async def test_one_cleaning_action_only_for_a_clear_room_correction(self):
        robot = self.session.svc.vacuum.execute
        for phrase, target, mode in (
                ("Убери кухню, нет, лучше спальню", "спальня", "vacuum"),
                ("Помой не кабинет, а гостиную", "гостиная", "mop"),
                ("Отправь пылесос мыть на кухню, нет, в прихожую", "прихожая", "mop"),
                ("Убери кухню. Нет, не кухню, а коридор", "коридор", "vacuum")):
            with self.subTest(phrase=phrase):
                robot.reset_mock()
                await self.say(phrase)
                robot.assert_awaited_once()
                command = robot.await_args.args[0]
                self.assertEqual((command.room, command.mode, command.action), (target, mode, "clean"))
                self.assertEqual(self.f.a.store.setting("speaker", "vacuum_last")["room"], target)
        self.assertEqual(self.model, [])

    async def test_ambiguous_request_requires_fresh_room_and_respects_mode(self):
        robot = self.session.svc.vacuum.execute
        await self.say("Уберись")
        robot.reset_mock()
        for phrase in ("Помой балкон", "Убери кухню или спальню", "Убери кухню нет не кабинет а спальню",
                       "Убери на", "Убери кухню нет лучше балкон"):
            with self.subTest(phrase=phrase):
                self.assertIn("Какую комнату", await self.say(phrase))
                robot.assert_not_awaited()
                await self.say("Нет")
                self.assertNotEqual(self.f.a.store.context("speaker").get("pending"), "vacuum_room")
        self.assertIn("Какую комнату", await self.say("Помой балкон"))
        await self.say("На кухне")
        robot.assert_awaited_once()
        command = robot.await_args.args[0]
        self.assertEqual((command.room, command.mode), ("кухня", "mop"))
        robot.reset_mock()
        await self.say("А теперь убери")
        robot.assert_awaited_once()
        command = robot.await_args.args[0]
        self.assertEqual((command.room, command.mode), ("кухня", "vacuum"))

    async def test_room_prompt_cannot_outlive_a_topic_change_or_cancellation(self):
        for phrase in ("Сколько сейчас времени?", "Убери кухню, нет, не надо"):
            with self.subTest(phrase=phrase):
                self.assertIn("Какую комнату", await self.say("Помой балкон"))
                await self.say(phrase)
                self.assertNotEqual(self.f.a.store.context("speaker").get("pending"), "vacuum_room")
                self.session.svc.vacuum.execute.assert_not_awaited()

    def test_device_refusal_is_not_extracted_from_dictation_or_titles(self):
        for phrase in ("Запиши заметку убери лоток нет не надо", "Напомни завтра что мыть кухню не надо",
                       "Включи песню «Убери кухню, отбой»"):
            with self.subTest(phrase=phrase):
                self.assertFalse(interpret_voice(phrase).declined)

    async def test_indirect_household_commands_use_only_corresponding_adapters(self):
        await self.say("Нужно убрать кухню")
        command = self.session.svc.vacuum.execute.await_args.args[0]
        self.assertEqual((command.action, command.mode, command.room), ("clean", "vacuum", "кухня"))
        await self.say("Сделай так, чтобы пылесос вернулся на базу")
        self.assertEqual(self.session.svc.vacuum.execute.await_args.args[0].action, "dock")
        await self.say("Пора почистить лоток")
        self.session.svc.lotok.clean.assert_awaited_once()
        self.f.emby.tv.power_off = AsyncMock(return_value=True)
        await self.say("Телевизор, пожалуйста, выключи")
        self.f.emby.tv.power_off.assert_awaited_once()
        self.assertEqual(self.model, [])

    async def test_shared_polite_form_with_read_and_control_commands(self):
        for phrase, target in (
            ("Можешь добавить в список покупок йогурт?", "добавь в список покупок йогурт?"),
            ("Будь добра, приостановить уборку", "приостанови уборку"),
            ("Я бы хотел продолжить музыку", "продолжи музыку"),
            ("Не могла бы ты показать какие есть озвучки?", "какие есть озвучки?"),
            ("Нужно, чтобы музыка замолчала", "останови музыку"),
            ("Сделай так, чтобы телевизор выключился", "выключи телевизор"),
            ("Список дел покажи", "список дел"),
            ("Можешь сказать, сколько сейчас времени?", "сколько сейчас времени?"),
            ("Можно сделать потише?", "сделай потише?"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(interpret_voice(phrase).text, target)

    async def test_negation_and_information_never_trigger_adapters(self):
        for phrase in ("Пока не включай Форсаж", "А почему не работает? Не включай Форсаж",
                       "Включи Форсаж, но не сейчас", "Мне не нужно выключать телевизор",
                       "Я хочу посмотреть Форсаж, но не сейчас", "Оформить просмотр фильма Форсаж, но не сейчас"):
            with self.subTest(phrase=phrase):
                await self.say(phrase)
        self.assertIn("Ответ свободного чата", await self.say("О чём фильм Форсаж?"))
        self.assertEqual(self.played, [])
        self.session._music_command.assert_not_awaited()
        self.f.emby.execute.assert_not_awaited()

    def test_literal_note_and_unqualified_discussion_are_preserved(self):
        self.assertEqual(interpret_voice("Пожалуйста, запиши заметку не выключать фильтр, блин").text,
                         "запиши заметку не выключать фильтр, блин")
        self.assertEqual(interpret_voice("Хочу посмотреть что-нибудь в Эмби").text,
                         "Хочу посмотреть что-нибудь в Эмби")
        self.assertEqual(interpret_voice("Я хочу включить телевизор сам").text,
                         "Я хочу включить телевизор сам")

    async def test_compound_unplanned_actions_ask_before_any_change(self):
        self.assertIn("Какое выполнить первым?", await self.say("Включи Форсаж и выключи телевизор"))
        self.assertIn("Какое выполнить первым?", await self.say("Хочу посмотреть Форсаж, потом запусти пылесос"))
        self.assertEqual(self.played, [])
        self.f.emby.execute.assert_not_awaited()
        self.session.svc.vacuum.execute.assert_not_awaited()
        self.assertEqual(self.model, [])

    async def test_unhandled_device_request_clarifies_without_chat(self):
        response = await self.say("Сделай что-нибудь с лотком")
        self.assertIn("какое действие нужно", response)
        self.session.svc.lotok.clean.assert_not_awaited()
        self.assertEqual(self.model, [])
