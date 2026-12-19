"""Устройства и медиа: напоминание после уборки, отложенная стыковка, статус ТВ,
отклонённые фильмы в рекомендациях, интенты музыки и местоимения пылесоса."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alice_server import intents
from alice_server import vacuum as vacuum_mod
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


class AssistantDeviceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.vac = SimpleNamespace(base_url="http://127.0.0.1:1",
                                   execute=AsyncMock(return_value="Отправляю пылесос."), last_ok=True)
        self.emby = SimpleNamespace(session=AsyncMock(return_value=None), execute=AsyncMock(return_value="Выключено."),
                                    tv=SimpleNamespace(power_state=AsyncMock(return_value="on")))
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=self.vac, emby=self.emby, music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    async def run_condition(self, jid, now, state, error=None):
        payload = {"state": state}
        if error is not None:
            payload["error"] = error
        with patch("alice_server.assistant.httpx",
                   SimpleNamespace(AsyncClient=lambda **kw: _FakeClient(payload))):
            await self.a.check_condition(self.a.store.job(jid, "s"), now)

    def add_done_job(self, now, seen_running=False, created_at=None):
        return self.a.store.add_job("s", "reminder", "проверка связи", now,
                                    payload={"condition": "vacuum_done", "seen_running": seen_running,
                                             "created_at": created_at if created_at is not None else now})

    async def test_reminder_waits_for_run_then_fires_on_dock(self):
        now = time.time()
        jid = self.add_done_job(now)
        await self.run_condition(jid, now, "charging")
        self.assertEqual(self.a.store.job(jid, "s")["status"], "active")
        self.assertFalse(json.loads(self.a.store.job(jid, "s")["payload"])["seen_running"])
        self.assertEqual(self.a.store.pending(now + 1), [])
        await self.run_condition(jid, now + 20, "cleaning")
        self.assertTrue(json.loads(self.a.store.job(jid, "s")["payload"])["seen_running"])
        await self.run_condition(jid, now + 40, "charging")
        self.assertEqual(self.a.store.job(jid, "s")["status"], "done")
        rows = self.a.store.pending(now + 41)
        self.assertEqual(len(rows), 1)
        self.assertIn("проверка связи", rows[0]["text"])

    async def test_error_state_reports_and_closes(self):
        now = time.time()
        jid = self.add_done_job(now)
        await self.run_condition(jid, now, "cleaning")
        await self.run_condition(jid, now + 15, "error", error="заедла щётка")
        self.assertEqual(self.a.store.job(jid, "s")["status"], "done")
        text = self.a.store.pending(now + 20)[0]["text"]
        self.assertIn("ошибке", text)
        self.assertIn("заедла щётка", text)

    async def test_docked_at_creation_times_out(self):
        now = time.time()
        jid = self.add_done_job(now, created_at=now - 22000)
        await self.run_condition(jid, now, "charging")
        self.assertEqual(self.a.store.job(jid, "s")["status"], "done")
        self.assertIn("так и не поехал", self.a.store.pending(now + 1)[0]["text"])

    async def test_stuck_cleaning_times_out(self):
        now = time.time()
        jid = self.add_done_job(now, seen_running=True, created_at=now - 22000)
        await self.run_condition(jid, now, "cleaning")
        self.assertEqual(self.a.store.job(jid, "s")["status"], "done")
        self.assertIn("не вернулся на базу", self.a.store.pending(now + 1)[0]["text"])

    async def test_delayed_vacuum_dock(self):
        reply = await self.a.handle("s", "отправь пылесос на базу через 10 минут")
        self.assertIn("на базу", reply.text)
        jobs = self.a.store.jobs("s", ("action",))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(json.loads(jobs[0]["payload"])["action"], "vacuum_dock")
        self.assertGreater(jobs[0]["due"], time.time() + 500)

    async def test_tv_power_state_is_answered(self):
        reply = await self.a.handle("s", "телевизор включен")
        self.assertEqual(reply.text, "Телевизор включён.")
        self.emby.tv.power_state = AsyncMock(return_value=None)
        reply = await self.a.handle("s", "телевизор выключен?")
        self.assertIn("не отвечает", reply.text)

    async def test_rejected_movie_is_saved_and_not_recommended(self):
        self.a.store.set_context("s", selected_media={"Name": "Проклятие", "Type": "Movie"})
        reply = await self.a.handle("s", "это не буду смотреть")
        self.assertIn("Проклятие", reply.text)
        rejected = self.a.store.memories("s", kinds=("rejected",))
        self.assertEqual([m["title"] for m in rejected], ["Проклятие"])

        acct = Path(self.tmp.name) / "emby-account.json"
        acct.write_text(json.dumps({"user_id": "u1"}))
        self.emby.account = acct
        self.emby._request = AsyncMock(return_value={
            "Items": [{"Id": "1", "Name": "Проклятие", "Type": "Movie", "ProductionYear": 2020},
                      {"Id": "2", "Name": "Чужие", "Type": "Movie", "ProductionYear": 1979}],
            "TotalRecordCount": 2})
        reply = await self.a.recommend("s", "что посмотреть фильм")
        self.assertIn("Чужие", reply.text)
        self.assertNotIn("Проклятие", reply.text)

    async def test_room_followup_uses_recent_vacuum_command(self):
        self.a.store.set_setting("s", "vacuum_last", {"room": "кухня", "mode": "vacuum", "ts": time.time()})
        reply = await self.a.handle("s", "убери")
        self.vac.execute.assert_awaited_once()
        self.assertEqual(reply.text, "Отправляю пылесос.")
        command = self.vac.execute.await_args.args[0]
        self.assertEqual((command.room, command.mode, command.action), ("кухня", "vacuum", "clean"))

    async def test_stale_vacuum_command_asks_for_room(self):
        self.a.store.set_setting("s", "vacuum_last", {"room": "кухня", "mode": "vacuum", "ts": time.time() - 1000})
        reply = await self.a.handle("s", "убери")
        self.assertTrue(reply.listen)
        self.assertIn("Какую комнату", reply.text)
        self.vac.execute.assert_not_awaited()


class IntentTests(unittest.TestCase):
    def test_music_further_means_next(self):
        self.assertEqual(intents.match_music("включи музыку дальше"), ("next", ""))
        self.assertEqual(intents.match_music("музыку дальше"), ("next", ""))
        self.assertEqual(intents.match_music("поставь музыку дальше пожалуйста"), ("next", ""))

    def test_position_questions_mean_what(self):
        self.assertEqual(intents.match_music("какая минута"), ("what", ""))
        self.assertEqual(intents.match_music("сколько минут уже играет"), ("what", ""))
        self.assertEqual(intents.match_music("на какой минуте"), ("what", ""))
        self.assertEqual(intents.match_music("что играет"), ("what", ""))

    def test_search_is_not_broken(self):
        self.assertEqual(intents.match_music("включи дельфин"), ("search", "дельфин"))


class VacuumMatchTests(unittest.TestCase):
    def test_pronouns_and_discourse_prefixes(self):
        self.assertEqual(vacuum_mod.match("отправь его на базу"), vacuum_mod.VacuumCommand(None, "vacuum", "dock"))
        command = vacuum_mod.match("отправь его в кабинет")
        self.assertEqual((command.room, command.mode, command.action), ("кабинет", "vacuum", "clean"))
        command = vacuum_mod.match("а теперь помой")
        self.assertEqual((command.room, command.mode, command.action), (None, "mop", "clean"))

    def test_plain_commands_still_work(self):
        command = vacuum_mod.match("убери кухню")
        self.assertEqual((command.room, command.mode, command.action), ("кухня", "vacuum", "clean"))
        self.assertEqual(vacuum_mod.match("отправь пылесос на базу"), vacuum_mod.VacuumCommand(None, "vacuum", "dock"))
        self.assertIsNone(vacuum_mod.match("включи музыку"))


if __name__ == "__main__":
    unittest.main()