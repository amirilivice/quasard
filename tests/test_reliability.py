"""Надёжность доставки и диагностики: музыка vs объявления, проба модели,
зависшие сигналы, битое расписание, тихая речь после конца фразы."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np

from alice_server.assistant import Assistant
from alice_server.assistant_store import AssistantStore
from alice_server.asr import EndpointDetector
from alice_server.config import AsrCfg, Config


class MusicGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.svc = SimpleNamespace(
            cfg=cfg,
            connections={"s": [SimpleNamespace(_voice={}, _current=None)]},
            dialog=SimpleNamespace(reset=lambda d: None),
            music=SimpleNamespace(player_states={"s": {"PlayerState": "Playing"}}),
        )
        self.a = Assistant(self.svc)
        self.a.dispatch = AsyncMock()
        self.a.last_poll = 10**9  # не запускать опрос устройств в тесте
        self.addAsyncCleanup(self.a.close)

    async def test_reminder_defers_up_to_two_times_then_delivers(self):
        now = 1000.0
        self.a.store.add_job("s", "reminder", "проверить духовку", now - 1)
        await self.a.tick(now)
        self.assertEqual(self.a.dispatch.await_count, 0)
        self.assertFalse(self.a.delivery_inflight)
        row = self.a.store.db.execute("SELECT status, next_try FROM outbox").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertAlmostEqual(row["next_try"], now + 20)
        await self.a.tick(now + 20)
        self.assertEqual(self.a.dispatch.await_count, 0)
        self.assertAlmostEqual(
            self.a.store.db.execute("SELECT next_try FROM outbox").fetchone()["next_try"], now + 40)
        await self.a.tick(now + 40)
        self.assertEqual(len(self.a.delivery_inflight), 1)
        await asyncio.sleep(0.05)
        self.assertEqual(self.a.dispatch.await_count, 1)

    async def test_timer_rings_over_music_without_deferral(self):
        now = 1000.0
        self.a.store.add_job("s", "timer", "яйца", now - 1)
        await self.a.tick(now)
        self.assertEqual(len(self.a.delivery_inflight), 1)
        row = self.a.store.db.execute("SELECT status FROM outbox").fetchone()
        self.assertEqual(row["status"], "sent")

    async def test_music_paused_lets_reminder_through_immediately(self):
        self.svc.music.player_states = {"s": {"PlayerState": "Paused"}}
        now = 1000.0
        self.a.store.add_job("s", "reminder", "проверить духовку", now - 1)
        await self.a.tick(now)
        self.assertEqual(len(self.a.delivery_inflight), 1)


class ProbeModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.llm.model = "qwen4-35b-a3b"
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(_primary_retry_at=0.0))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def _client(self, ids=None, exc=None):
        if exc is not None:
            return SimpleNamespace(get=AsyncMock(side_effect=exc))
        return SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": [{"id": i} for i in ids]})))

    async def test_probe_never_shortens_cooldown_after_generation_error(self):
        retry_at = time.monotonic() + 60
        self.svc.dialog._primary_retry_at = retry_at
        for client in (self._client(ids=["qwen4-35b-a3b"]), self._client(ids=["other"]),
                       self._client(exc=httpx.ConnectError("offline")), self._client(exc=ValueError())):
            self.svc.dialog._client = client
            await self.a.probe_model()
            self.assertEqual(self.svc.dialog._primary_retry_at, retry_at)

    async def test_matching_model_keeps_primary(self):
        self.svc.dialog._client = self._client(ids=["qwen4-35b-a3b"])
        await self.a.probe_model()
        self.assertEqual(self.svc.dialog._primary_retry_at, 0)

    async def test_foreign_model_degrades_primary(self):
        self.svc.dialog._client = self._client(ids=["some-other-model"])
        await self.a.probe_model()
        self.assertGreater(self.svc.dialog._primary_retry_at, time.monotonic() + 29)

    async def test_connection_error_keeps_primary(self):
        # Сеть/таймер пробы — не доказательство недоступности: основная модель остаётся главной,
        # реальный сбой запроса обработает фолбэк в llm.py.
        self.svc.dialog._client = self._client(exc=httpx.ConnectError("нет связи"))
        await self.a.probe_model()
        self.assertEqual(self.svc.dialog._primary_retry_at, 0)

    async def test_garbage_json_degrades_primary(self):
        self.svc.dialog._client = self._client(exc=ValueError("не JSON"))
        await self.a.probe_model()
        self.assertGreater(self.svc.dialog._primary_retry_at, time.monotonic() + 29)

    async def test_models_prefixed_ids_still_match(self):
        # Gemini-совместимый слой отдаёт id вида "models/<имя>" — совпадение должно учитываться.
        self.svc.cfg.llm.model = "gemini-flash-lite-latest"
        self.svc.dialog._client = self._client(ids=["models/gemini-flash-lite-latest"])
        await self.a.probe_model()
        self.assertEqual(self.svc.dialog._primary_retry_at, 0)


class StoreRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AssistantStore(Path(self.tmp.name) / "a.sqlite3")

    def test_retire_stale_ringing_keeps_fresh(self):
        now = time.time()
        old = self.store.add_job("s", "timer", "старый", now - 3600)
        fresh = self.store.add_job("s", "timer", "свежий", now - 5)
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='ringing'")
        token = self.store.enqueue("s", "текст старого", old, now=now - 3600)
        retired = self.store.retire_stale_ringing(now)
        self.assertEqual(retired, 1)
        self.assertEqual(self.store.job(old, "s")["status"], "done")
        self.assertEqual(self.store.job(fresh, "s")["status"], "ringing")
        row = self.store.db.execute("SELECT status FROM outbox WHERE token=?", (token,)).fetchone()
        self.assertEqual(row["status"], "dismissed")

    def test_invalid_recurrence_does_not_break_fire_due(self):
        now = time.time()
        jid = self.store.add_job("s", "reminder", "странный", now - 1, recurrence={"days": []})
        self.store.fire_due(now, "UTC", lambda j, n: "оповещение")
        self.assertEqual(self.store.job(jid, "s")["status"], "done")
        self.assertEqual(len(self.store.pending(now)), 1)


class DetectorTests(unittest.TestCase):
    @patch("alice_server.asr._get_silero", return_value=None)
    def test_has_speech_ignores_audio_before_spotter(self, _mock):
        d = EndpointDetector(AsrCfg())
        d.feed(np.zeros(512 * 30, dtype=np.float32))
        d.mark_spotter_end()
        d._flags = [True] * 40 + [False, False]
        self.assertFalse(d.has_speech())
        d._flags[41] = True
        self.assertTrue(d.has_speech())

    @patch("alice_server.asr._get_silero", return_value=None)
    def test_quiet_speech_detected_by_energy_fallback(self, _mock):
        d = EndpointDetector(AsrCfg())
        loud = (np.random.default_rng(0).random(512 * 8).astype(np.float32) - 0.5) * 0.4
        d.feed(loud)
        self.assertTrue(d.has_speech())
        self.assertTrue(d.speech_started)


class LlmTimeoutTests(unittest.TestCase):
    def test_first_token_timeouts_are_configurable(self):
        cfg = Config()
        self.assertEqual(cfg.llm.first_token_timeout, 8.0)
        self.assertEqual(cfg.llm.fallback_first_token_timeout, 15.0)


if __name__ == "__main__":
    unittest.main()