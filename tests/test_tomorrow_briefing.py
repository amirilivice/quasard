"""Голосовая сводка на завтра: порядок и лимит, пустота, календарь, владельцы, полночь.

Чтение ничего не меняет; «напомни завтра ...» остаётся командой создания.
"""
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from alice_server.assistant import Assistant
from alice_server.config import Config

TZ = ZoneInfo("Europe/Moscow")


class TomorrowBriefingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        svc = SimpleNamespace(cfg=cfg, connections={},
                              dialog=SimpleNamespace(reset=lambda d: None),
                              vacuum=SimpleNamespace(base_url="http://127.0.0.1:1",
                                                    execute=AsyncMock(return_value="ok"), last_ok=True),
                              emby=SimpleNamespace(session=AsyncMock(return_value=None),
                                                   execute=AsyncMock(return_value="ok")),
                              lotok=SimpleNamespace(_request=AsyncMock(return_value={"state": "ready"})),
                              music=SimpleNamespace(player_states={}))
        self.a = Assistant(svc)
        self.addAsyncCleanup(self.a.close)

    def seed(self, device="d", day_offset=1, hour=9, minute=0, label=None):
        due = (datetime.now(TZ) + timedelta(days=day_offset)).replace(
            hour=hour, minute=minute, second=0, microsecond=0)
        self.a.store.add_job(device, "reminder", label or f"Дело {hour}", due.timestamp(), None)
        return due

    async def test_tomorrow_phrases_list_tomorrow_jobs_in_order(self):
        self.seed(hour=9, label="Врач")
        self.seed(hour=18, label="Тренировка")
        self.seed(day_offset=0, hour=12, label="Сегодняшнее дело")
        for phrase in ("какие планы на завтра?", "что на завтра запланировано?",
                       "что у меня завтра?", "что завтра?"):
            reply = await self.a.handle("d", phrase)
            self.assertIsNotNone(reply, phrase)
            self.assertIn("Врач", reply.text)
            self.assertLess(reply.text.index("Врач"), reply.text.index("Тренировка"))
            self.assertNotIn("Сегодняшнее дело", reply.text)

    async def test_limit_three_and_no_duplicates(self):
        for hour in (9, 10, 11, 12, 13):
            self.seed(hour=hour, label=f"Дело {hour}")
        self.a.store.add_job("d", "reminder", "Дело 9",
                             (datetime.now(TZ) + timedelta(days=1)).replace(
                                 hour=9, minute=0, second=0, microsecond=0).timestamp(), None)
        reply = await self.a.handle("d", "что на завтра запланировано?")
        kept = [t for t in (f"Дело {h}" for h in range(9, 14)) if t in reply.text]
        self.assertEqual(kept, [f"Дело {h}" for h in range(9, 12)])
        self.assertEqual(reply.text.count("Дело 9,"), 1)

    async def test_empty_day_says_so(self):
        reply = await self.a.handle("d", "какие планы на завтра?")
        self.assertIn("На завтра записанных событий и напоминаний нет.", reply.text)

    async def test_calendar_error_is_not_reported_as_empty(self):
        self.a.store.set_setting("d", "calendar_ics", "http://calendar.example/test.ics")
        reply = await self.a.handle("d", "что на завтра запланировано?")
        self.assertIn("HTTPS", reply.text)
        self.assertNotIn("На завтра записанных событий и напоминаний нет.", reply.text)

    async def test_calendar_empty_line_combined_with_empty_jobs(self):
        self.a.store.set_setting("d", "calendar_ics", "https://calendar.example/test.ics")
        with patch("alice_server.assistant_calendar.today_events",
                   AsyncMock(return_value="В календаре на завтра событий нет.")):
            reply = await self.a.handle("d", "что на завтра запланировано?")
        self.assertIn("На завтра записанных событий и напоминаний нет.", reply.text)

    async def test_other_device_sees_nothing(self):
        self.seed(label="Врач")
        reply = await self.a.handle("e", "какие планы на завтра?")
        self.assertIn("На завтра записанных событий и напоминаний нет.", reply.text)
        self.assertNotIn("Врач", reply.text)

    async def test_midnight_boundary(self):
        self.a.store.add_job("d", "reminder", "На одиннадцатое",
                             datetime(2026, 12, 11, 9, 0, tzinfo=TZ).timestamp(), None)
        self.a.store.add_job("d", "reminder", "На двенадцатое",
                             datetime(2026, 12, 12, 9, 0, tzinfo=TZ).timestamp(), None)
        late = await self.a.tomorrow_briefing("d", now=datetime(2026, 12, 10, 23, 59, tzinfo=TZ))
        self.assertIn("На одиннадцатое", late)
        self.assertNotIn("На двенадцатое", late)
        early = await self.a.tomorrow_briefing("d", now=datetime(2026, 12, 11, 0, 1, tzinfo=TZ))
        self.assertIn("На двенадцатое", early)
        self.assertNotIn("На одиннадцатое", early)

    async def test_reading_changes_nothing(self):
        self.seed(label="Врач")
        before_jobs = len(self.a.store.jobs("d"))
        before_items = len(self.a.store.items("d"))
        await self.a.handle("d", "какие планы на завтра?")
        self.assertEqual(before_jobs, len(self.a.store.jobs("d")))
        self.assertEqual(before_items, len(self.a.store.items("d")))

    async def test_creation_phrase_still_creates(self):
        reply = await self.a.handle("d", "напомни завтра в девять купить корм")
        self.assertIsNotNone(reply)
        self.assertNotIn("На завтра:", reply.text)
        jobs = [j for j in self.a.store.jobs("d") if "корм" in j["label"]]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(datetime.fromtimestamp(jobs[0]["due"], TZ).date(),
                         (datetime.now(TZ) + timedelta(days=1)).date())

    async def test_colloquial_variants_reach_summary(self):
        self.seed(hour=9, label="Врач")
        for phrase in ("что за планы на завтра", "какие планы есть на завтра",
                       "какие планы, на завтра?", "что там у меня завтра",
                       "какие у меня напоминания на завтра", "а какие планы на завтра"):
            reply = await self.a.handle("d", phrase)
            self.assertIsNotNone(reply, phrase)
            self.assertIn("Врач", reply.text, phrase)
            self.assertNotIn("Составных заданий", reply.text, phrase)

    async def test_plan_due_tomorrow_is_listed(self):
        due = (datetime.now(TZ) + timedelta(days=1)).replace(
            hour=18, minute=0, second=0, microsecond=0).timestamp()
        self.a.store.add_plan("d", "Уборка завтра", due)
        reply = await self.a.handle("d", "какие планы на завтра?")
        self.assertIn("Уборка завтра", reply.text)
        self.assertNotIn("На завтра записанных событий и напоминаний нет.", reply.text)

    async def test_plan_not_tomorrow_not_claimed(self):
        due = (datetime.now(TZ) + timedelta(days=2)).replace(
            hour=18, minute=0, second=0, microsecond=0).timestamp()
        self.a.store.add_plan("d", "Уборка послезавтра", due)
        reply = await self.a.handle("d", "какие планы на завтра?")
        self.assertIn("На завтра записанных событий и напоминаний нет.", reply.text)
        self.assertNotIn("Уборка послезавтра", reply.text)

    async def test_today_phrase_still_briefing(self):
        self.seed(day_offset=0, hour=12, label="Сегодняшнее дело")
        with patch("alice_server.webtools.context_for", AsyncMock(return_value=None)):
            reply = await self.a.handle("d", "что у меня сегодня?")
        self.assertIn("Сегодняшнее дело", reply.text)