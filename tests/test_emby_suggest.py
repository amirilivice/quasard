"""Раунд 17: подбор в Emby без запуска — типизированный запрос, локальная модель, закрытый список действий.

Сквозные проверки идут через имеющийся вход распознавания (UniproxySession._answer)
с моками: каталог Emby, локальная модель и телевизор не трогаются, ноль команд
управления до явной просьбы."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alice_server.assistant import Assistant
from alice_server.config import Config
from alice_server.emby import Emby
from alice_server.emby_commands import EmbyRequest, request as emby_request
from alice_server.emby_plan import typed_plan, validate
from alice_server.uniproxy import UniproxySession

CATALOG = {"Items": [
    {"Id": "a", "Name": "Прибытие", "Type": "Movie", "ProductionYear": 2016, "Genres": ["Sci-Fi", "Drama"]},
    {"Id": "b", "Name": "Марся", "Type": "Movie", "ProductionYear": 2019, "Genres": ["Drama"]},
    {"Id": "c", "Name": "Интерстеллар", "Type": "Movie", "ProductionYear": 2014, "Genres": ["Sci-Fi"]},
    {"Id": "d", "Name": "Чужие", "Type": "Movie", "ProductionYear": 1979, "Genres": ["Horror"]},
]}


class RequestParsingTests(unittest.TestCase):
    def test_evening_pick_without_launch(self):
        req = emby_request("Подбери что-нибудь в Эмби на вечер, но пока не включай")
        self.assertEqual((req.goal, req.deny_play, req.allow_action, req.mood),
                         ("suggest", True, False, "вечер"))

    def test_first_just_suggest_variants(self):
        req = emby_request("Хочу глянуть что-то в Эмби, сначала просто предложи варианты")
        self.assertEqual((req.goal, req.deny_play, req.allow_action), ("suggest", True, False))

    def test_kind_and_genre_preferences(self):
        self.assertEqual(emby_request("подбери фильм в эмби на вечер").kind, "Movie")
        self.assertEqual(emby_request("подбери сериал в эмби").kind, "Series")
        self.assertEqual(emby_request("предложи комедию в эмби").genre, "комедия")

    def test_explicit_play_verb_is_permission(self):
        req = emby_request("включи что-нибудь в эмби на вечер")
        self.assertEqual((req.deny_play, req.allow_action), (False, True))

    def test_concrete_title_defers_to_model(self):
        self.assertIsNone(emby_request("подбери фильм форсаж в эмби"))

    def test_without_emby_marker_no_request(self):
        self.assertIsNone(emby_request("подбери что-нибудь на вечер"))

    def test_generic_adjectives_are_typed_by_rules(self):
        req = emby_request("подбери что нибудь интересное в эмби")
        self.assertEqual((req.goal, req.deny_play), ("suggest", False))

    def test_other_commands_untouched(self):
        self.assertIsNone(emby_request("найди в эмби вторую серию одиннадцатого сезона клиники"))
        self.assertIsNone(emby_request("найди в эмби фильм про космос"))
        self.assertIsNone(emby_request("включи эмби"))


class PlanValidationTests(unittest.TestCase):
    phrase = "подбери что нибудь фоновенькое в эмби на вечерок"

    def test_valid_suggest(self):
        req = validate({"action": "suggest", "kind": "", "genre": "", "title": "",
                        "season": 0, "episode": 0, "no_play": False}, self.phrase)
        self.assertEqual((req.goal, req.allow_action), ("suggest", False))

    def test_play_action_out_of_closed_list(self):
        self.assertIsNone(validate({"action": "play", "title": ""}, self.phrase))

    def test_hallucinated_title_rejected(self):
        self.assertIsNone(validate({"action": "find", "title": "Форсаж"}, self.phrase))

    def test_verbatim_title_accepted(self):
        req = validate({"action": "find", "title": "Фоновенькое", "kind": "movie"},
                       "подбери фильм фоновенькое в эмби")
        self.assertEqual((req.goal, req.title, req.kind), ("find", "Фоновенькое", "Movie"))

    def test_invented_preferences_are_dropped(self):
        req = validate({"action": "suggest", "kind": "movie", "genre": "комедия",
                        "season": 3, "episode": 1}, "подбери что нибудь фоновенькое в эмби")
        self.assertEqual((req.kind, req.genre, req.season, req.episode), ("", "", 0, 0))

    def test_bad_values_rejected(self):
        base = {"action": "suggest"}
        self.assertIsNone(validate({**base, "season": True}, self.phrase))
        self.assertIsNone(validate({**base, "episode": "2"}, self.phrase))
        self.assertIsNone(validate({**base, "genre": "кримал"}, self.phrase))
        self.assertIsNone(validate({**base, "no_play": "нет"}, self.phrase))
        self.assertIsNone(validate({**base, "kind": "книга"}, self.phrase))
        self.assertIsNone(validate("не json", self.phrase))
        self.assertIsNone(validate(None, self.phrase))


class TypedPlanTests(unittest.IsolatedAsyncioTestCase):
    async def test_dead_endpoint_is_none(self):
        cfg = SimpleNamespace(plan_base_url="http://127.0.0.1:1/v1", plan_model="x", plan_timeout_s=2.0)
        self.assertIsNone(await typed_plan("подбери что нибудь в эмби", cfg))

    async def test_garbage_model_answer_is_none(self):
        cfg = SimpleNamespace(plan_base_url="http://x/v1", plan_model="m", plan_timeout_s=2.0)
        response = SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                   json=lambda: {"choices": [{"message": {"content": "{\"action\": \"play\"}"}}]})

        class FakeClient:
            def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None):
                return response

        with patch("alice_server.emby_plan.httpx.AsyncClient", lambda *a, **k: FakeClient()):
            self.assertIsNone(await typed_plan("подбери что нибудь в эмби", cfg))


class SuggestE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        account = Path(self.tmp.name) / "emby-account.json"
        account.write_text(json.dumps({"user_id": "u1", "device_internal_id": 51, "tv_ip": "192.168.200.33"}))
        emby = Emby()
        emby.account = account
        emby._request = AsyncMock(return_value=CATALOG)
        self.real_execute = emby.execute
        emby.execute = AsyncMock(return_value="Включаю: Марся.")
        emby.session = AsyncMock()
        emby.tv.ensure_emby = AsyncMock(return_value=False)
        emby.tv.restart_emby = AsyncMock()
        svc = SimpleNamespace(cfg=cfg, connections={}, emby=emby,
                              music=SimpleNamespace(enabled=False, sessions={}, player_states={}),
                              vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086", execute=AsyncMock()),
                              dialog=SimpleNamespace(reset=lambda d: None, stream=None))
        self.a = Assistant(svc)
        svc.assistant = self.a
        self.addAsyncCleanup(self.a.close)
        self.emby = emby
        s = UniproxySession.__new__(UniproxySession)
        s.device_id = "speaker"
        s.session_id = "sess"
        s.svc = svc
        s.cfg = SimpleNamespace(device=SimpleNamespace(timezone="Europe/Moscow"))
        s.spoken = []

        async def speak(ref, request_id, seq, it, directives, listen_on_question=False, **kw):
            s.spoken.extend([x async for x in it])
            s.spoken.append({"listen": kw.get("force_listen", listen_on_question)})

        s._speak_sentences = speak
        self.s = s

    def said(self):
        return " ".join(x for x in self.s.spoken if isinstance(x, str))

    def control_writes(self):
        return [c for c in self.emby._request.await_args_list if c.args[0] != "GET"]

    async def answer(self, text):
        await self.s._answer("ref", "req", 1, text)

    async def test_evening_pick_lists_three_and_launches_nothing(self):
        await self.answer("Подбери что-нибудь в Эмби на вечер, но пока не включай")
        text = self.said()
        for name in ("Прибытие", "Марся", "Интерстеллар"):
            self.assertIn(name, text)
        self.assertNotIn("Чужие", text)
        self.assertIn("не запускаю", text)
        self.assertEqual(self.control_writes(), [])
        paths = [c.args[1] for c in self.emby._request.await_args_list]
        self.assertTrue(paths and all(p.startswith("/Users/u1/Items") for p in paths))
        self.emby.execute.assert_not_called()
        self.emby.session.assert_not_called()
        self.emby.tv.ensure_emby.assert_not_called()
        ctx = self.a.store.context("speaker")
        self.assertEqual(ctx["pending"], "media_choice")
        self.assertEqual(ctx["dialog"], "sess")
        self.assertEqual(len(ctx["choices"]), 3)

    async def test_suggest_variants_phrase_denied(self):
        await self.answer("Хочу глянуть что-то в Эмби, сначала просто предложи варианты")
        self.assertIn("не запускаю", self.said())
        self.assertEqual(self.control_writes(), [])
        self.emby.execute.assert_not_called()

    async def test_paraphrases(self):
        cases = [("что посмотреть в эмби вечером", "Movie,Series"),
                 ("предложи что нибудь в эмби", "Movie,Series"),
                 ("давай посмотрим что нибудь в эмби но не запускай", "Movie,Series"),
                 ("подбери фильм в эмби на вечер", "Movie"),
                 ("подбери сериал в эмби", "Series")]
        for phrase, kinds in cases:
            with self.subTest(phrase=phrase):
                self.a.store.set_context("speaker")
                self.emby._request = AsyncMock(return_value=CATALOG)
                await self.answer(phrase)
                self.assertIn("В Эмби есть непросмотренное", self.said())
                params = self.emby._request.await_args.kwargs["params"]
                self.assertEqual(params["IncludeItemTypes"], kinds)
                self.assertEqual(params["IsPlayed"], "false")
                self.assertEqual(self.control_writes(), [])

    async def test_genre_preference_filters_catalog(self):
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "x", "Name": "Весёлая история", "Type": "Movie", "ProductionYear": 2020, "Genres": ["Comedy"]},
            {"Id": "y", "Name": "Тяжёлая драма", "Type": "Movie", "ProductionYear": 2018, "Genres": ["Drama"]},
        ]})
        await self.answer("подбери комедию в эмби на вечер")
        text = self.said()
        self.assertIn("Весёлая история", text)
        self.assertNotIn("Тяжёлая драма", text)

    async def test_play_verb_lists_but_waits_for_choice(self):
        await self.answer("включи что-нибудь в эмби на вечер")
        self.assertIn("Какой включить?", self.said())
        self.emby.execute.assert_not_called()
        self.assertEqual(self.control_writes(), [])

    async def test_model_plan_when_rules_cannot_type(self):
        with patch("alice_server.emby_plan.typed_plan",
                   AsyncMock(return_value=EmbyRequest(goal="suggest", mood="вечер"))) as plan:
            await self.answer("подбери мне что нибудь фоновенькое на вечерок в эмби")
        plan.assert_awaited_once()
        self.assertIn("В Эмби есть непросмотренное", self.said())
        self.assertIn("Какой включить?", self.said())

    async def test_denial_beats_model_assumption(self):
        model = EmbyRequest(goal="suggest", deny_play=False)
        with patch("alice_server.emby_plan.typed_plan", AsyncMock(return_value=model)):
            await self.answer("подбери фоновенькое в эмби на вечерок, только не включай пока")
        self.assertIn("не запускаю", self.said())
        self.assertEqual(self.control_writes(), [])
        self.emby.execute.assert_not_called()

    async def test_model_unavailable_is_honest_and_silent(self):
        with patch("alice_server.emby_plan.typed_plan", AsyncMock(return_value=None)):
            await self.answer("подбери мне что нибудь фоновенькое на вечерок в эмби")
        self.assertIn("Не смогла понять", self.said())
        self.emby._request.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_model_timeout_is_honest(self):
        with patch("alice_server.emby_plan.typed_plan", AsyncMock(side_effect=asyncio.TimeoutError)):
            await self.answer("подбери мне что нибудь фоновенькое на вечерок в эмби")
        self.assertIn("Не смогла понять", self.said())
        self.emby._request.assert_not_called()

    async def test_two_services_ask_instead_of_guessing(self):
        await self.answer("подбери что нибудь в эмби и музыку на вечер")
        self.assertIn("два сервиса", self.said())
        self.emby._request.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_unknown_device_is_honest(self):
        await self.answer("подбери что нибудь в эмби на проекторе")
        self.assertIn("не умею", self.said())
        self.emby._request.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_bare_ordinal_does_not_launch_but_explicit_request_does(self):
        await self.answer("Подбери что-нибудь в Эмби на вечер, но пока не включай")
        await self.answer("а второй?")
        self.assertIn("явной просьбы", self.said())
        self.emby.execute.assert_not_called()
        self.assertEqual(self.control_writes(), [])
        self.assertEqual(self.a.store.context("speaker")["pending"], "media_choice")
        await self.answer("включи второй")
        self.emby.execute.assert_awaited_once()
        command = self.emby.execute.await_args.args[0]
        self.assertEqual((command.action, command.item_id), ("play", "b"))

    async def test_correction_does_not_launch(self):
        await self.answer("подбери что нибудь в эмби на вечер")
        await self.answer("нет, лучше первый")
        self.assertIn("явной просьбы", self.said())
        self.emby.execute.assert_not_called()
        self.assertEqual(self.a.store.context("speaker")["pending"], "media_choice")

    async def test_foreign_dialog_list_is_stale(self):
        self.a.store.set_context("speaker", pending="media_choice",
                                 choices=[{"Id": "a", "Name": "Прибытие", "Type": "Movie"}], dialog="other")
        await self.answer("включи первый")
        self.assertIn("устарел", self.said())
        self.emby.execute.assert_not_called()
        self.assertEqual(self.a.store.context("speaker"), {})

    async def test_expired_list_is_not_used(self):
        self.a.store.set_context("speaker", pending="media_choice",
                                 choices=[{"Id": "a", "Name": "Прибытие", "Type": "Movie"}], dialog="sess")
        with self.a.store.db:
            self.a.store.db.execute("UPDATE context SET updated=?", (time.time() - 700,))
        reply = await self.a.handle("speaker", "включи первый", dialog="sess")
        self.assertIsNone(reply)
        self.emby.execute.assert_not_called()

    async def test_note_phrase_is_not_hijacked(self):
        await self.answer("запиши заметку что посмотреть в эмби")
        self.assertIn("Заметка сохранена", self.said())
        self.assertTrue(self.a.store.items("speaker", "note"))
        self.emby._request.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_music_phrase_is_not_hijacked(self):
        await self.answer("поставь музыку")
        self.assertIn("Музыка сейчас недоступна", self.said())
        self.emby._request.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_music_only_pick_is_not_emby(self):
        self.assertIsNone(await self.a.handle("speaker", "подбери музыку"))
        self.emby._request.assert_not_called()

    async def test_round15_find_phrases_still_route_to_emby(self):
        await self.answer("найди в эмби вторую серию одиннадцатого сезона клиники, не включай")
        await self.answer("найди в эмби фильм про космос")
        self.assertEqual(self.emby.execute.await_count, 2)
        first = self.emby.execute.await_args_list[0].args[0]
        self.assertEqual((first.action, first.season, first.episode, first.title), ("find", 11, 2, "клиники"))
        second = self.emby.execute.await_args_list[1].args[0]
        self.assertEqual((second.action, second.kind, second.title), ("find", "Movie", "космос"))

    async def test_model_find_uses_verbatim_title_read_only(self):
        self.emby.execute = self.real_execute
        self.emby._request = AsyncMock(return_value={
            "Items": [{"Id": "d", "Name": "Чужие", "Type": "Movie", "ProductionYear": 1979}]})
        with patch("alice_server.emby_plan.typed_plan",
                   AsyncMock(return_value=EmbyRequest(goal="find", title="чужие", kind="Movie"))):
            await self.answer("подбери мне чужие в эмби")
        text = self.said()
        self.assertIn("Чужие", text)
        self.assertEqual(self.control_writes(), [])
        paths = [c.args[1] for c in self.emby._request.await_args_list]
        self.assertTrue(all(p.startswith("/Users/u1/Items") for p in paths))
        ctx = self.a.store.context("speaker")
        self.assertEqual(ctx["pending"], "media_choice")
        self.assertEqual(ctx["media_command"], {"action": "find", "kind": "Movie"})


if __name__ == "__main__":
    unittest.main()