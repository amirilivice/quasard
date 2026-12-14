import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import httpx
from alice_server.emby import Emby, match

class AuditEmbyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.emby = Emby()
        self.emby.account = Path(self.temp.name) / "account.json"
        self.emby.account.write_text(json.dumps({"user_id": "tv", "device_internal_id": 51, "tv_ip": "192.0.2.1"}))
        self.emby.tv.ensure_emby = AsyncMock(return_value=False)
        self.emby.tv.restart_emby = AsyncMock()
        self.emby.find = AsyncMock(return_value={"Id": "series", "Name": "Клиника"})
        self.episodes = [{"Id": "s8e1", "ParentIndexNumber": 8, "IndexNumber": 1},
                         {"Id": "s11e1", "ParentIndexNumber": 11, "IndexNumber": 1},
                         {"Id": "s11e9", "ParentIndexNumber": 11, "IndexNumber": 9},
                         {"Id": "virtual", "ParentIndexNumber": 12, "IndexNumber": 99, "IsVirtualItem": True}]
        async def request(method, path, **kwargs):
            if path == "/Users/tv/Items": return {"Items": [{"Id":"series", "Name":"Клиника"}]}
            if path == "/Shows/NextUp": return {"Items": []}
            if path == "/Shows/series/Episodes": return {"Items": self.episodes}
            if path == "/Sessions": return [{"Id": "home", "InternalDeviceId": 51, "RemoteEndPoint": "192.0.2.1", "UserId": "tv", "SupportsRemoteControl": False}]
            raise AssertionError((method, path))
        self.emby._request = AsyncMock(side_effect=request)

    def test_natural_order_and_inflections(self):
        for text in ("включи клинику 11 сезон 9 серию", "включи 11 сезон 9 серию сериала клиника",
                     "включи одиннадцатый сезон девятую серию сериала клиника",
                     "включи девятую серию одиннадцатого сезона сериала клиника",
                     "включи сериал клиника сезон 11 серия 9"):
            with self.subTest(text=text):
                cmd = match(text)
                self.assertEqual((cmd.action, cmd.season, cmd.episode), ("episode", 11, 9))
                self.assertNotIn("11", cmd.title)
                self.assertNotIn("9", cmd.title)

    def test_negative_and_search_never_become_play(self):
        for text in ("найди в эмби 11 сезон 9 серию клиники", "включи клинику 11 сезон 9 серию без запуска",
                     "включи клинику 11 сезон 9 серию не включай",
                     "покажи варианты 11 сезона 9 серии сериала клиника"):
            with self.subTest(text=text): self.assertEqual(match(text).action, "find")
        self.assertIsNone(match("не включай клинику 11 сезон 9 серию"))

    async def test_latest_uses_available_catalogue_and_500_does_not_send_play(self):
        req=httpx.Request("DELETE", "http://192.0.2.1/app")
        self.emby.tv.restart_emby.side_effect=httpx.HTTPStatusError("500", request=req, response=httpx.Response(500, request=req))
        with patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock):
            result=await self.emby.play(match("включи клинику последний сезон последнюю серию"))
        self.assertIn("сезон 11, серия 9", result)
        self.assertIn("не готов", result)
        self.assertIn("не подтверждено", result)
        self.assertTrue(all(c.args[0] == "GET" for c in self.emby._request.await_args_list))
        self.emby.tv.restart_emby.assert_awaited_once()

    async def test_ambiguous_season_does_not_wake_tv(self):
        result=await self.emby.play(match("включи первую серию сериала клиника"))
        self.assertIn("Какой сезон", result)
        self.emby.tv.ensure_emby.assert_not_awaited()

    async def test_latest_both_word_orders(self):
        a=match("включи последнюю серию последнего сезона сериала клиника")
        self.assertEqual((a.season,a.episode),(-1,-1))

    async def test_oblique_title_uses_catalogue_fallback_without_tv(self):
        del self.emby.find
        for title in ("клинику", "клиники"):
            async def catalogue(method,path,**kwargs):
                self.assertEqual(method,"GET")
                term=kwargs["params"]["SearchTerm"]
                return {"Items": [{"Id":"series", "Name":"Клиника"}] if term=="клиник" else []}
            self.emby._request=AsyncMock(side_effect=catalogue)
            item=await self.emby.find(title,"Series")
            self.assertEqual(item["Id"],"series")
            self.assertEqual(self.emby._request.await_count,2)
        self.emby.tv.ensure_emby.assert_not_awaited()

    async def test_duplicate_episode_does_not_wake_tv(self):
        self.episodes.append(dict(self.episodes[2],Id="duplicate"))
        result=await self.emby.play(match("включи клинику 11 сезон 9 серию"))
        self.assertIn("несколько записей",result)
        self.emby.tv.ensure_emby.assert_not_awaited()

    async def test_missing_latest_episode_is_excluded(self):
        self.episodes.append({"Id":"missing", "ParentIndexNumber":13,"IndexNumber":1,"IsMissing":True})
        self.emby.session=AsyncMock(side_effect=RuntimeError("not ready"))
        result=await self.emby.play(match("включи клинику последний сезон последнюю серию"))
        self.assertIn("сезон 11, серия 9",result)

    async def test_real_voice_router_preserves_selectors_and_reports_unready_tv(self):
        import tests.test_emby_suggest as existing
        fixture=existing.SuggestE2ETests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.addAsyncCleanup(fixture.a.close)
        fixture.s.svc.emby=self.emby
        self.emby.session=AsyncMock(side_effect=RuntimeError("not ready"))
        for phrase in ("Включи Клинику 11 сезон 9 серию",
                       "Включи одиннадцатый сезон, девятую серию сериала Клиника",
                       "Включи Клинику последний сезон последнюю серию"):
            with self.subTest(phrase=phrase):
                fixture.s.spoken.clear()
                await fixture.answer(phrase)
                self.assertIn("сезон 11, серия 9",fixture.said())
                self.assertIn("не готов",fixture.said())
        self.assertTrue(all(c.args[0]=="GET" for c in self.emby._request.await_args_list))
        fixture.a.store.set_context("speaker")
        fixture.s.spoken.clear()
        self.emby._request.reset_mock()
        await fixture.answer("найди в эмби 11 сезон 9 серию клиники не включай")
        self.emby.tv.ensure_emby.assert_not_awaited()
        self.assertTrue(fixture.a.store.context("speaker")["require_explicit_play"])
        self.emby.session.reset_mock()
        await fixture.answer("первый")
        self.emby.session.assert_not_awaited()

    async def test_no_play_limit_survives_bare_number_and_question(self):
        import tests.test_emby_suggest as existing
        fixture=existing.SuggestE2ETests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.addAsyncCleanup(fixture.a.close)
        await fixture.answer("Подбери что-нибудь в Эмби на вечер, но пока не включай")
        for followup in ("а второй?", "второй", "2", "Марся"):
            await fixture.answer(followup)
            fixture.emby.execute.assert_not_awaited()
        await fixture.answer("включи второй")
        fixture.emby.execute.assert_awaited_once()
        self.assertEqual(fixture.emby.execute.await_args.args[0].item_id,"b")
