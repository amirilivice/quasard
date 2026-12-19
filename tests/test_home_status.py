"""Отчёт о доме, приветствие при возврате и вечерняя сводка: состав отчёта,
стойкость к мёртвым устройствам и расписание вечерней сводки."""
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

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


class _BrokenClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        raise RuntimeError("устройство молчит")


def _clients(payload):
    return SimpleNamespace(AsyncClient=lambda **kw: _FakeClient(payload))


class HomeStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.vac = SimpleNamespace(base_url="http://127.0.0.1:1", execute=AsyncMock(return_value="Отправляю пылесос."),
                                   last_ok=True)
        self.lotok = SimpleNamespace(_request=AsyncMock(return_value={"state": "ready"}))
        self.emby = SimpleNamespace(session=AsyncMock(return_value=None), execute=AsyncMock(return_value="Выключено."),
                                    tv=SimpleNamespace(power_state=AsyncMock(return_value="on")))
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=self.vac, emby=self.emby, lotok=self.lotok,
                                   music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    async def test_home_report_combines_devices_and_tasks(self):
        # Отчёт показывает напоминания только сегодняшние, поэтому «через час» не должен
        # переходить полночь — иначе тест падает в поздние часы.
        tz = ZoneInfo("Europe/Moscow")
        now = datetime.now(tz)
        due = min(now + timedelta(hours=1), now.replace(hour=23, minute=59, second=0, microsecond=0))
        with patch("alice_server.assistant.httpx", _clients({"state": "charging", "battery": 80})):
            self.a.store.add_job("d", "reminder", "Позвонить маме", due.timestamp(), None)
            self.a.store.add_item("d", "todo", "Вынести мусор")
            text = await self.a.handle("d", "как дела дома")
        self.assertIn("Пылесос заряжается на базе, заряд 80 процентов.", text.text)
        self.assertIn("Лоток готов к работе.", text.text)
        self.assertIn("Позвонить маме", text.text)
        self.assertIn("Вынести мусор", text.text)

    async def test_home_report_survives_dead_devices(self):
        with patch("alice_server.assistant.httpx", SimpleNamespace(AsyncClient=lambda **kw: _BrokenClient())):
            self.lotok._request = AsyncMock(side_effect=RuntimeError("лоток молчит"))
            text = await self.a.handle("d", "что дома")
        self.assertIn("Пылесос сейчас не отвечает.", text.text)
        self.assertIn("Лоток сейчас не отвечает.", text.text)
        self.assertIn("На сегодня записанных напоминаний нет.", text.text)

    async def test_homecoming_greets_and_offers_without_touching_devices(self):
        with patch("alice_server.assistant.httpx", _clients({"state": "idle", "battery": 100})):
            text = await self.a.handle("d", "я дома")
        self.assertTrue(text.text.startswith("С возвращением!"))
        self.assertIn("Отдыхай", text.text)
        # Состояние читаем, но ничего не выполняем без просьбы.
        self.vac.execute.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_evening_lists_tomorrow_and_unfinished_todos(self):
        tz = ZoneInfo("Europe/Moscow")
        due = (datetime.now(tz) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        self.a.store.add_job("d", "reminder", "Врач", due.timestamp(), None)
        self.a.store.add_item("d", "todo", "Вынести мусор")
        text = await self.a.handle("d", "вечерняя сводка")
        self.assertIn("Врач", text.text)
        self.assertIn("Вынести мусор", text.text)
        self.assertTrue(text.text.endswith("Спокойного вечера."))

    async def test_evening_schedule_and_cancel(self):
        text = await self.a.handle("d", "включи вечернюю сводку каждый день в девять вечера")
        self.assertIn("Вечерняя сводка настроена", text.text)
        active = [j for j in self.a.store.jobs("d", ("evening",))]
        self.assertEqual(len(active), 1)
        self.assertEqual(datetime.fromtimestamp(active[0]["due"], ZoneInfo("Europe/Moscow")).hour, 21)
        text = await self.a.handle("d", "отключи вечернюю сводку")
        self.assertIn("отключена", text.text)
        self.assertEqual([j for j in self.a.store.jobs("d", ("evening",))], [])

    async def test_evening_job_speaks_evening_text(self):
        jid = self.a.store.add_job("d", "evening", "Вечерняя сводка", time.time() - 5, None)
        job = self.a.store.job(jid, "d")
        await self.a.perform_job(job, time.time())
        rows = self.a.store.db.execute("SELECT text FROM outbox ORDER BY created").fetchall()
        self.assertIn("Спокойного вечера.", rows[0]["text"])


if __name__ == "__main__":
    unittest.main()