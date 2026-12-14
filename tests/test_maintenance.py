"""Расходники лотка: чтение счётчиков, голосовые команды, напоминания и карточка «Сегодня»."""
import asyncio
import copy
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alice_server import assistant_panel, maintenance
from alice_server.assistant import Assistant
from alice_server.config import Config

DEVICE = {
    "state": "ready",
    "serial": "TESTSERIAL",
    "waste_bin": {"percent": 66, "uses": 33, "max_uses": 50, "alert_at_uses": 25, "needs_attention": True},
    "deodorant": {"days_left": 20, "alert_enabled": False},
    "today": {"visits": 9, "cleanings": 8},
    "last_visit": {"cat_name": "Чит", "duration_s": 79},
    "last_cleaning": {"ts": 1796845423003, "origin": "auto"},
    "actions": [{"id": "start_clean_up", "enabled": True},
                {"id": "start_flatten", "enabled": True},
                {"id": "reset_counter", "enabled": True}],
}


class FakeLotok:
    def __init__(self, payload=None):
        self.payload = copy.deepcopy(DEVICE if payload is None else payload)
        self.calls = []

    async def _request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/device":
            return self.payload
        if method == "POST":
            return {"action": {"id": (body or {}).get("action"), "phase": "completed", "confirmed": True}}
        return {}


class _FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"state": "charging", "battery": 80}


class _FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        return _FakeResponse()


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.lotok = FakeLotok()
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:1",
                                                           execute=AsyncMock(return_value="Отправляю."), last_ok=True),
                                   emby=SimpleNamespace(session=AsyncMock(return_value=None),
                                                        execute=AsyncMock(return_value="Выключено."),
                                                        tv=SimpleNamespace(power_state=AsyncMock(return_value="on"))),
                                   lotok=self.lotok, music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def alerts(self):
        return [row["text"] for row in self.a.store.db.execute("SELECT text FROM outbox ORDER BY created")]

    def test_parse_reads_counters_and_last_cleaning(self):
        c = maintenance.parse(DEVICE)
        self.assertTrue(c.ok)
        self.assertEqual((c.waste_percent, c.waste_uses, c.waste_max), (66, 33, 50))
        self.assertTrue(c.waste_attention)
        self.assertEqual(c.deodorant_days, 20)
        self.assertEqual((c.visits_today, c.cleanings_today), (9, 8))
        self.assertEqual(c.cat_name, "Чит")
        self.assertAlmostEqual(c.last_cleaning, 1796845423.003, places=2)

    def test_parse_survives_half_empty_payload(self):
        c = maintenance.parse({"state": "ready"})
        self.assertTrue(c.ok)
        self.assertIsNone(c.waste_percent)
        self.assertFalse(c.waste_attention)
        self.assertEqual(maintenance.issues(c), [])
        self.assertEqual(maintenance.short_line(c), "")

    def test_parse_flags_attention_by_ratio_without_device_flag(self):
        c = maintenance.parse({"waste_bin": {"uses": 45, "max_uses": 50, "needs_attention": False}})
        self.assertTrue(c.waste_attention)

    def test_report_mentions_both_consumables(self):
        text = maintenance.report(maintenance.parse(DEVICE))
        self.assertIn("пора опорожнить", text)
        self.assertIn("тридцать три", text)
        self.assertIn("двадцать", text)

    async def test_read_turns_failures_into_unusable_state(self):
        broken = SimpleNamespace(_request=AsyncMock(side_effect=RuntimeError("лоток молчит")))
        c = await maintenance.read(broken)
        self.assertFalse(c.ok)
        self.assertIn("лоток молчит", c.error)

    async def test_read_respects_timeout(self):
        slow = SimpleNamespace(_request=lambda *a, **k: asyncio.sleep(5))
        c = await maintenance.read(slow, timeout=0.05)
        self.assertFalse(c.ok)
        self.assertIn("не ответил", c.error)

    async def test_voice_report_command(self):
        reply = await self.a.handle("d", "что с расходниками")
        self.assertIsNotNone(reply)
        self.assertIn("пора опорожнить", reply.text)

    async def test_voice_reset_counter_posts_action(self):
        reply = await self.a.handle("d", "опорожнил контейнер")
        self.assertIn("обнулён", reply.text)
        posted = [call for call in self.lotok.calls if call[0] == "POST"]
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0][1], "/devices/TESTSERIAL/actions")
        self.assertEqual(posted[0][2], {"action": "reset_counter"})

    async def test_voice_flatten_posts_action(self):
        reply = await self.a.handle("d", "разровнять наполнитель")
        self.assertIn("Разравниваю", reply.text)
        self.assertEqual([call[2] for call in self.lotok.calls if call[0] == "POST"],
                         [{"action": "start_flatten"}])

    async def test_disabled_action_reports_device_reason(self):
        self.lotok.payload["actions"] = [{"id": "reset_counter", "enabled": False, "reason": "Лоток занят."}]
        reply = await self.a.handle("d", "сбрось счётчик контейнера")
        self.assertEqual(reply.text, "Лоток занят.")

    async def test_voice_last_cleaning_time(self):
        reply = await self.a.handle("d", "когда лоток чистили в последний раз")
        self.assertIn("Последняя уборка лотка", reply.text)

    async def test_voice_visits_today(self):
        reply = await self.a.handle("d", "сколько раз кот сегодня ходил в лоток")
        self.assertIn("Чит", reply.text)
        self.assertIn("девять раз", reply.text)

    async def test_poll_announces_once_per_problem(self):
        now = 1000.0
        await self.a.poll_lotok("d", now)
        await self.a.poll_lotok("d", now + 60)
        alerts = self.alerts()
        self.assertEqual(len([a for a in alerts if "опорожнить" in a]), 1)
        self.assertIn("опорожнить", alerts[0])

    async def test_poll_says_nothing_when_everything_is_fine(self):
        self.lotok.payload = {"state": "ready", "waste_bin": {"percent": 5, "uses": 2, "max_uses": 50},
                              "deodorant": {"days_left": 30}}
        await self.a.poll_lotok("d", 1000.0)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.a.store.setting("d", "maintenance_notice", ""), "")

    async def test_poll_reminds_again_after_a_new_problem(self):
        self.lotok.payload = {"state": "ready", "waste_bin": {"percent": 5, "uses": 2, "max_uses": 50},
                              "deodorant": {"days_left": 30}}
        await self.a.poll_lotok("d", 1000.0)
        self.lotok.payload = DEVICE
        await self.a.poll_lotok("d", 2000.0)
        self.assertEqual(len([a for a in self.alerts() if "опорожнить" in a]), 1)

    async def test_notifications_off_means_silence(self):
        self.a.store.set_setting("d", "notifications", False)
        self.svc.connections["d"] = object()
        await self.a.poll_devices(1000.0)
        self.assertEqual(self.alerts(), [])

    async def test_home_report_mentions_consumables(self):
        with patch("alice_server.assistant.httpx", SimpleNamespace(AsyncClient=lambda **kw: _FakeClient())):
            reply = await self.a.handle("d", "как дела дома")
        self.assertIn("Контейнер лотка заполнен на 66 процентов", reply.text)

    async def test_today_card_carries_maintenance_line(self):
        assistant = SimpleNamespace(store=self.a.store, svc=self.svc, tz="Europe/Moscow")
        with patch.object(assistant_panel.webtools, "current_brief", AsyncMock(return_value=None)):
            payload = await assistant_panel._today_payload(assistant, "d")
        self.assertIn("Контейнер лотка", payload["maintenance"])

    async def test_today_card_survives_dead_lotok(self):
        self.lotok._request = AsyncMock(side_effect=RuntimeError("лоток молчит"))
        assistant = SimpleNamespace(store=self.a.store, svc=self.svc, tz="Europe/Moscow")
        with patch.object(assistant_panel.webtools, "current_brief", AsyncMock(return_value=None)):
            payload = await assistant_panel._today_payload(assistant, "d")
        self.assertIsNone(payload["maintenance"])


if __name__ == "__main__":
    unittest.main()