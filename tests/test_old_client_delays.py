"""Раунд 29: старый Android 3.18 и задержки сценариев.

Точная форма запроса 3.18 доказана dexdump архивного kolonka-3.18.apk: сериализатор
кладет в сценарий ровно три ключа {label, actions, text} (text — всегда, даже пустой),
тело {custom_scenarios: [весь пересобранный список]}, POST /assistant/settings;
строки "delays" в APK нет вообще (в 3.19 есть delaySec/delays/stepDelayEditors).
Переименование сценария со старого клиента не должно терять задержку и не должно
превращать отложенный шаг в немедленный; неоднозначные совпадения — явный отказ
без записи. Семантика «сохранение не исполняет / ноль до срока / ровно одно на сроке»
доказана раундом 23 (DelayedStepTests); здесь она же проверяется для переименованного
сценария с задержкой.
"""
import asyncio
import hashlib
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


def scenario_318(label, actions, text=""):
    """Точная форма сериализатора 3.18: три ключа, text всегда присутствует."""
    return {"label": label, "actions": actions, "text": text}


class OldClientDelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = tmp.name
        cfg.memory.enabled = False
        self.calls = []

        async def emby_execute(command, device):
            self.calls.append(("emby", command.action))
            return "ТВ: " + command.action

        async def vacuum_execute(command):
            self.calls.append(("vacuum", command.room, command.mode, command.action))
            return "Пылесос: " + command.action

        async def lotok_clean():
            self.calls.append(("lotok", "clean"))
            return "Лоток очищен."

        class FakeSession:
            svc = None

            async def speak_directives(self, directives):
                self.svc.music.player_states.setdefault("d", {})["PlayerState"] = "Paused"

        fake = FakeSession()
        self.svc = SimpleNamespace(
            cfg=cfg, connections={"d": [fake]},
            dialog=SimpleNamespace(reset=lambda d: None),
            emby=SimpleNamespace(execute=emby_execute),
            vacuum=SimpleNamespace(execute=vacuum_execute, base_url="http://127.0.0.1:9"),
            lotok=SimpleNamespace(_request=AsyncMock(return_value={"state": "ready"}), clean=lotok_clean),
            music=SimpleNamespace(player_states={}, enabled=True,
                                  start_wave=AsyncMock(), step=AsyncMock(return_value=object()),
                                  play_directives=AsyncMock(return_value=[{"name": "audio_play"}]),
                                  pause_directives=AsyncMock(return_value=[{"type": "pause"}])),
        )
        fake.svc = self.svc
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

    def saved(self):
        return self.a.store.setting("d", "custom_scenarios", [])

    async def test_318_rename_keeps_delay_and_defers_execution(self):
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off"], "delays": {"tv_off": 1200}}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, [], "создание не исполняет действие")
        # точный запрос 3.18 при смене только названия (editingIndex=0, единственный сценарий)
        r = await self.client.post("/assistant/settings",
                                   json={"custom_scenarios": [scenario_318("вечер2", ["tv_off"])]})
        self.assertEqual(r.status_code, 200)
        scen = self.saved()[0]
        self.assertEqual(scen["label"], "вечер2")
        self.assertEqual(scen["actions"], ["tv_off"])
        self.assertEqual(scen.get("delays"), {"tv_off": 1200}, "переименование не теряет задержку")
        self.assertEqual(self.calls, [], "сохранение не исполняет действия")
        # отложенное исполнение после переименования: до срока ноль, на сроке ровно одно
        r = await self.client.post("/assistant/scenario/run", json={"label": "вечер2"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, [], "запуск до срока не исполняет отложенный шаг")
        jobs = self.a.store.jobs("d", kinds=("action",), statuses=("active",))
        self.assertEqual(len(jobs), 1)
        due = jobs[0]["due"]
        self.assertGreaterEqual(due, time.time() + 1000)
        self.a.last_poll = time.time() + 100
        await self.a.tick(time.time() + 10)
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [], "тик до срока не исполняет")
        await self.a.tick(due + 1)
        await asyncio.sleep(0.1)
        self.assertEqual(self.calls, [("emby", "off")], "на сроке ровно одно обращение")

    async def test_318_unrelated_field_edit_keeps_delay(self):
        await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off"], "delays": {"tv_off": 1200}}]})
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            scenario_318("вечер", ["tv_off"], "новое описание")]})
        self.assertEqual(r.status_code, 200)
        scen = self.saved()[0]
        self.assertEqual(scen.get("delays"), {"tv_off": 1200})
        self.assertEqual(scen["actions"], ["tv_off"])
        self.assertEqual(scen.get("text"), "новое описание")

    async def test_318_delete_of_delayed_scenario_is_allowed(self):
        await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off"], "delays": {"tv_off": 1200}}]})
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": []})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.saved(), [])

    async def test_318_add_path_does_not_touch_existing_delays(self):
        await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off"], "delays": {"tv_off": 1200}}]})
        # путь добавления 3.18: {label, actions} без text + пересборка всего списка
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "вечер", "actions": ["tv_off"]},
            {"label": "ночь", "actions": ["music_off"]}]})
        self.assertEqual(r.status_code, 200)
        saved = {s["label"]: s for s in self.saved()}
        self.assertEqual(saved["вечер"].get("delays"), {"tv_off": 1200})
        self.assertNotIn("delays", saved["ночь"])

    async def test_318_two_renames_pair_by_actions(self):
        self.a.store.set_setting("d", "custom_scenarios", [
            {"label": "а", "actions": ["tv_off"], "delays": {"tv_off": 600}},
            {"label": "б", "actions": ["music_off"], "delays": {"music_off": 900}}])
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            scenario_318("в", ["tv_off"]), scenario_318("г", ["music_off"])]})
        self.assertEqual(r.status_code, 200)
        saved = {s["label"]: s for s in self.saved()}
        self.assertEqual(saved["в"].get("delays"), {"tv_off": 600})
        self.assertEqual(saved["г"].get("delays"), {"music_off": 900})

    async def test_318_rename_ambiguity_is_refused_without_write(self):
        self.a.store.set_setting("d", "custom_scenarios", [
            {"label": "а", "actions": ["tv_off"], "delays": {"tv_off": 600}},
            {"label": "б", "actions": ["tv_off"], "delays": {"tv_off": 900}}])
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            scenario_318("в", ["tv_off"]), scenario_318("г", ["tv_off"])]})
        self.assertEqual(r.status_code, 422)
        saved = self.saved()
        self.assertEqual([s["label"] for s in saved], ["а", "б"], "отказ — без записи")
        self.assertEqual(saved[0]["delays"], {"tv_off": 600})
        self.assertEqual(saved[1]["delays"], {"tv_off": 900})


if __name__ == "__main__":
    unittest.main()