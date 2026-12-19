"""Эндпоинты сценариев: разбор ничего не исполняет, запуск исполняет по порядку и явно."""
import asyncio
import hashlib
import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from alice_server.assistant import Assistant
from alice_server.assistant_panel import router
from alice_server.config import Config


class ScenarioEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = tmp.name
        cfg.memory.enabled = False
        self.calls = []

        self.emby_commands = []

        async def emby_execute(command, device):
            self.emby_commands.append(command)
            self.calls.append(("emby", command.action))
            return "ТВ: " + command.action

        async def vacuum_execute(command):
            self.calls.append(("vacuum", command.room, command.mode, command.action))
            return "Пылесос: " + command.action

        async def lotok_clean():
            self.calls.append(("lotok", "clean"))
            return "Лоток очищен."

        self.lotok_requests = []

        async def lotok_request(method, path, body=None):
            self.lotok_requests.append((method, path, body))
            if path == "/device":
                return {"state": "ready", "serial": "S1",
                        "actions": [{"id": "start_flatten", "enabled": True},
                                    {"id": "start_clean_up", "enabled": True}]}
            return {"action": {"phase": "done"}}

        self.music_calls = []
        calls = self.music_calls

        class FakeSession:
            svc = None

            async def speak_directives(self, directives):
                calls.append("pause")
                FakeSession.svc.music.player_states.setdefault("d", {})["PlayerState"] = "Paused"

        self.svc = SimpleNamespace(
            cfg=cfg, connections={"d": [FakeSession()]},
            dialog=SimpleNamespace(reset=lambda d: None),
            emby=SimpleNamespace(execute=emby_execute),
            vacuum=SimpleNamespace(execute=vacuum_execute, base_url="http://127.0.0.1:9"),
            lotok=SimpleNamespace(_request=lotok_request, clean=lotok_clean),
            music=SimpleNamespace(player_states={}, enabled=True,
                                  start_wave=AsyncMock(), step=AsyncMock(return_value=object()),
                                  play_directives=AsyncMock(return_value=[{"name": "audio_play"}]),
                                  pause_directives=AsyncMock(return_value=[{"type": "pause"}])),
        )
        FakeSession.svc = self.svc
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)
        app = FastAPI()
        app.include_router(router(self.a))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://assistant.local")
        self.addAsyncCleanup(self.client.aclose)
        salt = "ab" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("tester", salt + "$" + digest, "admin", "", time.time()))
        self.a.store.db.commit()
        await self.client.post("/assistant/login", json={"username": "tester", "password": "secret123"})

    async def test_parse_requires_session(self):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app_for_anon()),
                                   base_url="http://assistant.local")
        response = await client.post("/assistant/scenario/parse", json={"text": "выключи телевизор"})
        await client.aclose()
        self.assertEqual(response.status_code, 401)

    def app_for_anon(self):
        app = FastAPI()
        app.include_router(router(self.a))
        return app

    async def test_parse_returns_steps_and_calls_nothing(self):
        response = await self.client.post("/assistant/scenario/parse",
                                          json={"text": "выключи телевизор, поставь музыку на паузу "
                                                        "и отправь пылесос на базу"})
        self.assertEqual(response.status_code, 200)
        steps = response.json()["steps"]
        self.assertEqual([s["action"] for s in steps], ["tv_off", "music_off", "vacuum_dock"])
        self.assertEqual(self.calls, [], "разбор не должен ничего исполнять")
        self.assertEqual(self.lotok_requests, [])
        self.assertEqual(self.a.store.setting("d", "custom_scenarios", []), [],
                         "разбор не должен ничего сохранять")

    async def test_parse_marks_unknown_and_negation_without_guessing(self):
        response = await self.client.post("/assistant/scenario/parse",
                                          json={"text": "не выключай телевизор и сделай потише там"})
        steps = response.json()["steps"]
        self.assertEqual([s["status"] for s in steps], ["negation", "ambiguous"])
        self.assertEqual(self.calls, [])

    async def test_save_keeps_old_shape_and_new_action(self):
        body = {"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off", "lotok_flatten"]},
            {"label": "старый", "actions": ["tv_off", "music_off"]},
            {"label": "с мусором", "actions": ["tv_off", "hack"]},
        ]}
        response = await self.client.post("/assistant/settings", json=body)
        self.assertEqual(response.status_code, 200)
        saved = self.a.store.setting("d", "custom_scenarios", [])
        self.assertEqual(saved[0], {"label": "вечер", "actions": ["tv_off", "lotok_flatten"]})
        self.assertEqual(saved[1], {"label": "старый", "actions": ["tv_off", "music_off"]})
        self.assertEqual(saved[2], {"label": "с мусором", "actions": ["tv_off"]})
        self.assertEqual(self.calls, [], "сохранение не исполняет действия")

    async def test_run_requires_session(self):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app_for_anon()),
                                   base_url="http://assistant.local")
        response = await client.post("/assistant/scenario/run", json={"label": "вечер"})
        await client.aclose()
        self.assertEqual(response.status_code, 401)

    async def test_run_executes_in_order_and_reports_each_step(self):
        await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_on", "vacuum_dock", "lotok_clean"]}]})
        self.assertEqual(self.calls, [])
        response = await self.client.post("/assistant/scenario/run", json={"label": "вечер"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.calls, [("emby", "on"), ("vacuum", "все", "vacuum", "dock"), ("lotok", "clean")])
        self.assertEqual(len(response.json()["replies"]), 3)

    async def test_run_unknown_label_is_404(self):
        response = await self.client.post("/assistant/scenario/run", json={"label": "нет такого"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.calls, [])

    async def test_voice_run_uses_the_same_path(self):
        self.a.store.set_setting("d", "custom_scenarios", [{"label": "вечер", "actions": ["tv_on", "lotok_clean"]}])
        reply = await self.a.handle("d", "включи сценарий вечер")
        self.assertEqual(self.calls, [("emby", "on"), ("lotok", "clean")])
        self.assertIn("ТВ", reply.text)

    async def test_music_step_goes_through_transport(self):
        self.a.store.set_setting("d", "custom_scenarios", [{"label": "пауза", "actions": ["music_off"]}])
        await self.a.handle("d", "включи сценарий пауза")
        self.assertEqual(self.music_calls, ["pause"])

    async def test_music_on_step_starts_wave_and_sends_directives(self):
        self.a.store.set_setting("d", "custom_scenarios", [{"label": "музыка", "actions": ["music_on"]}])
        reply = await self.a.handle("d", "включи сценарий музыка")
        self.a.svc.music.start_wave.assert_awaited_once_with("d")
        self.a.svc.music.step.assert_awaited_once_with("d", 1)
        self.assertIn("Включаю музыку", reply.text)
        # speak_directives ушла на станцию (маркер "pause" пишет фейковая сессия)
        self.assertEqual(self.music_calls, ["pause"])

    async def test_music_on_without_connection_is_honest(self):
        self.svc.connections = {}
        answer = await self.a.action("d", "music_on")
        self.assertIn("не подключена", answer)
        self.a.svc.music.start_wave.assert_not_called()

    async def test_music_on_when_disabled_is_honest(self):
        self.svc.music.enabled = False
        answer = await self.a.action("d", "music_on")
        self.assertIn("недоступна", answer)
        self.a.svc.music.start_wave.assert_not_called()

    async def test_music_on_when_already_playing_does_not_restart(self):
        self.svc.music.player_states["d"] = {"PlayerState": "Playing"}
        answer = await self.a.action("d", "music_on")
        self.assertIn("уже играет", answer)
        self.a.svc.music.start_wave.assert_not_called()

    async def test_music_on_is_saved_in_custom_scenarios(self):
        await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "утро", "actions": ["music_on", "hack"]}]})
        saved = self.a.store.setting("d", "custom_scenarios", [])
        self.assertEqual(saved[0]["actions"], ["music_on"])

    async def test_music_on_network_failure_is_honest(self):
        self.a.svc.music.start_wave = AsyncMock(side_effect=RuntimeError("сеть упала"))
        answer = await self.a.action("d", "music_on")
        self.assertEqual(answer, "Не получилось включить музыку.")

    async def test_scene_rejects_music_on_and_off_together(self):
        response = await self.client.post("/assistant/settings",
                                          json={"scene_away": ["music_off", "music_on"]})
        self.assertEqual(response.status_code, 422)
        response = await self.client.post("/assistant/settings", json={"scene_away": ["music_on"]})
        self.assertEqual(response.status_code, 200)

    async def test_search_choice_plays_exact_item(self):
        self.a.store.set_context("d", pending="media_choice",
                                 choices=[{"Id": "1", "Name": "Форсаж", "Type": "Movie", "ProductionYear": 2001},
                                          {"Id": "2", "Name": "Форсаж", "Type": "Movie", "ProductionYear": 2010}],
                                 media_command={"action": "find", "title": "форсаж", "kind": "Movie"})
        reply = await self.a.handle("d", "форсаж")
        self.assertIn("одинаковые названия", reply.text)
        self.assertEqual(self.emby_commands, [])
        reply = await self.a.handle("d", "второй")
        cmd = self.emby_commands[-1]
        self.assertEqual((cmd.action, cmd.item_id, cmd.kind, cmd.title), ("play", "2", "Movie", "Форсаж 2010"))

    async def test_expired_search_context_is_ignored(self):
        self.a.store.set_context("d", pending="media_choice",
                                 choices=[{"Id": "9", "Name": "Форсаж", "Type": "Movie"}],
                                 media_command={"action": "find"})
        self.a.store.db.execute("UPDATE context SET updated=? WHERE device=?", (time.time() - 700, "d"))
        self.a.store.db.commit()
        await self.a.handle("d", "второй")
        self.assertEqual(self.emby_commands, [])

    async def test_search_context_is_per_device(self):
        self.a.store.set_context("d", pending="media_choice",
                                 choices=[{"Id": "9", "Name": "Форсаж", "Type": "Movie"}],
                                 media_command={"action": "find"})
        await self.a.handle("e", "второй")
        self.assertEqual(self.emby_commands, [])

    async def test_search_choice_requires_same_dialog_session(self):
        choices = [{"Id": "9", "Name": "Форсаж", "Type": "Movie"}]
        media = {"action": "find"}
        self.a.store.set_context("d", pending="media_choice", dialog="seans-A",
                                 choices=choices, media_command=media)
        reply = await self.a.handle("d", "второй", dialog="seans-B")
        self.assertIn("устарел", reply.text)
        self.assertEqual(self.emby_commands, [])
        self.a.store.set_context("d", pending="media_choice", dialog="seans-A",
                                 choices=choices, media_command=media)
        await self.a.handle("d", "первый", dialog="seans-A")
        cmd = self.emby_commands[-1]
        self.assertEqual((cmd.action, cmd.item_id, cmd.kind), ("play", "9", "Movie"))

    async def test_number_out_of_list_range_asks_again(self):
        self.a.store.set_context("d", pending="media_choice", dialog="s",
                                 choices=[{"Id": "9", "Name": "Форсаж", "Type": "Movie"}],
                                 media_command={"action": "find"})
        reply = await self.a.handle("d", "номер пять", dialog="s")
        self.assertIn("от 1 до 1", reply.text)
        self.assertEqual(self.emby_commands, [])

    async def test_duplicate_labels_are_rejected(self):
        response = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off"]}, {"label": "ВЕЧЕР", "actions": ["tv_on"]}]})
        self.assertEqual(response.status_code, 422)

    async def test_more_than_twelve_scenarios_are_rejected(self):
        scenarios = [{"label": f"с{i}", "actions": ["tv_off"]} for i in range(13)]
        response = await self.client.post("/assistant/settings", json={"custom_scenarios": scenarios})
        self.assertEqual(response.status_code, 422)

    async def test_panel_reads_scenarios_under_the_same_key_as_settings(self):
        self.svc.connections["st"] = []
        await self.client.post("/assistant/settings",
                               json={"custom_scenarios": [{"label": "вечер", "actions": ["tv_off"]}]})
        body = (await self.client.get("/assistant/data")).json()
        self.assertEqual([s["label"] for s in body["custom_scenarios"]], ["вечер"])

    async def test_flatten_step_goes_through_lotok_action(self):
        self.a.store.set_setting("d", "custom_scenarios", [{"label": "разровнять", "actions": ["lotok_flatten"]}])
        await self.a.handle("d", "разровнять")
        posted = [call for call in self.lotok_requests if call[0] == "POST"]
        self.assertEqual(posted[-1][2], {"action": "start_flatten"})


class ScenarioRunsTests(unittest.IsolatedAsyncioTestCase):
    """Раунд 23: контракты панели для отложенных шагов — состояние запусков, отмена, явные задержки."""

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = tmp.name
        cfg.memory.enabled = False
        self.svc = SimpleNamespace(cfg=cfg, connections={"d": []},
                                   dialog=SimpleNamespace(reset=lambda d: None),
                                   emby=SimpleNamespace(execute=AsyncMock(return_value="ТВ")),
                                   vacuum=SimpleNamespace(execute=AsyncMock(return_value="Пылесос")),
                                   lotok=SimpleNamespace(clean=AsyncMock(return_value="Лоток")),
                                   music=SimpleNamespace(enabled=False, player_states={}, sessions={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)
        app = FastAPI()
        app.include_router(router(self.a))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://assistant.local")
        self.addAsyncCleanup(self.client.aclose)
        salt = "ab" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("tester", salt + "$" + digest, "admin", "", time.time()))
        self.a.store.db.commit()
        r = await self.client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
        self.assertEqual(r.status_code, 200)

    def delayed(self, status="active", due=None, label="вечер", action="tv_off", missed=False, device="d"):
        payload = {"action": action, "scenario": label, "delayed": True}
        if missed:
            payload["missed_downtime"] = True
        jid = self.a.store.add_job(device, "action", f"{label}: {action}",
                                   due if due is not None else time.time() + 600, payload=payload)
        if status != "active":
            self.a.store.update_job(jid, device, status=status)
        return jid

    async def test_runs_report_real_states_and_times(self):
        now = time.time()
        jw = self.delayed(due=now + 600)
        jd = self.delayed(status="done", due=now - 60)
        jc = self.delayed(status="cancelled", due=now - 60)
        je = self.delayed(status="failed", due=now - 60)
        jm = self.delayed(status="failed", due=now - 60, missed=True)
        self.delayed(due=now + 600, label="утро")
        r = await self.client.get("/assistant/scenario/runs", params={"label": "вечер"})
        self.assertEqual(r.status_code, 200)
        runs = {row["id"]: row for row in r.json()["runs"]}
        self.assertEqual(set(runs), {jw, jd, jc, je, jm})
        self.assertEqual(runs[jw]["status"], "active")
        self.assertFalse(runs[jw]["missed"])
        self.assertEqual(runs[jw]["action"], "tv_off")
        self.assertTrue(runs[jm]["missed"])
        self.assertGreater(runs[jw]["due"], now)

    async def test_runs_require_label_and_ignore_other_devices(self):
        r = await self.client.get("/assistant/scenario/runs")
        self.assertEqual(r.status_code, 422)
        self.delayed(device="s2")
        r = await self.client.get("/assistant/scenario/runs", params={"label": "вечер"})
        self.assertEqual(r.json()["runs"], [])

    async def test_cancel_pending_run_only(self):
        jid = self.delayed()
        r = await self.client.post("/assistant/scenario/cancel", json={"id": jid, "label": "вечер"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.a.store.job(jid, "d")["status"], "cancelled")
        r2 = await self.client.post("/assistant/scenario/cancel", json={"id": jid, "label": "вечер"})
        self.assertEqual(r2.status_code, 409)

    async def test_cancel_does_not_touch_other_runs_or_scenario(self):
        j1 = self.delayed(label="вечер")
        j2 = self.delayed(label="утро")
        self.a.store.set_setting("d", "custom_scenarios", [{"label": "вечер", "actions": ["tv_off"], "delays": {"tv_off": 600}}])
        r = await self.client.post("/assistant/scenario/cancel", json={"id": j1, "label": "вечер"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.a.store.job(j2, "d")["status"], "active")
        self.assertEqual(self.a.store.setting("d", "custom_scenarios", [])[0]["delays"], {"tv_off": 600})

    async def test_cancel_rejects_wrong_label_and_unknown_run(self):
        jid = self.delayed(label="вечер")
        r = await self.client.post("/assistant/scenario/cancel", json={"id": jid, "label": "утро"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.a.store.job(jid, "d")["status"], "active")
        r = await self.client.post("/assistant/scenario/cancel", json={"id": 999999, "label": "вечер"})
        self.assertEqual(r.status_code, 404)

    async def test_cancel_done_run_is_refused(self):
        jid = self.delayed(status="done", due=time.time() - 60)
        r = await self.client.post("/assistant/scenario/cancel", json={"id": jid, "label": "вечер"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.a.store.job(jid, "d")["status"], "done")

    async def test_explicit_and_absent_delays_are_distinct(self):
        self.a.store.set_setting("d", "custom_scenarios",
                                [{"label": "вечер", "actions": ["music_on", "tv_off"], "delays": {"tv_off": 1200}}])
        await self.client.post("/assistant/settings",
                               json={"custom_scenarios": [{"label": "вечер", "actions": ["music_on", "tv_off"], "delays": {}}]})
        self.assertEqual(self.a.store.setting("d", "custom_scenarios")[0].get("delays", {}), {})
        await self.client.post("/assistant/settings",
                               json={"custom_scenarios": [{"label": "вечер", "actions": ["music_on", "tv_off"], "delays": {"tv_off": 300}}]})
        self.assertEqual(self.a.store.setting("d", "custom_scenarios")[0]["delays"], {"tv_off": 300})
        self.a.store.set_setting("d", "custom_scenarios",
                                [{"label": "вечер", "actions": ["music_on", "tv_off"], "delays": {"tv_off": 600}}])
        await self.client.post("/assistant/settings",
                               json={"custom_scenarios": [{"label": "вечер", "actions": ["music_on", "tv_off"]}]})
        self.assertEqual(self.a.store.setting("d", "custom_scenarios")[0]["delays"], {"tv_off": 600})
        await self.client.post("/assistant/settings",
                               json={"custom_scenarios": [{"label": "вечер", "actions": ["tv_off"], "delays": {"tv_on": 60, "tv_off": "abc"}}]})
        self.assertEqual(self.a.store.setting("d", "custom_scenarios")[0].get("delays", {}), {})

    async def test_job_cancel_hardening(self):
        jid = self.a.store.add_job("acc:tester", "reminder", "напоминание", time.time() + 60)
        r = await self.client.post("/assistant/job", json={"action": "cancel", "id": jid})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.a.store.job(jid, "acc:tester")["status"], "cancelled")
        jid2 = self.a.store.add_job("acc:tester", "reminder", "прошлое", time.time() + 60)
        self.a.store.update_job(jid2, "acc:tester", status="done")
        r = await self.client.post("/assistant/job", json={"action": "cancel", "id": jid2})
        self.assertEqual(r.status_code, 409)
        r = await self.client.post("/assistant/job", json={"action": "cancel", "id": 999999})
        self.assertEqual(r.status_code, 404)

    async def test_mark_missed_stamps_payload_for_panel(self):
        jid = self.a.store.add_job("d", "action", "вечер: tv_off", time.time() - 10,
                                   payload={"action": "tv_off", "scenario": "вечер", "delayed": True})
        self.assertEqual(self.a.store.mark_missed(time.time()), 1)
        row = self.a.store.db.execute("SELECT status, payload FROM jobs WHERE id=?", (jid,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertTrue(json.loads(row["payload"])["missed_downtime"])
        r = await self.client.get("/assistant/scenario/runs", params={"label": "вечер"})
        self.assertTrue(r.json()["runs"][0]["missed"])


class CancelBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Раунд 24: гонка отмены и воркера на границе выполнения — обе очередности по конкретным ID заданий."""

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = tmp.name
        cfg.memory.enabled = False
        self.adapter_calls = []

        async def emby_execute(command, device):
            self.adapter_calls.append(command.action)
            return "ТВ: " + command.action

        self.svc = SimpleNamespace(cfg=cfg, connections={"d": []},
                                   dialog=SimpleNamespace(reset=lambda d: None),
                                   emby=SimpleNamespace(execute=emby_execute),
                                   vacuum=SimpleNamespace(execute=AsyncMock(return_value="Пылесос")),
                                   lotok=SimpleNamespace(clean=AsyncMock(return_value="Лоток")),
                                   music=SimpleNamespace(enabled=False, player_states={}, sessions={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)
        app = FastAPI()
        app.include_router(router(self.a))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://assistant.local")
        self.addAsyncCleanup(self.client.aclose)
        salt = "ab" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("tester", salt + "$" + digest, "admin", "", time.time()))
        self.a.store.db.commit()
        r = await self.client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
        self.assertEqual(r.status_code, 200)

    def delayed(self, due=None, label="вечер", device="d"):
        jid = self.a.store.add_job(device, "action", f"{label}: tv_off",
                                   due if due is not None else time.time() + 600,
                                   payload={"action": "tv_off", "scenario": label, "delayed": True})
        return jid

    async def run_status(self, jid, label="вечер"):
        runs = (await self.client.get("/assistant/scenario/runs", params={"label": label})).json()["runs"]
        return next(x for x in runs if x["id"] == jid)

    async def test_cancel_first_worker_does_not_touch_adapter(self):
        jid = self.delayed(due=time.time() - 1)
        captured = self.a.store.job(jid, "d")  # тик захватил задание до отмены
        r = await self.client.post("/assistant/scenario/cancel", json={"id": jid, "label": "вечер"})
        self.assertEqual(r.status_code, 200)
        await self.a.perform_job(captured, time.time())  # воркер стартует уже после отмены
        self.assertEqual(self.adapter_calls, [], "отменённый шаг не должен вызываться")
        self.assertEqual(self.a.store.job(jid, "d")["status"], "cancelled")
        self.assertEqual((await self.run_status(jid))["status"], "cancelled")

    async def test_worker_first_cancel_conflicts_and_adapter_once(self):
        jid = self.delayed(due=time.time() - 1)
        captured = self.a.store.job(jid, "d")
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_execute(command, device):
            self.adapter_calls.append(command.action)
            started.set()
            await release.wait()
            return "ТВ: off"

        self.svc.emby.execute = slow_execute
        task = asyncio.create_task(self.a.perform_job(captured, time.time()))
        await asyncio.wait_for(started.wait(), 5)
        r = await self.client.post("/assistant/scenario/cancel", json={"id": jid, "label": "вечер"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual((await self.run_status(jid))["status"], "executing",
                         "панель показывает фактический статус, а не успех отмены")
        release.set()
        await asyncio.wait_for(task, 5)
        self.assertEqual(len(self.adapter_calls), 1)
        self.assertEqual(self.a.store.job(jid, "d")["status"], "done")

    async def test_cancel_by_id_leaves_sibling_run_of_same_scenario(self):
        j1 = self.delayed()
        j2 = self.delayed()
        r = await self.client.post("/assistant/scenario/cancel", json={"id": j1, "label": "вечер"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.a.store.job(j2, "d")["status"], "active")
        r = await self.client.post("/assistant/scenario/cancel", json={"id": j1, "label": "вечер"})
        self.assertEqual(r.status_code, 409, "повторная отмена того же ID — конфликт, не успех")
        states = {x["id"]: x["status"] for x in
                  (await self.client.get("/assistant/scenario/runs", params={"label": "вечер"})).json()["runs"]}
        self.assertEqual((states[j1], states[j2]), ("cancelled", "active"))


if __name__ == "__main__":
    unittest.main()