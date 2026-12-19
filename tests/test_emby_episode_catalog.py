"""Exact, read-only season contents with synthetic catalogue and no device writes."""
import asyncio
import unittest
from unittest.mock import AsyncMock

import httpx
from alice_server.emby_commands import episode_catalog_question
from tests import test_emby_want_play as previous


FORMS = (
    "Какие серии 11-го сезона Клиники есть в Emby?",
    "Сколько серий в одиннадцатом сезоне Клиники в Emby?",
    "Подскажи, какие эпизоды в 11 сезоне Клиники доступны в Эмби",
    "Назови серии одиннадцатого сезона Клиники в каталоге Emby",
    "Какие серии Клиники есть в одиннадцатом сезоне в Emby?",
    "В Эмби перечисли серии 11-го сезона сериала Клиника",
    "В Emby подскажи какие серии 11 сезона Клиники",
)


class ParseTests(unittest.TestCase):
    def test_numeric_spoken_and_reordered_phrases(self):
        for phrase in FORMS:
            with self.subTest(phrase=phrase):
                cmd = episode_catalog_question(phrase)
                self.assertIsNotNone(cmd)
                self.assertEqual((cmd.action, cmd.kind, cmd.season, cmd.episode),
                                 ("season_episodes", "Series", 11, 0))
                self.assertIn(cmd.title, {"клиники", "клиника"})

    def test_preserves_year_of_series(self):
        cmd = episode_catalog_question("В Emby перечисли серии 11-го сезона сериала Клиника 2001")
        self.assertEqual((cmd.title, cmd.season), ("клиника 2001", 11))

    def test_rejects_mixed_and_unspecified_requests(self):
        for phrase in ("Какие серии 11 сезона Клиники?",
                       "Какие серии 11 сезона Клиники на Кинопоиске",
                       "Какие серии этого сериала в одиннадцатом сезоне в Emby",
                       "Какие серии 0 сезона Клиники в Emby",
                       "Какие серии последнего сезона Клиники в Emby",
                       "Какие серии 11 сезона Клиники в Emby и включи 9-ю",
                       "В Emby какие серии 11 сезона Клиники а потом включи девятую",
                       "Какие серии 11 сезона Клиники и включить потом в Emby",
                       "Запиши заметку какие серии 11 сезона Клиники в Emby",
                       "Включи 11 сезон 9 серию Клиники в Emby"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(episode_catalog_question(phrase))


def ep(n, season=11, **attrs):
    return {"Id": str(n), "ParentIndexNumber": season, "IndexNumber": n, "Type": "Episode", **attrs}


class EpisodeCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        old = previous.WantPlayE2ETests()
        await old.asyncSetUp()
        self.addCleanup(old.temp.cleanup)
        self.addCleanup(old.fixture.tmp.cleanup)
        self.addAsyncCleanup(old.fixture.a.close)
        self.fx = old.fixture
        self.emby = old.emby
        self.series = [{"Id": "series", "Name": "Клиника", "Type": "Series", "ProductionYear": 2001}]
        self.catalog = {"Items":[ep(1), ep(2), ep(3), ep(7), ep(9), ep(9), ep(4, 10), ep(8, 0),
                                 ep(11, IsMissing=True), ep(13, IsVirtualUnaired=True),
                                 ep(15, IsPlaceHolder=True), ep(17, IsVirtualItem=True)]}
        self.emby.last_series = {"Id": "previous"}
        self.emby.last_choices = [{"Id": "old-choice"}]
        self.fx.a.store.set_setting("speaker", "last_domain", "music")
        self.emby._request = AsyncMock(side_effect=self.call)

    async def call(self, method, path, **kwargs):
        self.assertEqual(method, "GET")
        if path == "/Users/tv/Items":
            return {"Items": self.series}
        self.assertEqual(path, "/Shows/series/Episodes")
        self.assertEqual(kwargs["params"]["Season"], 11)
        self.assertEqual(kwargs["params"]["IsPlaceHolder"], "false")
        if isinstance(self.catalog, Exception):
            raise self.catalog
        return self.catalog

    async def ask(self, phrase=FORMS[0]):
        self.fx.s.spoken.clear()
        await self.fx.answer(phrase)
        self.emby.tv.ensure_emby.assert_not_called()
        self.emby.tv.restart_emby.assert_not_called()
        self.assertEqual(self.emby.last_series, {"Id": "previous"})
        self.assertEqual(self.emby.last_choices, [{"Id": "old-choice"}])
        self.assertEqual(self.fx.a.store.setting("speaker", "last_domain"), "music")
        return self.fx.said()

    async def test_range_count_duplicates_and_local_numbers(self):
        for phrase in FORMS:
            with self.subTest(phrase=phrase):
                speech = await self.ask(phrase)
                self.assertIn("11 сезон", speech)
                self.assertIn("5 серий", speech)
                self.assertIn("1–3, 7, 9", speech)

    async def test_virtual_only_does_not_count(self):
        self.catalog={"Items":[ep(1, IsMissing=True), ep(3, 0), ep(7, 10)]}
        self.assertIn("не нашла доступных серий 11 сезона",await self.ask())

    async def test_unreliable_catalog_is_not_reported_empty(self):
        for payload in ({"Items":[ep(1)],"TotalRecordCount":4}, {}, {"Items":None},
                        {"Items":[ep(1), None]}, [], {"Items":[ep(5, None)]}):
            with self.subTest(payload=payload):
                self.catalog=payload
                self.assertIn("не удалось получить полный список", (await self.ask()).lower())

    async def test_slow_catalog_ends_without_playback(self):
        original = self.call

        async def slow(method, path, **kwargs):
            if path.endswith("/Episodes"):
                await asyncio.sleep(10)
            return await original(method, path, **kwargs)

        self.emby._request.side_effect = slow
        self.emby.SEASON_EPISODES_BUDGET = 0.02
        self.assertIn("не удалось проверить каталог", (await self.ask()).lower())
        self.assertTrue(all(c.args[0] == "GET" for c in self.emby._request.await_args_list))

    async def test_unavailable_catalog(self):
        self.catalog = httpx.ConnectError("synthetic transport failure")
        self.assertIn("не удалось проверить каталог", (await self.ask()).lower())

    async def test_unnumbered_rows_report_uncertainty(self):
        self.catalog={"Items":[ep(None), ep(7)]}
        self.assertIn("Есть записи без номера",await self.ask())
        self.catalog={"Items":[ep(None)]}
        self.assertIn("номера серий не указаны",await self.ask())

    async def test_ambiguity_and_year_selection(self):
        self.series += [{"Id":"remake","Name":"Клиника","Type":"Series","ProductionYear":2026}]
        self.assertIn("Уточни год",await self.ask())
        self.assertFalse(any(c.args[1].startswith("/Shows/") for c in self.emby._request.await_args_list))
        self.assertIn("1–3, 7, 9",await self.ask("Какие серии 11 сезона Клиники 2001 есть в Emby?"))

    async def test_title_exact_no_lookalike(self):
        self.series = [{"Id":"wrong","Name":"Соседняя клиника","Type":"Series","ProductionYear":2001}]
        self.assertIn("не нашлось сериала",await self.ask())
        self.assertFalse(any(c.args[1].startswith("/Shows/") for c in self.emby._request.await_args_list))

    async def test_prior_pending_play_is_not_dispatched(self):
        self.fx.a.store.set_context("speaker",pending="emby_episode",title="другой",dialog="sess")
        self.assertIn("1–3, 7, 9",await self.ask())
        self.assertFalse(self.fx.a.store.context("speaker").get("pending"))
