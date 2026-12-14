import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from alice_server.assistant import Assistant
from alice_server.assistant_plans import create_plan, llm_parse, parse_plan
from alice_server.config import Config

MSK = ZoneInfo("Europe/Moscow")


def tokens_for(payload):
    async def _tokens(messages, fallback=False, max_tokens=None, json_mode=False):
        yield json.dumps(payload, ensure_ascii=False)
    return _tokens


class PlanParsingTests(unittest.TestCase):
    def test_compound_example_from_requirements(self):
        now = datetime(2026, 12, 9, 12, 0, tzinfo=MSK).timestamp()
        parsed = parse_plan("завтра после восьми убери кухню, потом коридор, а когда закончишь — напомни вынести мусор",
                            now=now, tz="Europe/Moscow")
        self.assertIsNotNone(parsed)
        due = datetime.fromtimestamp(parsed["due"], MSK)
        self.assertEqual((due.day, due.hour), (10, 20))
        self.assertEqual([s["kind"] for s in parsed["steps"]], ["vacuum", "vacuum", "remind"])
        self.assertEqual([s["params"]["room"] for s in parsed["steps"][:2]], ["кухня", "коридор"])
        # «когда закончишь» — уборки должны завершиться фактически
        self.assertTrue(parsed["steps"][0]["wait"])
        self.assertTrue(parsed["steps"][1]["wait"])
        self.assertEqual(parsed["steps"][2]["params"]["text"], "вынести мусор")

    def test_single_commands_are_not_plans(self):
        self.assertIsNone(parse_plan("убери кухню"))
        self.assertIsNone(parse_plan("поставь таймер на пять минут"))
        self.assertIsNone(parse_plan("напомни вынести мусор через час"))
        self.assertIsNone(parse_plan("какая погода"))

    def test_and_connector_and_room_continuation(self):
        parsed = parse_plan("убери кухню и лоток")
        self.assertEqual([s["kind"] for s in parsed["steps"]], ["vacuum", "lotok"])
        parsed = parse_plan("убери кухню потом коридор")
        self.assertEqual([s["params"]["room"] for s in parsed["steps"]], ["кухня", "коридор"])
        self.assertFalse(parsed["steps"][0]["wait"])

    def test_mop_mode_continues(self):
        parsed = parse_plan("помой кухню потом коридор")
        self.assertEqual([s["params"]["mode"] for s in parsed["steps"]], ["mop", "mop"])

    def test_parallel_marker(self):
        parsed = parse_plan("одновременно выключи телевизор и поставь музыку на паузу")
        self.assertEqual([s["kind"] for s in parsed["steps"]], ["tv", "music_pause"])
        self.assertTrue(parsed["steps"][0]["parallel"])

    def test_remind_delay_inside_clause(self):
        parsed = parse_plan("убери лоток потом напомни вынести мусор через час")
        self.assertEqual(parsed["steps"][1]["kind"], "remind")
        self.assertEqual(parsed["steps"][1]["params"]["delay"], 3600)
        self.assertEqual(parsed["steps"][1]["params"]["text"], "вынести мусор")

    def test_unknown_clause_fails_parse(self):
        self.assertIsNone(parse_plan("убери кухню потом SomethingUnknown"))


class LlmParseTests(unittest.IsolatedAsyncioTestCase):
    def assistant(self, payload):
        return SimpleNamespace(
            svc=SimpleNamespace(dialog=SimpleNamespace(_tokens=tokens_for(payload), _primary_retry_at=0.0),
                                cfg=SimpleNamespace(llm=SimpleNamespace(fallback_base_url=""))),
            tz="Europe/Moscow")

    async def test_valid_json_becomes_plan(self):
        payload = {"start": None, "steps": [{"kind": "vacuum", "room": "кухня", "mode": "vacuum"},
                                            {"kind": "remind", "text": "вынести мусор"}]}
        parsed = await llm_parse(self.assistant(payload), "сделай уборку и не забудь сказать")
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["via_llm"])
        self.assertEqual([s["kind"] for s in parsed["steps"]], ["vacuum", "remind"])

    async def test_whitelist_rejects_unknown_kind_and_room(self):
        bad = {"steps": [{"kind": "exec_shell", "cmd": "rm -rf /"}]}
        self.assertIsNone(await llm_parse(self.assistant(bad), "что угодно"))
        bad_room = {"steps": [{"kind": "vacuum", "room": "марс"}]}
        self.assertIsNone(await llm_parse(self.assistant(bad_room), "убери на марсе"))
        empty = {"steps": []}
        self.assertIsNone(await llm_parse(self.assistant(empty), "привет"))

    async def test_start_phrase_parsed(self):
        payload = {"start": "завтра в 20:00", "steps": [{"kind": "lotok"}]}
        parsed = await llm_parse(self.assistant(payload), "почисти лоток завтра вечером")
        self.assertIsNotNone(parsed)
        due = datetime.fromtimestamp(parsed["due"], MSK)
        self.assertEqual((due.hour, due.minute), (20, 0))


class PlanEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False  # тесты не ходят в сеть
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086",
                                                           execute=AsyncMock(return_value="Отправляю пылесос.")),
                                   emby=SimpleNamespace(execute=AsyncMock(return_value="Телевизор выключен.")),
                                   lotok=SimpleNamespace(clean=AsyncMock(return_value="Начинаю очистку лотка.")))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)
        self.state = AsyncMock(return_value="idle")
        self.a.plans._vacuum_state = self.state
        self.base = time.time()

    async def settle(self):
        await asyncio.sleep(0.01)
        tasks = list(self.a.background.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_wait_for_real_completion_then_reminder(self):
        parsed = parse_plan("убери кухню а когда закончишь напомни вынести мусор", now=self.base, tz="Europe/Moscow")
        create_plan(self.a, "s", parsed)
        await self.a.tick(self.base)
        await self.settle()
        steps = self.a.store.steps(1)
        self.assertEqual(steps[0]["status"], "waiting")  # dispatched, ждём уборку
        self.assertEqual(len(self.a.store.jobs("s", ("reminder",))), 0)
        self.state.return_value = "cleaning"
        await self.a.tick(self.base + 16)
        await self.settle()
        self.assertEqual(self.a.store.steps(1)[0]["status"], "waiting")
        self.state.return_value = "charging"
        await self.a.tick(self.base + 32)
        await self.settle()
        self.assertEqual(self.a.store.steps(1)[0]["status"], "done")
        await self.a.tick(self.base + 33)
        await self.settle()
        await self.a.tick(self.base + 34)
        await self.settle()
        jobs = self.a.store.jobs("s", ("reminder",))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["label"], "вынести мусор")
        plan = self.a.store.plan(1, "s")
        self.assertEqual(plan["status"], "done")
        texts = [r["text"] for r in self.a.store.db.execute("SELECT text FROM outbox")]
        self.assertTrue(any("Задание выполнено" in t for t in texts))

    async def test_vacuum_error_fails_step_and_plan(self):
        parsed = parse_plan("убери кухню а когда закончишь напомни вынести мусор", now=self.base, tz="Europe/Moscow")
        create_plan(self.a, "s", parsed)
        await self.a.tick(self.base)
        await self.settle()
        self.state.return_value = "error"
        await self.a.tick(self.base + 16)
        await self.settle()
        steps = self.a.store.steps(1)
        self.assertEqual(steps[0]["status"], "failed")
        await self.a.tick(self.base + 17)  # планировщик помечает план провалом на следующем тике
        await self.settle()
        plan = self.a.store.plan(1, "s")
        self.assertEqual(plan["status"], "failed")
        texts = [r["text"] for r in self.a.store.db.execute("SELECT text FROM outbox")]
        self.assertTrue(any("Проблема в задании" in t for t in texts))

    async def test_restart_marks_unknown_and_never_replays(self):
        async def hang(*args, **kwargs):
            await asyncio.sleep(30)
        self.svc.vacuum.execute = AsyncMock(side_effect=hang)
        parsed = parse_plan("убери кухню потом коридор", now=self.base, tz="Europe/Moscow")
        create_plan(self.a, "s", parsed)
        await self.a.tick(self.base)
        await asyncio.sleep(0.01)  # шаг ушёл в execute и висит
        self.assertEqual(self.a.store.steps(1)[0]["status"], "running")
        calls = self.svc.vacuum.execute.await_count
        await self.a.close()
        restarted = Assistant(self.svc)
        self.addAsyncCleanup(restarted.close)
        step = restarted.store.steps(1)[0]
        self.assertEqual(step["status"], "unknown")
        self.assertEqual(restarted.store.plan(1, "s")["status"], "failed")
        texts = [r["text"] for r in restarted.store.db.execute("SELECT text FROM outbox")]
        self.assertTrue(any("результат неизвестен" in t.lower() for t in texts))
        await restarted.tick(time.time() + 1)
        self.assertEqual(self.svc.vacuum.execute.await_count, calls)  # без повтора физической команды

    async def test_voice_management_flow(self):
        reply = await self.a.handle("s", "завтра в восемь убери кухню потом коридор")
        self.assertIn("Записала план", reply.text)
        reply = await self.a.handle("s", "что сейчас выполняется")
        self.assertIn("запланировано", reply.text)
        reply = await self.a.handle("s", "перенеси на послезавтра")
        self.assertIn("Перенесла", reply.text)
        due = self.a.store.plan(1, "s")["due"]
        self.assertEqual(datetime.fromtimestamp(due, MSK).day, datetime.fromtimestamp(time.time(), MSK).day + 2)
        reply = await self.a.handle("s", "убери коридор из задания, вместо него спальню")
        self.assertIn("спальня", reply.text)  # каноническое имя комнаты в ответе
        step = self.a.store.steps(1)[1]
        self.assertEqual(json.loads(step["params"])["room"], "спальня")
        reply = await self.a.handle("s", "отмени второй шаг")
        self.assertIn("Отменила шаг", reply.text)
        self.assertEqual(self.a.store.steps(1)[1]["status"], "cancelled")
        reply = await self.a.handle("s", "отмени план")
        self.assertIn("Отменила задание", reply.text)
        self.assertEqual(self.a.store.plan(1, "s")["status"], "cancelled")

    async def test_status_phrasings(self):
        await self.a.handle("s", "завтра в восемь убери кухню потом коридор")
        for phrase in ("что с моим заданием", "что там с уборкой", "статус задания", "статус плана"):
            reply = await self.a.handle("s", phrase)
            self.assertIn("запланировано", reply.text, phrase)

    async def test_two_plans_ask_which(self):
        await self.a.handle("s", "завтра в восемь убери кухню потом коридор")
        await self.a.handle("s", "завтра в девять убери спальню потом гостиную")
        self.a.store.set_context("s")  # без контекста — уточняем
        reply = await self.a.handle("s", "отмени план")
        self.assertTrue(reply.listen)
        self.assertIn("Какой план", reply.text)
        reply = await self.a.handle("s", "1")
        self.assertIn("Отменила задание", reply.text)
        self.assertEqual(self.a.store.plan(1, "s")["status"], "cancelled")
        self.assertEqual(self.a.store.plan(2, "s")["status"], "planned")

    async def test_device_steps_and_resume(self):
        parsed = {"due": self.base, "label": "лоток", "steps": [
            {"kind": "lotok", "params": {}, "wait": False, "gated": False, "parallel": False}]}
        create_plan(self.a, "s", parsed)
        self.svc.lotok.clean = AsyncMock(return_value="Лотку нужна помощь. Проверь приложение.")
        await self.a.tick(self.base)
        await self.settle()
        self.assertEqual(self.a.store.steps(1)[0]["status"], "failed")
        reply = await self.a.handle("s", "продолжи план")
        self.assertIn("Продолжаю", reply.text)
        self.svc.lotok.clean = AsyncMock(return_value="Начинаю очистку лотка.")
        await self.a.tick(time.time() + 1)
        await self.settle()
        self.assertEqual(self.a.store.steps(1)[0]["status"], "done")
        await self.a.tick(time.time() + 2)
        await self.settle()
        self.assertEqual(self.a.store.plan(1, "s")["status"], "done")


if __name__ == "__main__":
    unittest.main()