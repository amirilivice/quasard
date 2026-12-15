"""Раунд 35: «хочу посмотреть»/«давай посмотрим» как команда запуска серии в Emby.

Запуск: точное название + сезон и серия (запятые/без, цифры/слова) — ровно один
обращение к выбранной сессии. Рекомендация, вопрос и отрицание запуском не являются.
Мок-адаптеры, временные данные; живые ТВ/Emby не вызываются.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

from alice_server.emby import Emby
from alice_server.emby_commands import match

PHRASES = ("хочу посмотреть Клинику, одиннадцатый сезон, девятую серию",
           "хочу посмотреть Клинику одиннадцатый сезон девятую серию",
           "хочу посмотреть Клинику 11 сезон 9 серию",
           "давай посмотрим Клинику 11 сезон 9 серию",
           "давай посмотрим Клинику, 11 сезон, 9 серию",
           "Запусти Клинику на девятой серии одиннадцатого сезона",
           "Хочу девятую серию Клиники из одиннадцатого сезона",
           "Включи Клинику, с 11-го сезона 9-ю серию",
           "Поставь Клинику: сезон 11, серия 9")


AVAILABILITY_FORMS = (
    "Проверь, есть ли 9-я серия 11-го сезона Клиники",
    "Посмотри, есть ли девятая серия одиннадцатого сезона Клиники в Emby",
    "Подскажи, где посмотреть девятую серию одиннадцатого сезона Клиники",
    "Можно ли посмотреть девятую серию одиннадцатого сезона Клиники?",
    "Найдётся ли девятая серия одиннадцатого сезона Клиники?",
    "Алиса, проверь-ка, есть ли в Emby 9-я серия 11-го сезона Клиники",
    "Узнай, пожалуйста, есть ли 9 серия 11 сезона Клиники",
)

SEASON_FORMS = (
    "Какие сезоны Клиники есть в Emby?",
    "Сколько сезонов Клиники в библиотеке Emby?",
    "Покажи список сезонов Клиники в Emby",
    "Алиса, посмотри, какие сезоны в Эмби есть у сериала Клиника",
    "Перечисли сезоны сериала Клиника из каталога Эмби",
)


class WantPlayParseTests(unittest.TestCase):
    def test_want_phrases_become_episode_commands(self):
        for text in PHRASES:
            with self.subTest(text=text):
                cmd = match(text)
                self.assertIsNotNone(cmd)
                self.assertEqual((cmd.action, cmd.season, cmd.episode), ("episode", 11, 9))
                self.assertNotIn("посмотреть", cmd.title)
                self.assertNotIn("хочу", cmd.title)

    def test_polite_questions_type_check_without_guessing(self):
        from alice_server.emby_commands import availability_question
        for phrase in AVAILABILITY_FORMS:
            with self.subTest(phrase=phrase):
                cmd = availability_question(phrase)
                self.assertIsNotNone(cmd)
                self.assertEqual((cmd.action, cmd.season, cmd.episode), ("find", 11, 9))
                self.assertIn(cmd.title, {"клиники", "клинику"})
        for phrase in ("включи Клинику 11 сезон 9 серия",
                       "запиши заметку проверь есть ли 9 серия 11 сезона Клиники",
                       "если есть 9 серия 11 сезона Клиники включи ее",
                       "проверь есть ли 9 серия 11 сезона Клиники и включи ее",
                       "проверь есть ли Клиника", "где посмотреть единственную серию Клиники",
                       "я обсуждаю есть ли 9 серия 11 сезона Клиники"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(availability_question(phrase))

    def test_season_listing_requires_explicit_catalogue(self):
        from alice_server.emby_commands import season_catalog_question
        for phrase in SEASON_FORMS:
            with self.subTest(phrase=phrase):
                cmd = season_catalog_question(phrase)
                self.assertIsNotNone(cmd)
                self.assertEqual((cmd.action, cmd.kind, cmd.season, cmd.episode), ("seasons", "Series", 0, 0))
                self.assertIn(cmd.title, {"клиники", "клиника"})
        for phrase in ("Сколько сезонов Клиники", "Перечисли сезоны Клиники на Кинопоиске",
                       "Назови сезоны в Emby", "Какие сезоны этого сериала в Emby",
                       "Запиши заметку какие сезоны Клиники есть в Emby",
                       "Какие сезоны Клиники в Emby а потом включи девятый",
                       "Включи 11 сезон 9 серия Клиники в Emby"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(season_catalog_question(phrase))

    def test_prepositions_are_not_part_of_the_title(self):
        for phrase in ("Запусти Клинику на девятой серии одиннадцатого сезона",
                       "Включи Клинику, с 11-го сезона 9-ю серию",
                       "Поставь Клинику: сезон 11, серия 9"):
            with self.subTest(phrase=phrase):
                self.assertEqual(match(phrase).title, "клинику")
        command = match("Найди девятую серию из одиннадцатого сезона Клиники, но не включай")
        self.assertEqual((command.action, command.title, command.season, command.episode),
                         ("find", "клиники", 11, 9))

    def test_non_commands_stay_unrouted(self):
        from alice_server import media_followup
        for text in ("хочу посмотреть что-нибудь смешное",
                     "где посмотреть Клинику?",
                     "не хочу смотреть Клинику",
                     "хочу посмотреть Клинику",
                     "хочу девятую серию Клиники",
                     "хочу поговорить про девятую серию 11 сезона Клиники",
                     "пока не включай девятую серию одиннадцатого сезона Клиники"):
            with self.subTest(text=text):
                self.assertIsNone(match(text))
                self.assertIsNone(match(text, active=True))
                self.assertIsNone(media_followup.selectors(text))


class WantPlayE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tests.test_emby_suggest as ex
        self.fixture = ex.SuggestE2ETests()
        await self.fixture.asyncSetUp()
        self.addCleanup(self.fixture.tmp.cleanup)
        self.addAsyncCleanup(self.fixture.a.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        emby = Emby()
        emby.account = Path(self.temp.name) / "account.json"
        emby.account.write_text(json.dumps(
            {"user_id": "tv", "device_internal_id": 51, "tv_ip": "192.0.2.1"}))
        emby.tv.ensure_emby = AsyncMock(return_value=False)
        emby.tv.restart_emby = AsyncMock()
        emby.find = AsyncMock(return_value={"Id": "series", "Name": "Клиника", "Type": "Series"})
        self.posts = []
        episodes = [{"Id": f"s{s}e1", "ParentIndexNumber": s, "IndexNumber": 1}
                     for s in range(1, 9)]
        episodes.append({"Id": "s10e1", "ParentIndexNumber": 10, "IndexNumber": 1})
        for e in range(1, 9):
            episodes.append({"Id": f"s11e{e}", "ParentIndexNumber": 11, "IndexNumber": e})
        episodes.append({"Id": "s11e9", "ParentIndexNumber": 11, "IndexNumber": 9})

        self.play_started = False

        async def request(method, path, **kwargs):
            if method == "POST":
                self.posts.append((path, kwargs.get("body")))
                if path.endswith("/Playing"):
                    self.play_started = True
                return {}
            if method == "GET" and path == "/Users/tv/Items":
                return {"Items": [{"Id": "series", "Name": "Клиника", "Type": "Series"}]}
            if path == "/Shows/NextUp":
                return {"Items": []}
            if path == "/Shows/series/Episodes":
                return {"Items": episodes}
            if path == "/Sessions":
                session = {"Id": "home", "InternalDeviceId": 51, "RemoteEndPoint": "192.0.2.1",
                           "UserId": "tv", "SupportsRemoteControl": True,
                           "LastActivityDate": datetime.now(timezone.utc).isoformat()}
                if self.play_started:
                    session["NowPlayingItem"] = {"Id": "s11e9"}
                    session["PlayState"] = {"IsPaused": False, "PositionTicks": 0, "PlaybackRate": 1}
                return [session]
            raise AssertionError((method, path))
        emby._request = AsyncMock(side_effect=request)
        self.fixture.s.svc.emby = emby
        self.emby = emby

    async def test_want_phrase_addresses_s11e9_once(self):
        for phrase in ("Хочу посмотреть Клинику, одиннадцатый сезон, девятую серию",
                       "Давай посмотрим Клинику 11 сезон 9 серию",
                       "Запусти Клинику на девятой серии одиннадцатого сезона",
                       "Хочу девятую серию Клиники из одиннадцатого сезона",
                       "Включи Клинику, с 11-го сезона 9-ю серию",
                       "Поставь Клинику: сезон 11, серия 9"):
            with self.subTest(phrase=phrase):
                self.posts.clear()
                self.play_started = False
                await self.fixture.answer(phrase)
                plays = [p for p in self.posts if p[0].endswith("/Playing")]
                self.assertEqual(len(plays), 1)
                self.assertEqual(plays[0][1]["ItemIds"], ["s11e9"])
                self.assertIn("сезон 11, серия 9", self.fixture.said())


    async def test_lookup_with_explicit_negation_does_not_play(self):
        await self.fixture.answer("Найди девятую серию из одиннадцатого сезона Клиники, но не включай")
        self.assertEqual(self.posts, [])
        self.assertFalse(self.play_started)
        self.assertIn("11 сезон, 9 серия", self.fixture.said())
        requests = self.emby._request.await_args_list
        self.assertTrue(requests and all(c.args[0] == "GET" for c in requests))
        self.assertTrue(any(c.kwargs.get("params", {}).get("SearchTerm") == "клиники" for c in requests))
        self.emby.tv.ensure_emby.assert_not_called()
        self.emby.tv.restart_emby.assert_not_called()


    async def test_availability_reads_local_numbering_without_arming_play(self):
        self.fixture.a.store.set_setting("speaker", "last_domain", "music")
        for phrase in ("Скажи, есть ли девятая серия одиннадцатого сезона Клиники",
                       "Где найти 9-ю серию 11-го сезона Клиники?",
                       "Где посмотреть Клинику: сезон 11, серия 9?", *AVAILABILITY_FORMS):
            with self.subTest(phrase=phrase):
                self.fixture.s.spoken.clear()
                self.emby._request.reset_mock()
                await self.fixture.answer(phrase)
                self.assertIn("9 серия 11 сезона", self.fixture.said())
                self.assertNotIn("Что включить", self.fixture.said())
                self.assertEqual(self.posts, [])
                self.assertFalse(self.play_started)
                self.assertFalse(self.emby.last_choices)
                self.assertFalse(self.fixture.a.store.context("speaker").get("pending"))
                self.assertEqual(self.fixture.a.store.setting("speaker", "last_domain"), "music")
                calls = self.emby._request.await_args_list
                self.assertTrue(calls and all(c.args[0] == "GET" for c in calls))
        self.emby.tv.ensure_emby.assert_not_called()
        self.emby.tv.restart_emby.assert_not_called()

    async def test_availability_disarms_an_old_media_choice(self):
        self.fixture.a.store.set_context("speaker", pending="media_choice", dialog="sess",
                                         choices=[{"Name": "Другая запись", "Id": "other", "Type": "Movie"}])
        await self.fixture.answer("Скажи, есть ли 9 серия 11 сезона Клиники")
        self.assertFalse(self.fixture.a.store.context("speaker").get("pending"))
        self.assertEqual(self.posts, [])
        self.emby.tv.ensure_emby.assert_not_called()

    async def test_availability_reports_missing_and_unavailable_differently(self):
        self.fixture.s.spoken.clear()
        await self.fixture.answer("Скажи, есть ли 19 серия 11 сезона Клиники")
        self.assertIn("такой записи в каталоге нет", self.fixture.said())
        self.fixture.s.spoken.clear()
        self.emby._request = AsyncMock(side_effect=OSError("test catalogue down"))
        await self.fixture.answer("Скажи, есть ли 9 серия 11 сезона Клиники")
        self.assertIn("Не удалось проверить каталог Emby", self.fixture.said())
        self.assertNotIn("такой записи в каталоге нет", self.fixture.said())
        self.assertFalse(self.play_started)
        self.assertEqual(self.posts, [])


    async def test_season_list_uses_local_numbers_without_arming_playback(self):
        self.fixture.a.store.set_setting("speaker", "last_domain", "music")
        self.fixture.a.store.set_context("speaker", pending="media_choice", dialog="sess",
                                         choices=[{"Name": "Другая запись", "Id": "other", "Type": "Movie"}])
        last = self.emby.last_series = {"Id": "previous", "Name": "Предыдущий сериал"}
        for phrase in SEASON_FORMS:
            with self.subTest(phrase=phrase):
                self.fixture.s.spoken.clear()
                self.emby._request.reset_mock()
                await self.fixture.answer(phrase)
                self.assertIn("всего 10", self.fixture.said())
                self.assertIn("1, 2, 3, 4, 5, 6, 7, 8, 10, 11", self.fixture.said())
                self.assertEqual(self.posts, [])
                self.assertTrue(all(c.args[0] == "GET" and not c.args[1].startswith("/Sessions")
                                    for c in self.emby._request.await_args_list))
                self.assertIs(self.emby.last_series, last)
                self.assertFalse(self.emby.last_choices)
                self.assertFalse(self.fixture.a.store.context("speaker").get("pending"))
                self.assertEqual(self.fixture.a.store.setting("speaker", "last_domain"), "music")
        self.emby.tv.ensure_emby.assert_not_called()
        self.emby.tv.restart_emby.assert_not_called()

    async def test_season_list_deduplicates_and_excludes_virtual_episodes(self):
        from alice_server.emby_commands import season_catalog_question
        cmd = season_catalog_question("Какие сезоны Клиники есть в Emby?")
        rows = [{"Id": "s10e1", "ParentIndexNumber": 10, "IndexNumber": 1},
                {"Id": "s10e1copy", "ParentIndexNumber": 10, "IndexNumber": 1},
                {"Id": "s11e9", "ParentIndexNumber": 11, "IndexNumber": 9},
                {"Id": "s14e1", "ParentIndexNumber": 14, "IndexNumber": 1, "IsMissing": True},
                {"Id": "s15e1", "ParentIndexNumber": 15, "IsVirtualUnaired": True},
                {"Id": "s16e1", "ParentIndexNumber": 16, "IsVirtualItem": True},
                {"Id": "special", "ParentIndexNumber": 0},
                {"Id": "unknown"}, {"Id": "bool", "ParentIndexNumber": True},
                {"Id": "negative", "ParentIndexNumber": -2}]
        async def request(method, path, **kwargs):
            self.assertEqual(method, "GET")
            if path == "/Users/tv/Items":
                return {"Items": [{"Id": "series", "Name": "Клиника", "Type": "Series"}]}
            self.assertEqual(path, "/Shows/series/Episodes")
            return {"Items": rows}
        self.emby._request = AsyncMock(side_effect=request)
        reply = await self.emby.inspect_episode(cmd)
        self.assertIn("(всего 2): 10, 11.", reply)
        self.assertIn("Есть спецвыпуски.", reply)
        self.assertNotIn("14", reply)
        rows.clear()
        rows.append({"Id": "unknown"})
        reply = await self.emby.inspect_episode(cmd)
        self.assertIn("не нашла доступных нумерованных сезонов", reply)

    async def test_season_list_asks_about_same_title_instead_of_guessing(self):
        from alice_server.emby_commands import season_catalog_question
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "old", "Name": "Клиника", "ProductionYear": 2001, "Type": "Series"},
            {"Id": "new", "Name": "Клиника", "ProductionYear": 2026, "Type": "Series"},
        ]})
        cmd = season_catalog_question("Сколько сезонов Клиники в Emby?")
        reply = await self.emby.inspect_episode(cmd)
        self.assertIn("Уточни год", reply)
        self.emby._request.assert_awaited_once()
        self.assertIn("2001, 2026", reply)
        self.assertEqual(self.emby._request.await_args.args, ("GET", "/Users/tv/Items"))
        self.assertFalse(self.emby.last_choices)

    async def test_season_list_never_invents_partial_match_or_incomplete_count(self):
        from alice_server.emby_commands import season_catalog_question
        cmd = season_catalog_question("Какие сезоны Клиники есть в Emby?")
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "partial", "Name": "Клиника: приключения", "Type": "Series"},
        ]})
        reply = await self.emby.inspect_episode(cmd)
        self.assertIn("проверь название", reply)
        self.assertTrue(all(c.args == ("GET", "/Users/tv/Items") for c in self.emby._request.await_args_list))
        self.emby._request = AsyncMock(side_effect=[
            {"Items": [{"Id": "series", "Name": "Клиника", "Type": "Series"}]},
            {"Items": [{"Id": "s11e9", "ParentIndexNumber": 11}], "TotalRecordCount": 17},
        ])
        reply = await self.emby.inspect_episode(cmd)
        self.assertIn("Не удалось получить полный список", reply)
        self.assertNotIn("всего", reply)
        self.emby._request = AsyncMock(side_effect=OSError("test catalogue down"))
        reply = await self.emby.inspect_episode(cmd)
        self.assertIn("Не удалось проверить каталог Emby", reply)





    async def test_execute_malformed_catalog_payload_is_spoken_failure(self):
        from alice_server.emby_commands import match as emby_match

        self.emby._request = AsyncMock(return_value=[{"Id": "x"}])
        cmd = emby_match("найди фильм Дюна")
        self.assertIsNotNone(cmd)
        reply = await self.emby.execute(cmd, "speaker")
        self.assertIn("Не удалось выполнить команду на телевизоре", reply)

    async def test_episode_choice_stale_context_is_spoken_and_cleared(self):
        import time as _time

        store = self.fixture.a.store
        store.set_context("speaker", pending="emby_episode", title="Клиника", item_id="x",
                          dialog="A", ts=_time.time() - 3600)
        ctx = store.context("speaker")
        reply = await self.fixture.a._episode_choice_reply(
            "speaker", "1 сезон 2 серия", "1 сезон 2 серия", ctx, "A")
        self.assertIn("устарел", reply.text)
        self.assertEqual(store.context("speaker"), {})

    def test_scenario_draft_stale_context_is_spoken_and_cleared(self):
        import time as _time

        store = self.fixture.a.store
        store.set_context("speaker", pending="scenario_draft", name="Вечер", steps=[],
                          dialog="A", ts=_time.time() - 3600)
        ctx = store.context("speaker")
        reply = self.fixture.a._scenario_draft_command("speaker", "сохрани сценарий", ctx, "A")
        self.assertIn("устарел", reply.text)
        self.assertEqual(store.context("speaker"), {})

    async def test_job_choice_cross_dialog_does_not_replay(self):
        import time as _time

        store = self.fixture.a.store
        jid = store.add_job("speaker", "timer", "Чай", _time.time() + 600, {})
        store.set_context("speaker", pending="job_choice", ids=[jid],
                          original="пауза таймер чай", dialog="A", ts=_time.time())
        await self.fixture.a.handle("speaker", "второй", dialog="B")
        self.assertEqual(store.job(jid, "speaker")["status"], "active")
        self.assertNotEqual(store.context("speaker").get("pending"), "job_choice")

    def test_media_followup_ttl_is_two_minutes(self):
        from alice_server import media_followup

        self.assertEqual(media_followup.TTL, 120)


    def test_quoted_title_with_and_music_still_plays(self):
        cmd = match("включи «Ночь и радио»", active=True)
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.action, "play")

    def test_film_song_title_find_strips_film_kind(self):
        cmd = match("найди фильм Песня моря")
        self.assertIsNotNone(cmd)
        self.assertEqual((cmd.action, cmd.kind), ("find", "Movie"))
        self.assertIn("песня", cmd.title)

    async def test_on_timeout_reports_tv_state(self):
        import asyncio as _asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from alice_server.emby import Emby
        from alice_server.emby_commands import Command

        emby = Emby.__new__(Emby)
        emby._command_lock = _asyncio.Lock()

        async def _timeout_session(wake=False, deadline=None):
            raise TimeoutError()

        emby.session = _timeout_session
        emby.tv = SimpleNamespace(power_state=AsyncMock(return_value="on"))
        reply = await emby.execute(Command("on"), "speaker")
        self.assertIn("Телевизор включён, но Emby не открылся", reply)
        self.assertIn("превышено время ожидания", reply)

    async def test_horoscope_pending_stale_does_not_bind(self):
        import time as _time

        store = self.fixture.a.store
        store.set_context("speaker", pending="horoscope_sign", dialog="A", ts=_time.time() - 3600)
        await self.fixture.a.handle("speaker", "Овен", dialog="A")
        self.assertNotEqual(store.context("speaker").get("pending"), "horoscope_sign")

    async def test_vacuum_room_cross_dialog_does_not_bind(self):
        import time as _time

        store = self.fixture.a.store
        store.set_context("speaker", pending="vacuum_room", mode="dry", dialog="A", ts=_time.time())
        await self.fixture.a.handle("speaker", "кухню", dialog="B")
        self.assertNotEqual(store.context("speaker").get("pending"), "vacuum_room")

if __name__ == "__main__":
    unittest.main()

class InspectTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_inspect_episode_timeout_returns_unavailable_reply(self):
        import asyncio as _asyncio
        from types import SimpleNamespace

        from alice_server.emby import Emby

        emby = Emby.__new__(Emby)
        emby.SEASON_EPISODES_BUDGET = 0.05

        async def slow(command, availability_only=True):
            await _asyncio.sleep(1)
            return "never"

        emby._search_episode = slow
        reply = await emby.inspect_episode(SimpleNamespace(action="availability_question"))
        self.assertIn("Не удалось проверить каталог Emby", reply)

class SessionDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_wake_with_past_deadline_times_out_immediately(self):
        import time as _time
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from alice_server.emby import Emby

        emby = Emby.__new__(Emby)
        emby.tv = SimpleNamespace(ensure_emby=AsyncMock(return_value=True))
        with self.assertRaises(TimeoutError):
            await emby.session(wake=True, deadline=_time.monotonic() - 1)

class ActiveForLogTests(unittest.TestCase):
    def test_active_for_corrupt_account_logs_and_returns_false(self):
        import tempfile
        from pathlib import Path

        from alice_server.emby import Emby

        emby = Emby.__new__(Emby)
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "account.json"
            bad.write_text("not json")
            emby.account = bad
            with self.assertLogs(level="WARNING"):
                self.assertFalse(emby.active_for("speaker"))

class EmbyMatchGuardTests(unittest.TestCase):
    def test_song_about_film_is_not_video_find(self):
        self.assertIsNone(match("найди песню про фильм Дюна"))

    def test_series_word_stripped_in_generic_play(self):
        cmd = match("включи серию Клиника", active=True)
        self.assertIsNotNone(cmd)
        self.assertEqual((cmd.action, cmd.title, cmd.kind), ("play", "клиника", "Series"))

    def test_domain_objects_not_generic_play(self):
        for text in ("запусти сценарий кино", "включи лоток", "включи погромче Земфира"):
            self.assertIsNone(match(text, active=True), text)

    def test_composite_with_music_falls_through_to_plan(self):
        self.assertIsNone(match("включи телевизор и музыку"))
        self.assertIsNone(match("включи фильм Дюна и музыку"))

    def test_what_now_playing_forms(self):
        self.assertEqual(match("что играет сейчас", active=True).action, "what")
        self.assertEqual(match("какой фильм сейчас играет", active=True).action, "what")
