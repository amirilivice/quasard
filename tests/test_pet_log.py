"""Дневник питомца: счётчики посещений по дням, голосовые команды и строка в панели."""
import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI

from alice_server.assistant import Assistant
from alice_server.assistant_panel import router
from alice_server.config import Config

MSK = ZoneInfo("Europe/Moscow")


class PetLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.lotok = SimpleNamespace(_request=AsyncMock(return_value={"state": "ready"}))
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:1"),
                                   emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."),
                                                        session=AsyncMock(return_value=None),
                                                        tv=SimpleNamespace(power_state=AsyncMock(return_value="on"))),
                                   lotok=self.lotok, music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def today(self, offset=0):
        return (datetime.now(MSK).date() - timedelta(days=offset)).isoformat()

    def test_pet_day_keeps_the_higher_count_and_the_name(self):
        self.a.store.record_pet_day("d", self.today(), 4, 3, "Рыжик")
        self.a.store.record_pet_day("d", self.today(), 9, 8, "")
        rows = self.a.store.pet_days("d", 7)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["visits"], rows[0]["cleanings"]), (9, 8))
        self.assertEqual(rows[0]["cat"], "Рыжик")

    def test_pet_days_are_newest_first_and_capped(self):
        for offset in range(10):
            self.a.store.record_pet_day("d", self.today(offset), offset, 0)
        rows = self.a.store.pet_days("d", 7)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["day"], self.today())
        self.assertEqual(rows[-1]["day"], self.today(6))

    async def test_polling_writes_today_counters(self):
        self.lotok._request = AsyncMock(return_value={
            "state": "ready", "today": {"visits": 7, "cleanings": 5},
            "last_visit": {"cat_name": "Рыжик"}})
        await self.a.poll_lotok("d", 1000.0)
        rows = self.a.store.pet_days("d", 7)
        self.assertEqual((rows[0]["visits"], rows[0]["cleanings"], rows[0]["cat"]), (7, 5, "Рыжик"))

    async def test_polling_survives_a_counterless_payload(self):
        self.lotok._request = AsyncMock(return_value={"state": "ready"})
        await self.a.poll_lotok("d", 1000.0)
        self.assertEqual(self.a.store.pet_days("d", 7), [])

    async def test_voice_counts_visits_per_period(self):
        self.a.store.record_pet_day("d", self.today(0), 5, 4)
        self.a.store.record_pet_day("d", self.today(3), 6, 5)
        self.a.store.record_pet_day("d", self.today(20), 9, 8)
        reply = await self.a.handle("d", "сколько раз кот ходил в лоток за неделю")
        self.assertIn("11 раз за неделю", reply.text)
        reply = await self.a.handle("d", "сколько раз кот ходил в лоток за месяц")
        self.assertIn("20 раз за месяц", reply.text)
        reply = await self.a.handle("d", "сколько раз кот сегодня ходил в лоток")
        self.assertIn("5 раз сегодня", reply.text)

    async def test_zero_visits_are_phrased_honestly(self):
        self.a.store.record_pet_day("d", self.today(), 0, 0, "Рыжик")
        reply = await self.a.handle("d", "сколько раз кот сегодня ходил в лоток")
        self.assertIn("Сегодня Рыжик ещё не был в лотке", reply.text)
        reply = await self.a.handle("d", "сколько раз кот ходил в лоток за неделю")
        self.assertIn("не записано", reply.text)

    async def test_missing_today_row_falls_back_to_the_device(self):
        self.a.store.record_pet_day("d", self.today(5), 4, 3, "Рыжик")
        self.assertIsNone(self.a.pet_reply("d", "сколько раз кот сегодня ходил в лоток"))

    async def test_voice_journal_lists_days(self):
        self.a.store.record_pet_day("d", self.today(0), 5, 4, "Рыжик")
        self.a.store.record_pet_day("d", self.today(1), 7, 6, "Рыжик")
        reply = await self.a.handle("d", "дневник питомца")
        self.assertIn("Рыжик: 12 раз в дневнике", reply.text)
        self.assertIn("— 5", reply.text)

    async def test_voice_journal_is_honest_when_empty(self):
        reply = await self.a.handle("d", "дневник питомца")
        self.assertIn("пока пуст", reply.text)

    async def test_pet_words_do_not_hijack_other_commands(self):
        self.assertIsNone(self.a.pet_reply("d", "убери лоток"))
        self.assertIsNone(self.a.pet_reply("d", "что с лотком"))
        self.assertIsNone(self.a.pet_reply("d", "убирай всю квартиру по вторникам в десять утра"))

    async def test_panel_route_returns_the_line(self):
        salt = "ab" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("tester", salt + "$" + digest, "admin", "", 0.0))
        self.a.store.db.commit()
        self.a.store.record_pet_day("acc:tester", self.today(), 9, 8, "Рыжик")
        app = FastAPI()
        app.include_router(router(self.a))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://assistant.local") as client:
            self.assertEqual((await client.get("/assistant/pet")).status_code, 401)
            await client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
            body = (await client.get("/assistant/pet")).json()
        self.assertEqual(body["week"], 9)
        self.assertEqual(body["today"], 9)
        self.assertIn("Рыжик: 9 посещений за неделю", body["line"])


if __name__ == "__main__":
    unittest.main()