"""Журнал дома: запись событий, счётчики, голосовые команды и страница панели."""
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alice_server.assistant import Assistant
from alice_server.config import Config


class _FakeClient:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        payload = self._payload

        class _R:
            def raise_for_status(self):
                pass

            def json(self):
                return payload

        return _R()


class EventLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.lotok = SimpleNamespace(_request=AsyncMock(return_value={"state": "ready"}))
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:1"),
                                   emby=SimpleNamespace(session=AsyncMock(return_value=None),
                                                        execute=AsyncMock(return_value="Готово.")),
                                   lotok=self.lotok, music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def kinds(self, device="d"):
        return [row["kind"] for row in self.a.store.events(device, limit=100)]

    def test_events_keep_newest_and_respect_limit(self):
        for index in range(5):
            self.a.log_event("d", "vacuum", f"состояние {index}")
        rows = self.a.store.events("d", limit=3)
        self.assertEqual([row["title"] for row in rows], ["состояние 4", "состояние 3", "состояние 2"])
        self.assertEqual(self.a.store.count_events("d"), 5)

    def test_events_are_isolated_per_device(self):
        self.a.log_event("d", "vacuum", "уборка")
        self.a.log_event("other", "lotok_cleaned", "очистка")
        self.assertEqual(self.kinds("d"), ["vacuum"])
        self.assertEqual(self.kinds("other"), ["lotok_cleaned"])

    def test_journal_is_capped_per_device(self):
        with patch.object(type(self.a.store), "EVENT_KEEP", 3):
            for index in range(6):
                self.a.log_event("d", "vacuum", f"состояние {index}")
        rows = self.a.store.events("d", limit=50)
        self.assertEqual([row["title"] for row in rows], ["состояние 5", "состояние 4", "состояние 3"])

    def test_broken_journal_write_does_not_break_caller(self):
        with patch.object(self.a.store, "add_event", side_effect=RuntimeError("база занята")):
            self.a.log_event("d", "vacuum", "уборка")  # не должно бросить

    async def test_lotok_cycle_and_error_are_logged(self):
        self.lotok._request = AsyncMock(side_effect=[{"state": "cleaning"}, {"state": "ready"}, {"state": "error"}])
        await self.a.poll_lotok("d", 1000.0)
        await self.a.poll_lotok("d", 1060.0)
        await self.a.poll_lotok("d", 1120.0)
        self.assertIn("lotok_cleaned", self.kinds())
        self.assertIn("lotok_error", self.kinds())

    async def test_vacuum_state_change_is_logged_once(self):
        states = iter([{"state": "cleaning"}, {"state": "charging"}, {"state": "charging"}])
        with patch("alice_server.assistant.httpx",
                   SimpleNamespace(AsyncClient=lambda **kw: _FakeClient(next(states)))):
            await self.a.poll_vacuum("d", 1000.0)
            await self.a.poll_vacuum("d", 1060.0)
            await self.a.poll_vacuum("d", 1120.0)
        self.assertEqual(self.kinds().count("vacuum"), 1)

    async def test_consumables_alert_is_logged(self):
        self.lotok._request = AsyncMock(return_value={
            "state": "ready", "waste_bin": {"percent": 90, "uses": 45, "max_uses": 50, "needs_attention": True}})
        await self.a.poll_lotok("d", 1000.0)
        self.assertIn("consumables", self.kinds())

    async def test_connection_loss_and_recovery_are_logged(self):
        # «now» должен быть настоящим: порог повторного уведомления считается от wall-clock.
        start = time.time()
        self.lotok._request = AsyncMock(side_effect=RuntimeError("лоток молчит"))
        self.a.store.set_setting("d", "lotok_failures", 2)
        await self.a.poll_lotok("d", start)
        self.assertIn("device_offline", self.kinds())
        self.lotok._request = AsyncMock(return_value={"state": "ready"})
        self.a.store.set_setting("d", "lotok_failures", 3)
        await self.a.poll_lotok("d", start + 60)
        self.assertIn("device_online", self.kinds())

    async def test_finished_todo_is_logged(self):
        # personal() получает уже нормализованную фразу — так её вызывает handle().
        self.a.store.add_item("d", "todo", "вынести мусор")
        reply = self.a.personal("d", "дело выполнено вынести мусор")
        self.assertEqual(reply.text, "Готово.")
        self.assertIn("todo_done", self.kinds())

    async def test_job_outcome_is_logged(self):
        self.a.action = AsyncMock(return_value="Готово.")
        jid = self.a.store.add_job("d", "action", "Пылесос на базу", time.time() - 1, None, {"action": "vacuum_dock"})
        await self.a.perform_job(self.a.store.job(jid, "d"), time.time())
        self.assertIn("job_done", self.kinds())
        bad = self.a.store.add_job("d", "action", "Сломанное задание", time.time() - 1, None, {})
        await self.a.perform_job(self.a.store.job(bad, "d"), time.time())
        self.assertIn("job_failed", self.kinds())

    async def test_voice_digest_counts_events(self):
        for kind in ("lotok_cleaned", "lotok_cleaned", "todo_done"):
            self.a.log_event("d", kind, "дело")
        reply = await self.a.handle("d", "что нового дома")
        self.assertIn("лоток убирался — 2", reply.text)
        self.assertIn("закрыто дело — 1", reply.text)

    async def test_voice_digest_when_quiet(self):
        reply = await self.a.handle("d", "что ты сегодня сделала")
        self.assertIn("событий дома не было", reply.text)

    async def test_voice_counts_lotok_cleanings_per_period(self):
        self.a.log_event("d", "lotok_cleaned", "уборка")
        self.a.log_event("d", "lotok_cleaned", "уборка")
        with self.a.store.db:
            self.a.store.db.execute("UPDATE events SET ts=? WHERE id=(SELECT MIN(id) FROM events)",
                                    (time.time() - 10 * 86400,))
        reply = await self.a.handle("d", "сколько раз убирался лоток за неделю")
        self.assertIn("1 раз за неделю", reply.text)
        reply = await self.a.handle("d", "сколько раз лоток чистили за месяц")
        self.assertIn("2 раза за месяц", reply.text)

    async def test_voice_pet_visits_still_goes_to_maintenance(self):
        self.lotok._request = AsyncMock(return_value={"state": "ready", "today": {"visits": 4, "cleanings": 2}})
        reply = await self.a.handle("d", "сколько раз кот сегодня ходил в лоток")
        self.assertIn("был в лотке", reply.text)

    async def test_events_route_returns_labels_and_filters(self):
        # Контракт, который читает и веб-панель, и нативный экран «Журнал дома».
        import hashlib
        from fastapi import FastAPI
        import httpx
        from alice_server.assistant_panel import router
        salt = "cd" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("tester", salt + "$" + digest, "admin", "", time.time()))
        self.a.store.db.commit()
        self.a.log_event("acc:tester", "lotok_cleaned", "Лоток завершил цикл очистки")
        self.a.log_event("acc:tester", "todo_done", "Вынести мусор")
        app = FastAPI()
        app.include_router(router(self.a))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://assistant.local") as client:
            await client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
            rows = (await client.get("/assistant/events")).json()["events"]
            self.assertEqual({r["label"] for r in rows}, {"лоток убирался", "закрыто дело"})
            self.assertEqual({r["title"] for r in rows}, {"Лоток завершил цикл очистки", "Вынести мусор"})
            only = (await client.get("/assistant/events?kind=lotok_cleaned")).json()["events"]
            self.assertEqual([r["label"] for r in only], ["лоток убирался"])

    async def test_events_route_requires_login(self):
        from alice_server import assistant_panel
        from fastapi import FastAPI
        import httpx
        self.a.log_event("d", "lotok_cleaned", "Лоток завершил цикл очистки")
        app = FastAPI()
        app.include_router(assistant_panel.router(self.a))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://assistant.local") as client:
            self.assertEqual((await client.get("/assistant/events")).status_code, 401)


if __name__ == "__main__":
    unittest.main()