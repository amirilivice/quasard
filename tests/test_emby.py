import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from alice_server.emby import Command, Emby, TICKS, match


class EmbyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.emby = Emby()
        self.emby.account = Path(self.temp.name) / "account.json"
        self.emby.account.write_text(json.dumps({
            "user_id": "tv", "device_internal_id": 51, "tv_ip": "192.168.200.33",
        }))
        self.emby.tv.ensure_emby = AsyncMock(return_value=False)
        self.emby.tv.restart_emby = AsyncMock()
        self.emby._confirm = AsyncMock(return_value=True)
        self.session = {"Id": "home", "InternalDeviceId": 51, "RemoteEndPoint": "192.168.200.33",
                        "UserId": "tv", "SupportsRemoteControl": True,
                        "NowPlayingItem": {"Id": "movie", "Name": "Фильм", "RunTimeTicks": 600 * TICKS},
                        "PlayState": {"PositionTicks": 123 * TICKS, "CanSeek": True, "IsPaused": True}}

    async def test_only_configured_tv_can_be_controlled(self):
        other = dict(self.session, Id="remote", InternalDeviceId=99, RemoteEndPoint="188.94.35.23")
        self.assertIsNone(self.emby.select_session([other]))
        self.assertEqual(self.emby.select_session([other, self.session])["Id"], "home")
        changed_ip = dict(self.session, RemoteEndPoint="188.94.35.23")
        self.assertIsNone(self.emby.select_session([changed_ip]))

    async def test_wrong_profile_is_not_used_for_history(self):
        self.emby._request = AsyncMock(return_value=[dict(self.session, UserId="someone-else")])
        with self.assertRaisesRegex(RuntimeError, "профиль tv"):
            await self.emby.session()

    async def test_disconnected_command_channel_is_repaired_before_play(self):
        self.emby._request = AsyncMock(side_effect=[
            [dict(self.session, SupportsRemoteControl=False)] for _ in range(4)
        ] + [[dict(self.session, LastActivityDate=datetime.now(timezone.utc).isoformat())]])
        with patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock):
            result = await self.emby.session(wake=True)
        self.assertEqual(result["Id"], "home")
        self.emby.tv.restart_emby.assert_awaited_once()

    async def test_exact_film_title_wins_over_sequels(self):
        first = {"Id": "first", "Name": "Форсаж"}
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "second", "Name": "Форсаж 2"}, first,
        ]})
        self.assertEqual(await self.emby.find("форсаж", "Movie"), first)

    async def test_ambiguous_search_never_starts_random_video(self):
        self.emby.find = AsyncMock(return_value="Нашла несколько вариантов.")
        self.emby._request = AsyncMock()
        self.assertIn("несколько", await self.emby.play(Command("play", "название", "Movie")))
        self.emby._request.assert_not_called()
        self.emby.tv.ensure_emby.assert_not_called()

    async def test_series_uses_tv_history_and_resumes_next_unwatched(self):
        self.emby.find = AsyncMock(return_value={"Id": "series", "Name": "Сериал"})
        self.emby.session = AsyncMock(return_value=self.session)
        episodes = [{"Id": "done", "ParentIndexNumber": 1, "IndexNumber": 1, "UserData": {"Played": True}},
                    {"Id": "next", "ParentIndexNumber": 1, "IndexNumber": 2,
                     "UserData": {"Played": False, "PlaybackPositionTicks": 47 * TICKS}},
                    {"Id": "third", "ParentIndexNumber": 1, "IndexNumber": 3, "UserData": {"Played": False}},
                    {"Id": "special", "ParentIndexNumber": 0, "IndexNumber": 1, "UserData": {"Played": False}}]
        async def request(method, path, **kwargs):
            if path == "/Shows/NextUp":
                self.assertEqual(kwargs["params"]["UserId"], "tv")
                return {"Items": [{"Id": "next"}]}
            if path == "/Shows/series/Episodes":
                return {"Items": episodes}
            if path == "/Sessions":
                return [dict(self.session, NowPlayingItem={"Id": "next"},
                             LastActivityDate=datetime.now(timezone.utc).isoformat(),
                             PlayState={"PositionTicks": 47 * TICKS, "IsPaused": False})]
            return {}
        self.emby._request = AsyncMock(side_effect=request)
        with patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock):
            self.assertIn("Продолжаю", await self.emby.play(Command("play", "сериал", "Series")))
        self.emby._request.assert_any_await("POST", "/Sessions/home/Playing", body={
            "ItemIds": ["next", "third"], "PlayCommand": "PlayNow", "StartPositionTicks": 47 * TICKS,
        })

    async def test_seek_preserves_paused_position_and_clamps_to_track(self):
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock(return_value={})
        await self.emby.execute(Command("seek", value=-30), "speaker")
        self.emby._request.assert_awaited_with("POST", "/Sessions/home/Playing/Seek", body={"Command": "Seek", "SeekPositionTicks": 93 * TICKS})
        await self.emby.execute(Command("seek", value=-1000), "speaker")
        self.emby._request.assert_awaited_with("POST", "/Sessions/home/Playing/Seek", body={"Command": "Seek", "SeekPositionTicks": 0})
        await self.emby.execute(Command("seek", value=1000), "speaker")
        self.emby._request.assert_awaited_with("POST", "/Sessions/home/Playing/Seek", body={"Command": "Seek", "SeekPositionTicks": 599 * TICKS})

    async def test_seek_unavailable_does_not_send_command(self):
        self.session["PlayState"]["CanSeek"] = False
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock()
        self.assertIn("недоступна", await self.emby.execute(Command("seek", value=30), "speaker"))
        self.emby._request.assert_not_called()

    async def test_transport_targets_exact_session_and_remembers_tv(self):
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock(return_value={})
        await self.emby.execute(Command("pause"), "speaker")
        self.emby._request.assert_awaited_with("POST", "/Sessions/home/Playing/Pause", body={"Command": "Pause"})
        self.assertTrue(self.emby.active_for("speaker"))
        self.emby.target("speaker", False)
        self.assertFalse(self.emby.active_for("speaker"))

    async def test_resume_after_stop_uses_tv_unfinished_viewing(self):
        self.emby.session = AsyncMock(return_value=dict(self.session, NowPlayingItem={}))
        self.emby._request = AsyncMock(return_value={"Items": [{"Name": "Форсаж", "Type": "Movie"}]})
        self.emby.play = AsyncMock(return_value="Продолжаю: Форсаж.")
        result = await self.emby.execute(Command("resume"), "speaker")
        self.assertEqual(result, "Продолжаю: Форсаж.")
        self.emby.play.assert_awaited_once_with(Command("play", "форсаж", "Movie"))
        self.assertTrue(self.emby.active_for("speaker"))

    async def test_unconfirmed_stop_is_never_reported_as_stopped(self):
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock(return_value={})
        self.emby._confirm.return_value = False
        answer = await self.emby.execute(Command("stop"), "speaker")
        self.assertIn("не подтвердил", answer)
        self.assertNotEqual(answer, "Просмотр остановлен.")

    async def test_running_position_accounts_for_report_age(self):
        current = dict(self.session, LastActivityDate=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                       PlayState={"PositionTicks": 100 * TICKS, "IsPaused": False, "PlaybackRate": 1.5})
        with patch("alice_server.emby.time.time", return_value=1004):
            self.assertEqual(self.emby._position(current), 106 * TICKS)
        current["PlayState"]["IsPaused"] = True
        self.assertEqual(self.emby._position(current), 100 * TICKS)

    async def test_stream_number_selects_audio_not_video_index(self):
        self.session["NowPlayingItem"]["MediaStreams"] = [
            {"Type": "Video", "Index": 0}, {"Type": "Audio", "Index": 1, "Language": "rus"},
            {"Type": "Audio", "Index": 4, "Language": "eng"},
        ]
        self.session["SupportedCommands"] = ["SetAudioStreamIndex"]
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock(return_value={})
        await self.emby.execute(Command("audio_index", value=2), "speaker")
        self.emby._request.assert_awaited_once_with("POST", "/Sessions/home/Command", body={"Name": "SetAudioStreamIndex", "Arguments": {"Index": "4"}})

    async def test_same_paused_film_resumes_without_restarting_queue(self):
        self.emby.find = AsyncMock(return_value={"Id": "movie", "Name": "Фильм", "UserData": {"PlaybackPositionTicks": 99 * TICKS}})
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock(return_value={})
        self.assertIn("Продолжаю", await self.emby.play(Command("play", "фильм", "Movie")))
        self.emby._request.assert_awaited_once_with("POST", "/Sessions/home/Playing/Unpause", body={"Command": "Unpause"})

    async def test_previous_episode_before_queue_comes_from_catalog(self):
        self.session["NowPlayingItem"] = {"Id": "e2", "SeriesId": "series", "SeriesName": "Тест", "ParentIndexNumber": 1, "IndexNumber": 2}
        self.session.update(PlaylistLength=3, PlaylistIndex=0)
        self.emby.session = AsyncMock(return_value=self.session)
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "e1", "ParentIndexNumber": 1, "IndexNumber": 1},
            {"Id": "e2", "ParentIndexNumber": 1, "IndexNumber": 2},
        ]})
        self.emby.play = AsyncMock(return_value="Включаю: Тест.")
        await self.emby.execute(Command("prev"), "speaker")
        self.emby.play.assert_awaited_once_with(Command("episode", kind="Series", season=1, episode=1, from_start=True))

    async def test_tv_volume_uses_native_sound_without_emby_session(self):
        self.emby.tv.sound = AsyncMock(return_value=16)
        self.emby.session = AsyncMock()
        self.assertEqual(await self.emby.execute(Command("volume", value=16), "speaker"), "Громкость телевизора 16.")
        self.emby.tv.sound.assert_awaited_once_with("volume", 16)
        self.emby.session.assert_not_called()

    async def test_restart_command_restarts_tv_app(self):
        answer = await self.emby.execute(Command("restart"), "speaker")
        self.emby.tv.restart_emby.assert_awaited_once()
        self.assertEqual(answer, "Перезапускаю Emby на телевизоре.")

    async def test_input_switch_refusal_touches_no_device(self):
        self.emby._request = AsyncMock()
        self.emby.tv.remote = AsyncMock()
        answer = await self.emby.execute(Command("input"), "speaker")
        self.assertIn("не умею", answer)
        self.emby._request.assert_not_called()
        self.emby.tv.remote.assert_not_called()

    async def test_find_lists_up_to_three_without_playing(self):
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "1", "Name": "Интерстеллар", "Type": "Movie", "ProductionYear": 2014},
            {"Id": "2", "Name": "Марся", "Type": "Movie", "ProductionYear": 2019},
            {"Id": "3", "Name": "Прибытие", "Type": "Movie", "ProductionYear": 2016},
            {"Id": "4", "Name": "Дюна", "Type": "Movie", "ProductionYear": 2021},
        ]})
        self.emby.session = AsyncMock()
        answer = await self.emby.execute(Command("find", "космос", "Movie"), "speaker")
        self.assertEqual(len(self.emby.last_choices), 3)
        self.assertIn("Интерстеллар", answer)
        self.assertIn("2014", answer)
        self.assertIn("фильм", answer)
        self.assertNotIn("Дюна", answer)
        self.assertTrue(answer.rstrip().endswith("?"))
        self.emby.session.assert_not_called()
        paths = [c.args[1] for c in self.emby._request.await_args_list]
        self.assertTrue(paths and all(p.startswith("/Users/tv/Items") for p in paths))

    async def test_find_empty_is_honest_and_disclaims_plot_search(self):
        self.emby._request = AsyncMock(return_value={"Items": []})
        answer = await self.emby.execute(Command("find", "космос", "Movie"), "speaker")
        self.assertIn("ничего не нашлось", answer)
        self.assertIn("названию", answer)
        self.assertEqual(self.emby.last_choices, [])

    async def test_find_failure_is_not_reported_as_empty(self):
        self.emby._request = AsyncMock(side_effect=httpx.HTTPError("boom"))
        answer = await self.emby.execute(Command("find", "космос", "Movie"), "speaker")
        self.assertIn("Не удалось", answer)
        self.assertNotIn("ничего не нашлось", answer)

    async def test_selection_by_id_plays_exact_item_without_find(self):
        fresh = datetime.now(timezone.utc).isoformat()
        self.emby.find = AsyncMock()
        self.emby.session = AsyncMock(return_value=dict(self.session, NowPlayingItem={}))
        self.emby._request = AsyncMock(side_effect=[
            {"Id": "abc", "Name": "Форсаж", "Type": "Movie", "UserData": {}},
            {},
            [dict(self.session, NowPlayingItem={"Id": "abc", "Name": "Форсаж"},
                  LastActivityDate=fresh, PlayState={"PositionTicks": 0, "IsPaused": False})],
        ])
        with patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock):
            answer = await self.emby.execute(Command("play", item_id="abc", kind="Movie"), "speaker")
        self.emby.find.assert_not_called()
        self.assertIn("Включаю", answer)
        self.assertEqual(self.emby._request.await_args_list[0].args, ("GET", "/Users/tv/Items/abc"))

    async def test_on_reports_partial_success_when_tv_on_but_emby_lost(self):
        self.emby.session = AsyncMock(side_effect=RuntimeError("Emby на телевизоре потерял канал управления."))
        self.emby.tv.power_state = AsyncMock(return_value="on")
        answer = await self.emby.execute(Command("on"), "speaker")
        self.assertIn("Телевизор включён", answer)
        self.assertIn("но Emby не открылся", answer)
        self.assertFalse(self.emby.active_for("speaker"))

    async def test_on_failure_when_tv_off_is_not_partial(self):
        self.emby.session = AsyncMock(side_effect=RuntimeError("не отвечает"))
        self.emby.tv.power_state = AsyncMock(return_value="standby")
        answer = await self.emby.execute(Command("on"), "speaker")
        self.assertNotIn("Телевизор включён", answer)

    async def test_find_strips_trailing_year_and_filters_by_it(self):
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "1", "Name": "Интерстеллар", "Type": "Movie", "ProductionYear": 2014},
            {"Id": "2", "Name": "Интерстеллар 2010", "Type": "Movie", "ProductionYear": 2010},
        ]})
        answer = await self.emby.execute(Command("find", "интерстеллар 2014 года", "Movie"), "speaker")
        params = self.emby._request.await_args.kwargs["params"]
        self.assertEqual(params["SearchTerm"], "интерстеллар")
        self.assertIn("2014", answer)
        self.assertNotIn("2010", answer)
        self.assertEqual(len(self.emby.last_choices), 1)

    async def test_episode_search_reads_pair_without_playing(self):
        # Синтетика: локальная пара S11E02 (ParentIndexNumber/IndexNumber),
        # внешняя нумерация в названии (S01E02) специально не совпадает.
        self.emby.tv.power_state = AsyncMock(return_value="standby")
        self.emby.session = AsyncMock()
        self.emby._request = AsyncMock(side_effect=[
            {"Items": [{"Id": "s1", "Name": "Клиника", "ProductionYear": 2015}]},
            {"Items": [
                {"Id": "e1", "Name": "Клиника S01E01", "Type": "Episode", "ParentIndexNumber": 11, "IndexNumber": 1},
                {"Id": "e2", "Name": "Клиника S01E02", "Type": "Episode", "ParentIndexNumber": 11, "IndexNumber": 2},
                {"Id": "e3", "Name": "Клиника 12x01", "Type": "Episode", "ParentIndexNumber": 12, "IndexNumber": 1},
            ]},
        ])
        answer = await self.emby.execute(Command("find", "клиники", "Series", season=11, episode=2), "speaker")
        self.assertIn("Клиника S01E02", answer)
        self.assertIn("11 сезон", answer)
        self.assertIn("2 серия", answer)
        self.assertTrue(answer.rstrip().endswith("?"))
        self.assertEqual([c["Id"] for c in self.emby.last_choices], ["e2"])
        calls = self.emby._request.await_args_list
        self.assertEqual([c.args[0] for c in calls], ["GET", "GET"])
        self.assertEqual(calls[0].args[1], "/Users/tv/Items")
        self.assertEqual(calls[1].args[1], "/Shows/s1/Episodes")
        self.assertEqual(calls[1].kwargs["params"]["UserId"], "tv")
        self.assertEqual(calls[1].kwargs["params"]["IsVirtualUnaired"], "false")
        self.emby.session.assert_not_called()
        self.emby.tv.ensure_emby.assert_not_called()
        self.emby.tv.power_state.assert_not_called()
        self.emby.tv.restart_emby.assert_not_called()

    async def test_episode_search_duplicate_names_ask_for_year(self):
        self.emby._request = AsyncMock(return_value={"Items": [
            {"Id": "a", "Name": "Клиника", "ProductionYear": 2015},
            {"Id": "b", "Name": "Клиника", "ProductionYear": 2019},
        ]})
        answer = await self.emby.execute(Command("find", "клиники", "Series", season=11, episode=2), "speaker")
        self.assertIn("2015", answer)
        self.assertIn("2019", answer)
        self.assertIn("год", answer)
        self.assertEqual(self.emby._request.await_count, 1, "дубли не должны вести к поиску серии")
        self.assertEqual(self.emby.last_choices, [])

    async def test_episode_search_year_in_query_resolves_duplicate(self):
        self.emby.session = AsyncMock()
        self.emby._request = AsyncMock(side_effect=[
            {"Items": [
                {"Id": "a", "Name": "Клиника", "ProductionYear": 2015},
                {"Id": "b", "Name": "Клиника", "ProductionYear": 2019},
            ]},
            {"Items": [{"Id": "e", "Name": "Клиника S01E02", "Type": "Episode",
                        "ParentIndexNumber": 11, "IndexNumber": 2}]},
        ])
        answer = await self.emby.execute(Command("find", "клиники 2019", "Series", season=11, episode=2), "speaker")
        self.assertEqual(self.emby._request.await_args_list[0].kwargs["params"]["SearchTerm"], "клиники")
        self.assertIn("Клиника S01E02", answer)
        self.assertEqual([c["Id"] for c in self.emby.last_choices], ["e"])
        self.emby.session.assert_not_called()

    async def test_episode_search_virtual_or_missing_entry_is_not_claimed(self):
        self.emby._request = AsyncMock(side_effect=[
            {"Items": [{"Id": "s1", "Name": "Клиника", "ProductionYear": 2015}]},
            {"Items": [{"Id": "v", "Name": "Клиника S01E02", "Type": "Episode", "ParentIndexNumber": 11,
                        "IndexNumber": 2, "IsVirtualItem": True}]},
            {"Items": [{"Id": "s1", "Name": "Клиника", "ProductionYear": 2015}]},
            {"Items": []},
        ])
        answer = await self.emby.execute(Command("find", "клиники", "Series", season=11, episode=2), "speaker")
        self.assertIn("такой записи", answer)
        self.assertNotIn("Нашла:", answer)
        self.assertEqual(self.emby.last_choices, [])
        answer = await self.emby.execute(Command("find", "клиники", "Series", season=11, episode=2), "speaker")
        self.assertIn("такой записи", answer)
        self.assertEqual([c.args[0] for c in self.emby._request.await_args_list], ["GET"] * 4)

    async def test_episode_search_failure_is_not_reported_as_empty(self):
        self.emby._request = AsyncMock(side_effect=httpx.HTTPError("boom"))
        answer = await self.emby.execute(Command("find", "клиники", "Series", season=11, episode=2), "speaker")
        self.assertIn("Не удалось", answer)
        self.assertNotIn("такой записи", answer)

    async def test_episode_only_ambiguity_asks_for_season(self):
        self.emby._request = AsyncMock(side_effect=[
            {"Items": [{"Id": "s1", "Name": "Клиника", "ProductionYear": 2015}]},
            {"Items": [
                {"Id": "a", "Name": "A", "Type": "Episode", "ParentIndexNumber": 11, "IndexNumber": 2},
                {"Id": "b", "Name": "B", "Type": "Episode", "ParentIndexNumber": 12, "IndexNumber": 2},
            ]},
        ])
        answer = await self.emby.execute(Command("find", "клиники", "Series", episode=2), "speaker")
        self.assertIn("сезонах", answer)
        self.assertIn("11", answer)
        self.assertIn("12", answer)
        self.assertEqual(self.emby.last_choices, [])

    async def test_season_only_asks_for_episode_number(self):
        self.emby._request = AsyncMock(side_effect=[
            {"Items": [{"Id": "s1", "Name": "Клиника", "ProductionYear": 2015}]},
            {"Items": [{"Id": f"e{i}", "Name": f"E{i}", "Type": "Episode",
                        "ParentIndexNumber": 11, "IndexNumber": i} for i in (1, 2, 3)]},
        ])
        answer = await self.emby.execute(Command("find", "клиники", "Series", season=11), "speaker")
        self.assertIn("3 серии", answer)
        self.assertIn("номер", answer)
        self.assertEqual(self.emby.last_choices, [])

    async def test_resume_reads_continue_watching_not_next_up(self):
        paths = []

        async def record(method, path, *, params=None, body=None):
            paths.append(path)
            if path == "/Sessions":
                return [dict(self.session, NowPlayingItem={})]
            if path.endswith("/Items/Resume"):
                return {"Items": [{"Name": "Форсаж", "Type": "Movie"}]}
            return {}

        self.emby._request = AsyncMock(side_effect=record)
        self.emby.play = AsyncMock(return_value="Продолжаю: Форсаж.")
        result = await self.emby.execute(Command("resume"), "speaker")
        self.assertEqual(result, "Продолжаю: Форсаж.")
        self.assertTrue(any(p.endswith("/Items/Resume") for p in paths))
        self.assertFalse(any("NextUp" in p for p in paths))


class EmbyPhraseTests(unittest.TestCase):
    def test_public_commands_under_both_wake_forms(self):
        commands = {
            "включи телевизор": "on", "выключи телевизор": "off", "открой эмби": "on",
            "включи фильм Форсаж сначала": "play", "включи сериал Тест": "play",
            "включи третий сезон сериала Тест": "season", "включи третью серию второго сезона": "episode",
            "пауза": "pause", "продолжить просмотр": "resume", "выключи фильм": "stop",
            "следующая серия": "next", "предыдущая серия": "prev", "начни сначала": "start",
            "перемотай на одну минуту двадцать секунд назад": "seek", "на отметку 1:20": "seek_absolute",
            "включи английскую озвучку": "audio", "включи вторую звуковую дорожку": "audio_index",
            "какие есть озвучки": "audio_list", "включи субтитры": "sub_on", "выключи субтитры": "sub_off",
            "включи английские субтитры": "sub_eng", "список субтитров": "sub_list",
            "громкость пятнадцать": "volume", "какая громкость": "volume_get", "сделай громче": "louder",
            "сделай тише": "quieter", "выключи звук": "mute", "включи звук": "unmute",
            "скорость ноль целых двадцать пять сотых": "speed", "что я смотрю": "what",
            "сколько осталось": "remaining", "следующая глава": "chapter_next", "пропусти заставку": "intro",
            "открой главную": "home", "открой поиск": "search", "назад": "back", "вверх": "up",
            "вниз": "down", "влево": "left", "вправо": "right", "нажми ок": "select",
            "открой настройки": "settings", "добавь в избранное": "favorite", "убери из избранного": "unfavorite",
            "отметь просмотренным": "watched", "отметь непросмотренным": "unwatched", "список команд": "help",
        }
        for wake in ("Говно, ", "Эй, говно, "):
            for phrase, action in commands.items():
                with self.subTest(wake=wake, phrase=phrase):
                    result = match(wake + phrase, active=True)
                    self.assertIsNotNone(result)
                    self.assertEqual(result.action, action)
    def test_seek_numbers_and_both_word_orders(self):
        for text, seconds in (("перемотай на 30 секунд вперед", 30), ("назад на двадцать пять секунд", -25),
                              ("перемотай вперед на две минуты", 120), ("отмотай на 15 секунд назад", -15)):
            with self.subTest(text=text):
                command = match(text, active=True)
                self.assertEqual((command.action, command.value), ("seek", seconds))

    def test_transport_defaults_only_after_tv_selected(self):
        self.assertIsNone(match("пауза"))
        self.assertEqual(match("пауза", active=True).action, "pause")
        self.assertEqual(match("останови фильм").action, "pause")
        self.assertEqual(match("выключи фильм").action, "stop")
        self.assertEqual(match("выключи сериал").action, "stop")
        self.assertEqual(match("выключи телевизор").action, "off")
        self.assertEqual(match("нажми О'кей", active=True).action, "select")
        self.assertEqual(match("продолжить", active=True).action, "resume")
        self.assertIsNone(match("продолжи музыку", active=True))
        self.assertIsNone(match("включи песню Кино", active=True))
        self.assertEqual(match("включи Форсаж", active=True).kind, "Movie,Series")
        self.assertIsNone(match("останови пылесос", active=True))
        self.assertIsNone(match("убери лоток", active=True))


    def test_explicit_episode_and_extra_controls(self):
        command = match("включи третью серию второго сезона")
        self.assertEqual((command.episode, command.season), (3, 2))
        self.assertEqual(match("включи третью серию 2 сезона").episode, 3)
        self.assertEqual(match("включи третью серию 2 сезона сериала Тест").title, "тест")
        self.assertEqual(match("включи двадцать вторую серию второго сезона").episode, 22)
        self.assertEqual(match("включи 11-ю серию 2-го сезона").episode, 11)
        for text, action in (("выключи субтитры", "sub_off"), ("включи английские субтитры", "sub_eng"),
                             ("включи русскую озвучку", "audio"), ("начни сначала", "start"),
                             ("скорость 1.25", "speed"), ("сколько осталось", "remaining")):
            self.assertEqual(match(text, active=True).action, action)

    def test_round13_phrases_map_to_right_actions(self):
        self.assertEqual(match("перезапусти эмби").action, "restart")
        self.assertEqual(match("перезагрузи emby").action, "restart")
        self.assertEqual(match("перезапусти эмби на телевизоре").action, "restart")
        self.assertEqual(match("переключи телевизор на hdmi 2").action, "input")
        self.assertEqual(match("переключи на hdmi").action, "input")
        self.assertEqual(match("включи hdmi 1").action, "input")
        self.assertEqual(match("включи фильм вход").action, "play")
        self.assertEqual(match("включи фильм вход").title, "вход")
        self.assertEqual(match("открой emby").action, "on")
        self.assertEqual(match("продолжи смотреть в эмби").action, "resume")

    def test_find_phrases_read_only_catalog(self):
        cmd = match("найди в эмби фильм про космос")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "Movie", "космос"))
        cmd = match("поищи сериал во все в эмби")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "Series", "во все"))
        cmd = match("покажи фильмы начало")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "Movie", "начало"))
        cmd = match("найди фильм")
        self.assertEqual((cmd.action, cmd.title), ("find", ""))
        cmd = match("найди фильм про космос")
        self.assertEqual((cmd.action, cmd.kind), ("find", "Movie"))
        self.assertIsNone(match("найди заметку билеты"))
        self.assertIsNone(match("найди песню дуршлаг"))
        self.assertEqual(match("включи фильм форсаж").action, "play")

    def test_find_natural_orders_and_plurals(self):
        cmd = match("найди форсаж в эмби")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "", "форсаж"))
        cmd = match("найди фильм в эмби про космос")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "Movie", "космос"))
        cmd = match("покажи фильмы")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "Movie", ""))
        cmd = match("покажи фильмы в эмби")
        self.assertEqual((cmd.action, cmd.kind, cmd.title), ("find", "Movie", ""))
        self.assertIsNone(match("найди заметку билеты"))

    def test_episode_search_phrases(self):
        cases = [
            ("найди в эмби вторую серию одиннадцатого сезона клиники", 11, 2, "клиники"),
            ("поищи в эмби первую серию второго сезона клиники, не включай", 2, 1, "клиники"),
            ("найди серию 2 сезона 11 клиники", 11, 2, "клиники"),
            ("найди просто вторую серию одиннадцатого сезона клиники в эмби", 11, 2, "клиники"),
            ("покажи в эмби 11 сезон 2 серию клиники", 11, 2, "клиники"),
            ("найди в эмби вторую серию одиннадцатого сезона клиники, не запускай", 11, 2, "клиники"),
        ]
        for text, season, episode, title in cases:
            with self.subTest(text=text):
                cmd = match(text)
                self.assertEqual((cmd.action, cmd.season, cmd.episode, cmd.title, cmd.kind),
                                   ("find", season, episode, title, "Series"))

    def test_episode_search_keeps_plain_find_unchanged(self):
        cmd = match("найди в эмби фильм про космос")
        self.assertEqual((cmd.action, cmd.title, cmd.kind, cmd.season, cmd.episode), ("find", "космос", "Movie", 0, 0))
        cmd = match("найди фильм про первую любовь")
        self.assertEqual((cmd.action, cmd.title, cmd.season, cmd.episode), ("find", "первую любовь", 0, 0))
        self.assertIsNone(match("найди заметку билеты"))


class TVPowerTests(unittest.IsolatedAsyncioTestCase):
    def tv(self):
        from alice_server.samsung_tv import SamsungTV
        tv = SamsungTV(Path("unused"))
        tv.remote = AsyncMock()
        tv.wake = AsyncMock()
        return tv

    async def test_switch_off_does_not_turn_standby_tv_on(self):
        tv = self.tv()
        tv.power_state = AsyncMock(return_value="standby")
        await tv.power_off()
        tv.remote.assert_not_called()

    async def test_switch_off_verifies_actual_power_state(self):
        tv = self.tv()
        tv.power_state = AsyncMock(side_effect=["on", "on", "standby"])
        with patch("alice_server.samsung_tv.asyncio.sleep", new_callable=AsyncMock):
            await tv.power_off()
        tv.remote.assert_awaited_once_with([tv.key("KEY_POWER")])

    async def test_switch_on_does_not_toggle_already_on_tv(self):
        tv = self.tv()
        tv.power_state = AsyncMock(return_value="on")
        await tv.power_on()
        tv.remote.assert_not_called()

    async def test_wake_uses_wol_without_toggling_screen_during_startup(self):
        tv = self.tv()
        tv.power_state = AsyncMock(side_effect=[None, "standby", "standby", "on"])
        with patch("alice_server.samsung_tv.asyncio.sleep", new_callable=AsyncMock):
            await tv.power_on()
        tv.remote.assert_not_called()
        tv.wake.assert_awaited_once()


class TVSoundTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_volume_returns_clear_failure(self):
        tv = self.tv()
        tv._render = AsyncMock(return_value={})
        with self.assertRaisesRegex(RuntimeError, "не сообщил"):
            await tv.sound("volume_get")

    def tv(self):
        from alice_server.samsung_tv import SamsungTV
        return SamsungTV(Path("unused"))

    async def test_native_volume_is_verified_after_set(self):
        tv = self.tv()
        tv._render = AsyncMock(side_effect=[{"CurrentVolume": "15"}, {}, {"CurrentVolume": "16"}])
        self.assertEqual(await tv.sound("volume", 16), 16)
        tv._render.assert_any_await("SetVolume", "DesiredVolume", 16)

    async def test_out_of_range_volume_never_changes_device(self):
        tv = self.tv()
        tv._render = AsyncMock(return_value={"CurrentVolume": "15"})
        with self.assertRaises(RuntimeError):
            await tv.sound("volume", 101)
        tv._render.assert_awaited_once_with("GetVolume")

    async def test_mute_has_explicit_desired_state(self):
        tv = self.tv()
        tv._render = AsyncMock(side_effect=[{}, {"CurrentMute": "1"}])
        self.assertTrue(await tv.sound("mute"))
        tv._render.assert_any_await("SetMute", "DesiredMute", 1)

    async def test_unconfirmed_volume_never_claims_success(self):
        tv = self.tv()
        tv._render = AsyncMock(side_effect=[{"CurrentVolume": "15"}, {}, {"CurrentVolume": "15"}])
        with self.assertRaises(RuntimeError):
            await tv.sound("volume", 16)
