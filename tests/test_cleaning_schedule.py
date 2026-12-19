"""Расписание уборок: создание голосом, список, отмена и исполнение повторений."""
import json
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from alice_server.assistant import Assistant
from alice_server.config import Config

MSK = ZoneInfo("Europe/Moscow")


class FakeVacuum:
    def __init__(self):
        self.commands = []
        self.base_url = "http://127.0.0.1:1"
        self.last_ok = True

    async def execute(self, command):
        self.commands.append(command)
        return f"Отправляю пылесос: {command.room}."


class CleaningScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.vacuum = FakeVacuum()
        self.lotok = SimpleNamespace(clean=AsyncMock(return_value="Начинаю очистку лотка."))
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=self.vacuum, lotok=self.lotok,
                                   emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."),
                                                        session=AsyncMock(return_value=None),
                                                        tv=SimpleNamespace(power_state=AsyncMock(return_value="on"))),
                                   music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def schedules(self):
        return self.a.store.jobs("d", ("action",))

    async def test_whole_apartment_weekday_schedule(self):
        reply = await self.a.handle("d", "убирай всю квартиру по вторникам в десять утра")
        jobs = self.schedules()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["label"], "Уборка всей квартиры")
        self.assertEqual(json.loads(job["payload"])["action"], "vacuum_all")
        self.assertEqual(json.loads(job["recurrence"]), {"days": [1]})
        self.assertEqual(datetime.fromtimestamp(job["due"], MSK).hour, 10)
        self.assertIn("по вторникам", reply.text)

    async def test_room_daily_schedule(self):
        await self.a.handle("d", "убирай кухню каждый день в восемь вечера")
        job = self.schedules()[0]
        self.assertEqual(job["label"], "Уборка: кухня")
        self.assertEqual(json.loads(job["payload"]), {"action": "vacuum_room", "room": "кухня", "mode": "vacuum"})
        self.assertEqual(len(json.loads(job["recurrence"])["days"]), 7)
        self.assertEqual(datetime.fromtimestamp(job["due"], MSK).hour, 20)

    async def test_mopping_schedule(self):
        await self.a.handle("d", "помой всю квартиру по субботам в полдень")
        job = self.schedules()[0]
        self.assertEqual(job["label"], "Влажная уборка всей квартиры")
        self.assertEqual(json.loads(job["payload"])["action"], "vacuum_mop_all")
        self.assertEqual(json.loads(job["recurrence"])["days"], [5])
        self.assertEqual(datetime.fromtimestamp(job["due"], MSK).hour, 12)

    async def test_litter_schedule(self):
        reply = await self.a.handle("d", "убирай лоток по воскресеньям в десять утра")
        job = self.schedules()[0]
        self.assertEqual(job["label"], "Очистка лотка")
        self.assertEqual(json.loads(job["payload"])["action"], "lotok_clean")
        self.assertIn("Очистка лотка", reply.text)

    async def test_missing_time_is_asked_and_then_used(self):
        reply = await self.a.handle("d", "убирай спальню по вторникам")
        self.assertIn("Во сколько", reply.text)
        self.assertEqual(self.a.store.context("d").get("pending"), "cleaning_time")
        reply = await self.a.handle("d", "в десять утра")
        self.assertNotIn("Во сколько", reply.text)
        job = self.schedules()[0]
        self.assertEqual(job["label"], "Уборка: спальня")
        self.assertEqual(datetime.fromtimestamp(job["due"], MSK).hour, 10)

    async def test_list_shows_schedules(self):
        await self.a.handle("d", "убирай всю квартиру по вторникам в десять утра")
        await self.a.handle("d", "убирай лоток по воскресеньям в десять утра")
        reply = await self.a.handle("d", "какие уборки настроены")
        self.assertIn("Уборка всей квартиры", reply.text)
        self.assertIn("Очистка лотка", reply.text)
        self.assertIn("по вторникам", reply.text)

    async def test_cancel_picks_schedule_by_weekday(self):
        await self.a.handle("d", "убирай всю квартиру по вторникам в десять утра")
        await self.a.handle("d", "убирай всю квартиру по субботам в десять утра")
        reply = await self.a.handle("d", "отмени уборку по вторникам")
        self.assertIn("Отменила расписание", reply.text)
        active = self.schedules()
        self.assertEqual(len(active), 1)
        self.assertEqual(datetime.fromtimestamp(active[0]["due"], MSK).weekday(), 5)

    async def test_cancel_without_schedules_is_honest(self):
        reply = await self.a.handle("d", "отмени уборку по вторникам")
        self.assertIn("отменять нечего", reply.text)

    async def test_cancel_asks_when_several_match(self):
        await self.a.handle("d", "убирай кухню по вторникам в десять утра")
        await self.a.handle("d", "убирай спальню по вторникам в десять утра")
        reply = await self.a.handle("d", "отмени уборку по вторникам")
        self.assertIn("несколько", reply.text)
        self.assertEqual(len(self.schedules()), 2)

    async def test_plain_cleanup_is_not_hijacked(self):
        self.assertIsNone(await self.a.handle("d", "убери кухню"))

    async def test_reminder_with_cleaning_word_stays_a_reminder(self):
        await self.a.handle("d", "напомни помыть машину каждый день в шесть утра")
        kinds = {job["kind"] for job in self.a.store.jobs("d")}
        self.assertEqual(kinds, {"reminder"})

    async def test_recurring_job_runs_and_reschedules(self):
        await self.a.handle("d", "убирай кухню по вторникам в десять утра")
        job = self.schedules()[0]
        past = job["due"] - 8 * 86400
        await self.a.perform_job({**job, "due": past}, past)
        self.assertEqual(self.vacuum.commands[0].room, "кухня")
        refreshed = self.a.store.job(job["id"], "d")
        self.assertEqual(refreshed["status"], "active")
        self.assertGreater(refreshed["due"], past)
        self.assertEqual(json.loads(refreshed["recurrence"])["days"], [1])

    async def test_unknown_room_is_rejected(self):
        with self.assertRaises(ValueError):
            await self.a.action("d", "vacuum_room", {"room": "балкон"})
        job_id = self.a.store.add_job("d", "action", "Бред", 1.0, None,
                                      {"action": "vacuum_room", "room": "балкон", "mode": "vacuum"})
        await self.a.perform_job(self.a.store.job(job_id, "d"), 1.0)
        self.assertEqual(self.a.store.job(job_id, "d")["status"], "failed")
        self.assertEqual(self.vacuum.commands, [])


if __name__ == "__main__":
    unittest.main()