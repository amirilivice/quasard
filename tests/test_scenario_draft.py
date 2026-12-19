"""Раунд 19: голосовой черновик сценария — цель, задержки, уточнение, отмена.

Сквозной кейс идёт через общий пост-ASR вход (_answer) с моками адаптеров;
остальные диалоги — через handle() на синтетической SQLite. Живые устройства,
сеть и личные данные не используются; ноль команд управления при создании,
уточнении и сохранении черновика.
"""
import asyncio
import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server import scenario_parse as sp
from alice_server.assistant import Assistant
from alice_server.config import Config
from alice_server.uniproxy import UniproxySession

TASK_PHRASE = ("собери сценарий вечер: поставь тихую музыку, "
               "а через двадцать минут выключи телевизор. пока не сохраняй и не запускай")


class ScenarioParseDelayTests(unittest.TestCase):
    def test_delay_and_quiet_music(self):
        steps = sp.parse("поставь тихую музыку, а через двадцать минут выключи телевизор")
        self.assertEqual([s["action"] for s in steps], ["music_on", "tv_off"])
        self.assertEqual(steps[0]["delay_s"], 0)
        self.assertEqual(steps[1]["delay_s"], 1200)
        self.assertIn("громкость", steps[0]["note"].lower())

    def test_digits_delay(self):
        steps = sp.parse("через 10 секунд очисти лоток")
        self.assertEqual(steps[0]["delay_s"], 10)
        self.assertEqual(steps[0]["action"], "lotok_clean")

    def test_pause_phrase_unchanged(self):
        steps = sp.parse("поставь музыку на паузу")
        self.assertEqual(steps[0]["action"], "music_off")
        self.assertEqual(steps[0]["delay_s"], 0)


class _DraftHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.svc = SimpleNamespace(
            cfg=cfg, connections={},
            dialog=SimpleNamespace(reset=lambda d: None, stream=None),
            emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."), session=AsyncMock(return_value={}),
                                 tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
            music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                  start_wave=AsyncMock(), step=AsyncMock(),
                                  play_directives=AsyncMock(), pause_directives=AsyncMock()),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086", execute=AsyncMock(return_value="Готово.")),
            lotok=SimpleNamespace(clean=AsyncMock(return_value="Готово.")),
        )
        self.a = Assistant(self.svc)
        self.svc.assistant = self.a
        self.addAsyncCleanup(self.a.close)

    async def say(self, text, device="s", dialog="d1"):
        reply = await self.a.handle(device, text, dialog=dialog)
        return reply.text if reply is not None else None

    def scenarios(self, device="s"):
        return self.a.store.setting(device, "custom_scenarios", []) or []

    def no_device_calls(self):
        self.svc.emby.execute.assert_not_called()
        self.svc.emby.session.assert_not_called()
        self.svc.vacuum.execute.assert_not_called()
        self.svc.music.start_wave.assert_not_called()
        self.svc.lotok.clean.assert_not_called()

    def jobs(self, device="s"):
        return self.a.store.jobs(device, kinds=("action",))


class ScenarioDraftTests(_DraftHarness):
    async def test_task_phrase_draft_shows_order_delay_and_limits(self):
        text = await self.say(TASK_PHRASE)
        for part in ("черновик", "вечер", "включить музыку", "через двадцать минут",
                     "выключить телевизор", "не сохранён"):
            self.assertIn(part, text)
        self.assertIn("Громкость", text)  # ограничение по параметру названо явно
        ctx = self.a.store.context("s")
        self.assertEqual(ctx["pending"], "scenario_draft")
        self.assertEqual(ctx["dialog"], "d1")
        self.assertEqual([st["action"] for st in ctx["steps"]], ["music_on", "tv_off"])
        self.assertEqual(ctx["steps"][1]["delay_s"], 1200)
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_delay_clarification_same_dialog(self):
        await self.say(TASK_PHRASE)
        text = await self.say("нет, через полчаса")
        self.assertIn("через тридцать минут", text)
        self.assertEqual(self.a.store.context("s")["steps"][1]["delay_s"], 1800)
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_delay_clarification_paraphrases(self):
        cases = [("лучше через час", 3600), ("точнее, через сорок минут", 2400),
                 ("наоборот, через 25 минут", 1500), ("через 10 секунд", 10)]
        for phrase, sec in cases:
            with self.subTest(phrase=phrase):
                self.a.store.set_context("s")
                await self.say(TASK_PHRASE)
                await self.say(phrase)
                self.assertEqual(self.a.store.context("s")["steps"][1]["delay_s"], sec)
                self.assertEqual(self.scenarios(), [])

    async def test_creation_paraphrases(self):
        text = await self.say("составь сценарий утро: поставь негромкую музыку и очисти лоток")
        self.assertIn("очистить лоток", text.lower())
        steps = self.a.store.context("s")["steps"]
        self.assertEqual([st["action"] for st in steps], ["music_on", "lotok_clean"])
        self.a.store.set_context("s")
        text = await self.say("подготовь сценарий под названием отдых: включи телевизор")
        self.assertIn("отдых", text)
        self.assertEqual(self.a.store.context("s")["name"], "отдых")

    async def test_unsupported_step_named_not_silent(self):
        text = await self.say("собери сценарий тест: включи телевизор и включи свет в спальне")
        self.assertIn("включить телевизор", text)
        self.assertIn("свет", text)
        self.assertIn("не поддерживается", text)
        steps = self.a.store.context("s")["steps"]
        self.assertEqual([st["status"] for st in steps], ["ok", "unknown"])
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_save_requires_explicit_command_and_never_runs(self):
        await self.say("собери сценарий тест: включи телевизор и очисти лоток")
        self.assertEqual(self.scenarios(), [])
        text = await self.say("сохрани сценарий")
        self.assertIn("сохранён", text)
        self.assertIn("Ничего не запускаю", text)
        saved = self.scenarios()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["label"], "тест")
        self.assertEqual(saved[0]["actions"], ["tv_on", "lotok_clean"])
        self.assertEqual(self.a.store.context("s"), {})
        self.no_device_calls()

    async def test_save_lists_skipped_steps(self):
        await self.say("собери сценарий тест: включи телевизор и включи свет")
        text = await self.say("сохрани сценарий")
        self.assertIn("сохранён", text)
        self.assertIn("Не сохранено", text)
        self.assertEqual(self.scenarios()[0]["actions"], ["tv_on"])
        self.no_device_calls()

    async def test_save_keeps_delay_and_creates_no_timer(self):
        await self.say(TASK_PHRASE)
        text = await self.say("сохрани сценарий")
        self.assertIn("сохранён", text)
        saved = self.scenarios()
        self.assertEqual(saved[0]["actions"], ["music_on", "tv_off"])
        self.assertEqual(saved[0]["delays"], {"tv_off": 1200})
        self.assertEqual(self.jobs(), [])
        self.no_device_calls()

    async def test_save_without_delay_drops_it_explicitly(self):
        await self.say(TASK_PHRASE)
        text = await self.say("сохрани без задержки сценарий")
        self.assertIn("Задержки сброшены", text)
        self.assertNotIn("delays", self.scenarios()[0])
        self.assertEqual(self.jobs(), [])
        self.no_device_calls()

    async def test_duplicate_name_refused(self):
        self.a.store.set_setting("s", "custom_scenarios", [{"label": "вечер", "actions": ["tv_on"]}])
        await self.say("собери сценарий вечер: включи телевизор")
        text = await self.say("сохрани сценарий")
        self.assertIn("уже есть", text)
        self.assertEqual(len(self.scenarios()), 1)
        self.no_device_calls()

    async def test_cancel_draft_keeps_saved_scenarios(self):
        self.a.store.set_setting("s", "custom_scenarios", [{"label": "кино", "actions": ["tv_on"]}])
        await self.say(TASK_PHRASE)
        text = await self.say("отмени черновик")
        self.assertIn("не тронуты", text)
        self.assertEqual(self.a.store.context("s"), {})
        self.assertEqual(self.scenarios(), [{"label": "кино", "actions": ["tv_on"]}])
        self.no_device_calls()

    async def test_foreign_dialog_changes_nothing(self):
        await self.say(TASK_PHRASE, dialog="d1")
        text = await self.say("нет, через полчаса", dialog="d2")
        self.assertIn("другого разговора", text)
        self.assertEqual(self.scenarios(), [])
        self.assertEqual(self.a.store.context("s"), {})
        self.no_device_calls()

    async def test_expired_context_changes_nothing(self):
        await self.say(TASK_PHRASE)
        with self.a.store.db:
            self.a.store.db.execute("UPDATE context SET updated=?", (time.time() - 700,))
        self.assertIsNone(await self.say("нет, через полчаса"))
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_ambiguous_two_delays_change_nothing(self):
        await self.say("собери сценарий вечер: через десять минут выключи телевизор "
                       "и через двадцать минут очисти лоток")
        ctx = self.a.store.context("s")
        self.assertEqual([st["delay_s"] for st in ctx["steps"]], [600, 1200])
        text = await self.say("нет, через полчаса")
        self.assertIn("несколько шагов", text)
        self.assertEqual(self.a.store.context("s")["steps"][0]["delay_s"], 600)
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_meaningful_phrase_with_cherez_does_not_touch_draft(self):
        await self.say(TASK_PHRASE)
        await self.say("через час включи музыку")
        ctx = self.a.store.context("s")
        self.assertEqual(ctx["pending"], "scenario_draft")
        self.assertEqual(ctx["steps"][1]["delay_s"], 1200)
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_no_colon_asks_one_short_question(self):
        text = await self.say("собери сценарий вечер поставь музыку")
        self.assertIn("двоеточие", text)
        self.assertEqual(self.a.store.context("s"), {})
        self.no_device_calls()

    async def test_save_without_draft_changes_nothing(self):
        self.assertIsNone(await self.say("сохрани сценарий"))
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_named_scenario_run_still_works(self):
        self.a.store.set_setting("s", "custom_scenarios", [{"label": "вечер", "actions": ["tv_on"]}])
        self.svc.emby.execute.return_value = "Включаю телевизор."
        text = await self.say("включи сценарий вечер")
        self.assertIn("Включаю телевизор", text)
        self.svc.emby.execute.assert_awaited_once()


class TaskSequenceE2ETests(unittest.IsolatedAsyncioTestCase):
    """Сквозной кейс задания через общий пост-ASR вход (_answer)."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.svc = SimpleNamespace(
            cfg=cfg, connections={},
            dialog=SimpleNamespace(reset=lambda d: None, stream=None),
            emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."), session=AsyncMock(return_value={}),
                                 tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
            music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                  start_wave=AsyncMock(), step=AsyncMock(),
                                  play_directives=AsyncMock(), pause_directives=AsyncMock()),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086", execute=AsyncMock(return_value="Готово.")),
            lotok=SimpleNamespace(clean=AsyncMock(return_value="Готово.")),
        )
        self.a = Assistant(self.svc)
        self.svc.assistant = self.a
        self.addAsyncCleanup(self.a.close)
        s = UniproxySession.__new__(UniproxySession)
        s.device_id = "speaker"
        s.session_id = "sess"
        s.svc = self.svc
        s.cfg = SimpleNamespace(device=SimpleNamespace(timezone="Europe/Moscow"))
        s.spoken = []

        async def speak(ref, request_id, seq, it, directives, listen_on_question=False, **kw):
            s.spoken.extend([x async for x in it])
            s.spoken.append({"listen": kw.get("force_listen", listen_on_question)})

        s._speak_sentences = speak
        self.s = s

    def said(self):
        return " ".join(x for x in self.s.spoken if isinstance(x, str))

    async def answer(self, text):
        await self.s._answer("ref", "req", 1, text)

    async def test_full_task_sequence(self):
        await self.answer('Собери сценарий "Вечер": поставь тихую музыку, '
                          'а через двадцать минут выключи телевизор. Пока не сохраняй и не запускай')
        text = self.said()
        for part in ("черновик", "вечер", "включить музыку", "через двадцать минут",
                     "выключить телевизор", "не сохранён"):
            self.assertIn(part, text)
        await self.answer("Нет, через полчаса")
        self.assertIn("через тридцать минут", self.said())
        ctx = self.a.store.context("speaker")
        self.assertEqual(ctx["steps"][1]["delay_s"], 1800)
        self.assertEqual(self.a.store.setting("speaker", "custom_scenarios", []) or [], [])
        self.svc.emby.execute.assert_not_called()
        self.svc.emby.session.assert_not_called()
        self.svc.vacuum.execute.assert_not_called()
        self.svc.music.start_wave.assert_not_called()


class DelayedStepTests(_DraftHarness):
    async def _saved_evening(self):
        await self.say("собери сценарий вечер: через двадцать минут выключи телевизор")
        await self.say("сохрани сценарий")

    async def test_clarification_creates_no_timer(self):
        await self.say("собери сценарий вечер: через двадцать минут выключи телевизор")
        await self.say("нет, через десять минут")
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.a.store.context("s")["steps"][0]["delay_s"], 600)
        self.assertEqual(self.scenarios(), [])
        self.no_device_calls()

    async def test_save_schedules_nothing(self):
        await self._saved_evening()
        saved = self.scenarios()
        self.assertEqual(saved[0]["actions"], ["tv_off"])
        self.assertEqual(saved[0]["delays"], {"tv_off": 1200})
        self.assertEqual(self.jobs(), [])
        self.no_device_calls()

    async def test_run_schedules_exactly_one_step_and_no_early_calls(self):
        await self._saved_evening()
        text = await self.say("включи сценарий вечер")
        self.assertIn("через двадцать минут", text)
        jobs = self.jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(json.loads(jobs[0]["payload"])["action"], "tv_off")
        self.a.last_poll = time.time() + 100  # не уходить в опрос устройств
        await self.a.tick(time.time() + 10)
        await asyncio.sleep(0.05)
        self.svc.emby.execute.assert_not_called()

    async def test_duplicate_run_keeps_single_schedule(self):
        await self._saved_evening()
        await self.say("включи сценарий вечер")
        text = await self.say("включи сценарий вечер")
        self.assertIn("уже запланировано", text)
        self.assertEqual(len(self.jobs()), 1)
        self.no_device_calls()

    async def test_job_fires_once_at_due(self):
        await self._saved_evening()
        await self.say("включи сценарий вечер")
        job = self.jobs()[0]
        self.a.last_poll = job["due"] + 100
        await self.a.tick(job["due"] + 1)
        await asyncio.sleep(0.1)
        self.svc.emby.execute.assert_awaited_once()
        self.assertEqual(self.a.store.job(job["id"], "s")["status"], "done")
        await self.a.tick(job["due"] + 2)
        await asyncio.sleep(0.1)
        self.svc.emby.execute.assert_awaited_once()

    async def test_cancel_pending_step_prevents_firing(self):
        await self._saved_evening()
        await self.say("включи сценарий вечер")
        jid = self.jobs()[0]["id"]
        text = await self.say("отмени сценарий вечер")
        self.assertIn("отменены", text)
        row = self.a.store.db.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
        self.assertEqual(row["status"], "cancelled")
        job = self.a.store.job(jid, "s")
        self.a.last_poll = job["due"] + 100
        await self.a.tick(job["due"] + 1)
        await asyncio.sleep(0.05)
        self.svc.emby.execute.assert_not_called()

    async def test_interrupted_job_visible_in_status(self):
        await self._saved_evening()
        await self.say("включи сценарий вечер")
        jid = self.jobs()[0]["id"]
        with self.a.store.db:
            self.a.store.db.execute("UPDATE jobs SET status='executing' WHERE id=?", (jid,))
        self.a.store.recover_inflight()
        self.assertEqual(self.a.store.job(jid, "s")["status"], "failed")
        # recover_inflight не связывает сообщение с job_id — ищем по тексту и метке задания.
        rows = self.a.store.db.execute("SELECT text FROM outbox WHERE device='s'").fetchall()
        self.assertTrue(any("Результат неизвестен" in r["text"] and "вечер" in r["text"] for r in rows))
        self.svc.emby.execute.assert_not_called()

    async def test_restart_fires_pending_step_once(self):
        await self._saved_evening()
        await self.say("включи сценарий вечер")
        jid = self.jobs()[0]["id"]
        svc2 = SimpleNamespace(cfg=self.svc.cfg, connections={},
                               dialog=SimpleNamespace(reset=lambda d: None, stream=None),
                               emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."), session=AsyncMock(return_value={}),
                                                   tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
                               music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                                     start_wave=AsyncMock(), step=AsyncMock(),
                                                     play_directives=AsyncMock(), pause_directives=AsyncMock()),
                               vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086", execute=AsyncMock()),
                               lotok=SimpleNamespace(clean=AsyncMock()))
        a2 = Assistant(svc2)
        svc2.assistant = a2
        self.addAsyncCleanup(a2.close)
        a2.last_poll = self.a.store.job(jid, "s")["due"] + 100
        await a2.tick(self.a.store.job(jid, "s")["due"] + 1)
        await asyncio.sleep(0.1)
        svc2.emby.execute.assert_awaited_once()
        self.assertEqual(a2.store.job(jid, "s")["status"], "done")

    async def test_failed_step_blocks_dependent(self):
        self.a.store.set_setting("s", "custom_scenarios",
                                 [{"label": "вечер", "actions": ["tv_on", "tv_off"], "delays": {"tv_off": 600}}])
        self.svc.emby.execute.side_effect = RuntimeError("ТВ недоступен")
        text = await self.say("включи сценарий вечер")
        self.assertIn("не выполнен", text)
        self.assertIn("зависимые", text)
        self.assertEqual(self.jobs(), [])

    async def test_legacy_scenario_runs_immediately(self):
        self.a.store.set_setting("s", "custom_scenarios", [{"label": "старый", "actions": ["tv_on"]}])
        self.svc.emby.execute.return_value = "Включаю телевизор."
        text = await self.say("включи сценарий старый")
        self.assertIn("Включаю телевизор", text)
        self.svc.emby.execute.assert_awaited_once()
        self.assertEqual(self.jobs(), [])


class MissedStepTests(_DraftHarness):
    """Раунд 21: срок наступил во время простоя — команда задним числом не отправляется."""

    def _second_assistant(self):
        svc2 = SimpleNamespace(cfg=self.svc.cfg, connections={},
                               dialog=SimpleNamespace(reset=lambda d: None, stream=None),
                               emby=SimpleNamespace(execute=AsyncMock(return_value="Готово."), session=AsyncMock(return_value={}),
                                                   tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
                               music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                                     start_wave=AsyncMock(), step=AsyncMock(),
                                                     play_directives=AsyncMock(), pause_directives=AsyncMock()),
                               vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086", execute=AsyncMock(return_value="Готово.")),
                               lotok=SimpleNamespace(clean=AsyncMock(return_value="Готово.")))
        a2 = Assistant(svc2)
        svc2.assistant = a2
        self.addAsyncCleanup(a2.close)
        return a2, svc2

    async def _expired_evening_job(self):
        await self.say("собери сценарий вечер: через двадцать минут выключи телевизор")
        await self.say("сохрани сценарий")
        await self.say("включи сценарий вечер")
        job = self.jobs()[0]
        with self.a.store.db:
            self.a.store.db.execute("UPDATE jobs SET due=? WHERE id=?", (time.time() - 30, job["id"]))
        return job

    async def test_missed_step_not_sent_after_downtime(self):
        job = await self._expired_evening_job()
        a2, svc2 = self._second_assistant()
        a2.last_poll = time.time() + 100
        await a2.tick(time.time() + 1)
        await asyncio.sleep(0.1)
        svc2.emby.execute.assert_not_called()
        row = a2.store.db.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["status"], "failed")
        texts = [r["text"] for r in a2.store.db.execute("SELECT text FROM outbox WHERE device='s'").fetchall()]
        self.assertEqual(sum("пропущено во время простоя" in t for t in texts), 1)

    async def test_missed_marked_once_not_repeated(self):
        job = await self._expired_evening_job()
        a2, svc2 = self._second_assistant()
        a2.last_poll = time.time() + 100
        await a2.tick(time.time() + 1)
        await a2.tick(time.time() + 2)
        await asyncio.sleep(0.1)
        svc2.emby.execute.assert_not_called()
        row = a2.store.db.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["status"], "failed")
        texts = [r["text"] for r in a2.store.db.execute("SELECT text FROM outbox WHERE device='s'").fetchall()]
        self.assertEqual(sum("пропущено во время простоя" in t for t in texts), 1)

    async def test_due_after_start_fires_not_missed(self):
        jid = self.a.store.add_job("s", "action", "вечер: выключить телевизор", time.time() + 5,
                                   payload={"action": "tv_off", "scenario": "вечер", "delayed": True})
        a2, svc2 = self._second_assistant()
        a2.last_poll = time.time() + 100
        await a2.tick(time.time() + 6)
        await asyncio.sleep(0.1)
        svc2.emby.execute.assert_awaited_once()
        self.assertEqual(a2.store.job(jid, "s")["status"], "done")

    async def test_rerun_after_missed_schedules_fresh(self):
        await self._expired_evening_job()
        a2, svc2 = self._second_assistant()
        reply = await a2.handle("s", "включи сценарий вечер", dialog="d9")
        self.assertIn("через", reply.text)
        self.assertNotIn("уже запланировано", reply.text)
        active = a2.store.jobs("s", kinds=("action",), statuses=("active",))
        self.assertEqual(len(active), 1)
        self.assertGreater(active[0]["due"], time.time())

    async def test_cancelled_and_plain_jobs_untouched(self):
        jid = self.a.store.add_job("s", "action", "вечер: выключить телевизор", time.time() - 30,
                                   payload={"action": "tv_off", "scenario": "вечер", "delayed": True})
        with self.a.store.db:
            self.a.store.db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (jid,))
        tid = self.a.store.add_job("s", "timer", "обычный таймер", time.time() - 30)
        a2, _ = self._second_assistant()
        self.assertEqual(a2.store.job(jid, "s")["status"], "cancelled")
        self.assertEqual(a2.store.job(tid, "s")["status"], "active")
        texts = [r["text"] for r in a2.store.db.execute("SELECT text FROM outbox WHERE device='s'").fetchall()]
        self.assertFalse(any("пропущено во время простоя" in t for t in texts))

    async def test_executing_job_reported_once_as_unknown(self):
        jid = self.a.store.add_job("s", "action", "вечер: выключить телевизор", time.time() - 30,
                                   payload={"action": "tv_off", "scenario": "вечер", "delayed": True})
        with self.a.store.db:
            self.a.store.db.execute("UPDATE jobs SET status='executing' WHERE id=?", (jid,))
        a2, svc2 = self._second_assistant()
        svc2.emby.execute.assert_not_called()
        self.assertEqual(a2.store.job(jid, "s")["status"], "failed")
        texts = [r["text"] for r in a2.store.db.execute("SELECT text FROM outbox WHERE device='s'").fetchall()]
        self.assertEqual(sum("Результат неизвестен" in t for t in texts), 1)
        self.assertFalse(any("пропущено во время простоя" in t for t in texts))


class ScenarioDelaysRoundTripTests(unittest.TestCase):
    def test_panel_rebuild_preserves_delays(self):
        from alice_server.assistant_panel import preserve_scenario_delays
        old = [{"label": "вечер", "actions": ["music_on", "tv_off"], "delays": {"tv_off": 1200}}]
        rebuilt = [{"label": "вечер", "actions": ["music_on", "tv_off"]}]
        preserve_scenario_delays(old, rebuilt)
        self.assertEqual(rebuilt[0]["delays"], {"tv_off": 1200})

    def test_removed_action_drops_its_delay(self):
        from alice_server.assistant_panel import preserve_scenario_delays
        old = [{"label": "вечер", "actions": ["music_on", "tv_off"], "delays": {"tv_off": 1200}}]
        rebuilt = [{"label": "вечер", "actions": ["music_on"]}]
        preserve_scenario_delays(old, rebuilt)
        self.assertNotIn("delays", rebuilt[0])

    def test_old_scenarios_unaffected(self):
        from alice_server.assistant_panel import preserve_scenario_delays
        old = [{"label": "старый", "actions": ["tv_on"]}]
        clean = [{"label": "старый", "actions": ["tv_on"]}]
        preserve_scenario_delays(old, clean)
        self.assertEqual(clean, [{"label": "старый", "actions": ["tv_on"]}])


if __name__ == "__main__":
    unittest.main()