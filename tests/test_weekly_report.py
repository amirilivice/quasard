"""Недельный отчёт дома: текст по журналу, голосовые команды, расписание и исполнение."""
import json
import tempfile
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from alice_server.assistant import Assistant
from alice_server.config import Config

MSK = ZoneInfo("Europe/Moscow")


class WeeklyReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.lotok = SimpleNamespace(_request=AsyncMock(return_value={
            "state": "ready", "waste_bin": {"percent": 10, "uses": 5, "max_uses": 50}}))
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:1"),
                                   emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."),
                                                        session=AsyncMock(return_value=None),
                                                        tv=SimpleNamespace(power_state=AsyncMock(return_value="on"))),
                                   lotok=self.lotok, music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    async def test_empty_journal_is_honest(self):
        reply = await self.a.handle("d", "отчёт за неделю")
        self.assertIn("не записано", reply.text)

    async def test_report_counts_events_and_consumables(self):
        for kind in ("lotok_cleaned", "lotok_cleaned", "todo_done", "job_done", "device_offline"):
            self.a.log_event("d", kind, "событие")
        reply = await self.a.handle("d", "итог недели")
        self.assertIn("лоток убирался 2 раза", reply.text)
        self.assertIn("дела закрыты 1 раз", reply.text)
        self.assertIn("Расходники лотка в порядке", reply.text)

    async def test_report_warns_about_consumables(self):
        self.a.log_event("d", "lotok_cleaned", "уборка")
        self.lotok._request = AsyncMock(return_value={
            "state": "ready", "waste_bin": {"percent": 92, "uses": 46, "max_uses": 50, "needs_attention": True}})
        reply = await self.a.handle("d", "что было дома за неделю")
        self.assertIn("пора опорожнить", reply.text)

    async def test_schedule_is_created_once_and_replaces_previous(self):
        first = await self.a.handle("d", "включи недельный отчёт по воскресеньям в восемь вечера")
        self.assertIn("Недельный отчет настроен", first.text)
        await self.a.handle("d", "включи недельный отчёт по понедельникам в девять утра")
        jobs = self.a.store.jobs("d", ("weekly",))
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(json.loads(job["recurrence"])["days"], [0])
        self.assertEqual(datetime.fromtimestamp(job["due"], MSK).hour, 9)

    async def test_schedule_without_time_asks(self):
        reply = await self.a.handle("d", "включи недельный отчёт")
        self.assertTrue(reply.listen)
        self.assertIn("по воскресеньям", reply.text)
        self.assertEqual(self.a.store.jobs("d", ("weekly",)), [])

    async def test_cancel_removes_schedule(self):
        await self.a.handle("d", "включи недельный отчёт по воскресеньям в восемь вечера")
        reply = await self.a.handle("d", "отключи недельный отчёт")
        self.assertIn("отключён", reply.text)
        self.assertEqual(self.a.store.jobs("d", ("weekly",)), [])

    async def test_scheduled_report_is_spoken_and_rescheduled(self):
        await self.a.handle("d", "включи недельный отчёт по воскресеньям в восемь вечера")
        self.a.log_event("d", "lotok_cleaned", "уборка")
        job = self.a.store.jobs("d", ("weekly",))[0]
        past = job["due"] - 7 * 86400
        await self.a.perform_job({**job, "due": past}, past)
        texts = [row["text"] for row in self.a.store.db.execute("SELECT text FROM outbox")]
        self.assertTrue(any("лоток убирался" in text for text in texts), texts)
        refreshed = self.a.store.job(job["id"], "d")
        self.assertEqual(refreshed["status"], "active")
        self.assertGreater(refreshed["due"], past)

    async def test_missed_report_is_not_announced_after_restart(self):
        job_id = self.a.store.add_job("d", "weekly", "Недельный отчёт", 1.0, {"days": [6]})
        self.a.store.fire_due(time.time() + 10, "Europe/Moscow", lambda job, now: "должно быть пропущено")
        self.assertEqual(self.a.store.pending(time.time() + 20), [])


if __name__ == "__main__":
    unittest.main()