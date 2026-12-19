"""Local fallback warmup, turn isolation and speech timing without contacting a model."""
import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from alice_server.config import LlmCfg
from alice_server.llm import Dialog, SentenceSplitter


class EngineIdentityTests(unittest.TestCase):
    def test_detect_engine_restarts_in_both_service_locations(self):
        from alice_server.llm import _qwen_pids

        with patch("pathlib.Path.read_text", side_effect=["20 10", FileNotFoundError(), "30", OSError(), OSError()]) as read:
            self.assertEqual(_qwen_pids(), ("10", "20"))
            self.assertEqual(_qwen_pids(), ("30",))
            self.assertEqual(_qwen_pids(), ())
            self.assertEqual(read.call_count, 5)


class LocalFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = LlmCfg(fallback_base_url="http://127.0.0.1:19137/v1", fallback_model="test",
                          preload_fallback=True, semantic_commands=True, plan_model="test",
                          plan_base_url="http://127.0.0.1:19137/v1", system_prompt_file="missing-test-file.txt")
        self.dialog = d = Dialog(self.cfg)
        self.addAsyncCleanup(d._client.aclose)
        d._internet_context = AsyncMock(return_value="")
        self.requests = []

        async def fake(messages, fallback=False, max_tokens=None, json_mode=False):
            self.requests.append((messages, fallback, max_tokens, json_mode))
            yield '{"action":"none","arg":""}' if json_mode else "Готово."

        d._tokens = fake
        pids = patch("alice_server.llm._qwen_pids", return_value=("1", "2"))
        self.pids = pids.start()
        self.addCleanup(pids.stop)

    async def test_warm_both_formats_once_and_refresh_after_restart(self):
        d = self.dialog
        d.assistant = Mock()
        d._history["test"] = [{"role": "user", "content": "Личная запись"}]
        await d.warm_local()
        await d.warm_local()
        self.assertEqual([(b, n, j) for _, b, n, j in self.requests], [(True, 1, False), (True, 24, True)])
        self.assertEqual(d.assistant.mock_calls, [])
        self.assertNotIn("Личная запись", repr(self.requests))
        self.assertEqual(d._primary_retry_at, 0)
        self.assertEqual(d.local_stats(), {"warmed": True, "warming": False, "last_phrase_ms": None})
        self.pids.return_value = ("2", "3")
        self.assertFalse(d.local_stats()["warmed"])
        await d.warm_local()
        self.assertEqual(len(self.requests), 4)

    async def test_no_remote_warmup_and_no_other_planner(self):
        for url in ("https://example.com/v1", "http://127.0.0.1@example.com", "http://localhost.example/v1"):
            self.cfg.fallback_base_url = url
            await self.dialog.warm_local()
            self.assertIsNone(self.dialog.local_stats())
        self.cfg.fallback_base_url = "http://127.0.0.1:19138/v1"
        self.cfg.preload_fallback = False
        await self.dialog.warm_local()
        self.assertEqual(self.requests, [])
        self.cfg.preload_fallback = True
        await self.dialog.warm_local()
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(self.requests[0][-1])

    async def test_local_warmup_never_sends_cloud_credentials(self):
        async def respond(request):
            self.assertEqual(request.headers["Authorization"], "Bearer none")
            self.assertEqual(request.url.host, "127.0.0.1")
            data = json.loads(request.content)
            self.assertFalse(data["think"])
            is_json = "response_format" in data
            self.assertEqual(data["max_tokens"], 24 if is_json else 1)
            content = '{"action":"none","arg":""}' if is_json else "1"
            payload = json.dumps({"choices": [{"delta": {"content": content}}]})
            return httpx.Response(200, text=f"data: {payload}\n\ndata: [DONE]\n")

        d = self.dialog
        del d._tokens
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            with patch.dict("os.environ", {"GROQ_API_KEY": "cloud-only"}), patch.object(d, "_client", http):
                await d.warm_local()
        self.assertTrue(d.local_stats()["warmed"])

    async def test_warmup_failure_does_not_change_routing_or_loop(self):
        d = self.dialog
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = []

        async def bad(*args, **kwargs):
            calls.append(1)
            started.set()
            await finish.wait()
            raise TimeoutError
            yield ""

        d._tokens = bad
        pending = asyncio.create_task(d.warm_local())
        await asyncio.wait_for(started.wait(), 1)
        self.assertTrue(d.local_stats()["warming"])
        await d.warm_local()
        finish.set()
        await pending
        await d.warm_local()
        self.assertEqual(calls, [1])
        self.assertFalse(d.local_stats()["warmed"])
        self.assertEqual(d._primary_retry_at, 0)

    async def test_real_request_uses_warmed_prefix_and_fresh_per_user_data(self):
        d = self.dialog
        await d.warm_local()
        prefix = self.requests[0][0][0]
        d.assistant = SimpleNamespace(
            store=SimpleNamespace(context=lambda _: {}, setting=lambda *_: False, history=lambda _, **kwargs: []),
            relevant_memories=AsyncMock(return_value="Данные разговора"),
            llm_metadata=lambda key: {"факты": [key]})
        d._primary_retry_at = time.monotonic() + 100
        for key in ("first-account", "second-account"):
            self.assertEqual([s async for s in d.stream(key, "Вопрос", "f")], ["Готово."])
            messages = self.requests[-1][0]
            self.assertEqual(messages[0], prefix)
            text = messages[-1]["content"]
            self.assertIn("Вопрос", text)
            self.assertIn("женский", text)
            self.assertIn("Данные разговора", text)
            self.assertIn(key, text)
            self.assertIn("дата и время", text)
        self.assertNotIn("first-account", text)
        self.assertNotIn("Данные разговора", repr(d._history))
        self.assertIsInstance(d.local_stats()["last_phrase_ms"], int)
        self.assertNotIn("Вопрос", repr(d.local_stats()))

    async def test_primary_unchanged_when_reserve_enabled(self):
        d = self.dialog
        self.assertEqual([s async for s in d.stream("test", "Привет")], ["Готово."])
        msgs, reserve, _, _ = self.requests[-1]
        self.assertFalse(reserve)
        self.assertIn("Текущие дата и время", msgs[0]["content"])
        self.assertEqual(msgs[-1]["content"], "Привет")
        self.assertIsNone(d.local_stats()["last_phrase_ms"])

    def test_first_clause_and_numbers(self):
        split = SentenceSplitter(first_min=5, quick_start=True)
        self.assertEqual(split.feed("На кухне было ровно 25."), [])
        self.assertEqual(split.feed("5 градуса, а в комнате стало холоднее"), ["На кухне было ровно 25.5 градуса,"])
        self.assertEqual(split.flush(), ["а в комнате стало холоднее"])
        split = SentenceSplitter(first_min=5, quick_start=True)
        self.assertEqual(split.feed("Пять."), ["Пять."])
        self.assertEqual(split.feed("Дальше будет длинное объяснение, а пока послушай пример"), [])

    async def test_race_selects_whole_phrase_and_closes_slow_primary(self):
        d = self.dialog
        self.cfg.local_race_ms = 1
        closed = asyncio.Event()
        calls = []

        async def tokens(messages, fallback=False):
            calls.append(fallback)
            if fallback:
                yield "Рим."
                yield "Столица Италии."
                return
            try:
                yield "<think>Приватное рассуждение.</think>Незаконченный текст"
                await asyncio.Event().wait()
            finally:
                closed.set()

        d._tokens = tokens
        reply = d.stream("test", "Столица Италии?")
        self.assertEqual(await asyncio.wait_for(anext(reply), 1), "Рим.")
        self.assertTrue(closed.is_set())
        self.assertEqual([s async for s in reply], ["Столица Италии."])
        self.assertEqual(calls, [False, True])
        self.assertEqual(d._history["test"][-1]["content"], "Рим. Столица Италии.")
        self.assertEqual(d._primary_retry_at, 0)
        self.assertIsNotNone(d.local_stats()["last_phrase_ms"])

    async def test_race_primary_wins_and_local_is_cancelled(self):
        d = self.dialog
        self.cfg.local_race_ms = 1
        started = asyncio.Event()
        closed = asyncio.Event()

        async def tokens(messages, fallback=False):
            if fallback:
                try:
                    started.set()
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            else:
                await started.wait()
                yield "Да."
                yield "Всё правильно."

        d._tokens = tokens
        reply = d.stream("test", "Вопрос")
        self.assertEqual(await asyncio.wait_for(anext(reply), 1), "Да.")
        self.assertTrue(closed.is_set())
        self.assertEqual([s async for s in reply], ["Всё правильно."])
        self.assertIsNone(d.local_stats()["last_phrase_ms"])

    async def test_race_does_not_restart_failed_reserve_or_hide_healthy_answer(self):
        self.cfg.local_race_ms = 1
        for fail_primary in (False, True):
            calls = []
            local_failed = asyncio.Event()

            async def tokens(messages, fallback=False):
                calls.append(fallback)
                if fallback:
                    local_failed.set()
                    raise ConnectionError
                await local_failed.wait()
                if fail_primary:
                    raise TimeoutError
                yield "Основной ответ."

            self.dialog._tokens = tokens
            reply = self.dialog.stream("test", "Вопрос")
            if fail_primary:
                # При одновременном завершении доступны обе причины отказа.
                with self.assertRaises((TimeoutError, ConnectionError)):
                    await asyncio.wait_for(anext(reply), 1)
            else:
                self.assertEqual(await asyncio.wait_for(anext(reply), 1), "Основной ответ.")
                await reply.aclose()
            self.assertEqual(calls, [False, True])

    async def test_cancellation_closes_both_streams_without_history(self):
        d = self.dialog
        self.cfg.local_race_ms = 1
        started = asyncio.Event()
        closed = []

        async def tokens(messages, fallback=False):
            try:
                if fallback:
                    started.set()
                await asyncio.Event().wait()
                yield "Поздно."
            finally:
                closed.append(fallback)

        d._tokens = tokens
        task = asyncio.create_task(anext(d.stream("test", "Вопрос")))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertCountEqual(closed, [False, True])
        self.assertFalse(d._history["test"])
        self.assertEqual(d._primary_retry_at, 0)

    async def test_fast_primary_remote_reserve_and_cooldown_do_not_launch_a_race(self):
        d = self.dialog
        self.cfg.local_race_ms = 100
        self.assertEqual([s async for s in d.stream("a", "Вопрос")], ["Готово."])
        self.assertEqual([r[1] for r in self.requests], [False])
        d._primary_retry_at = time.monotonic() + 60
        self.assertEqual([s async for s in d.stream("b", "Секрет")], ["Готово."])
        self.assertEqual([r[1] for r in self.requests], [False, True])
        self.assertNotIn("Секрет", repr(self.requests[0]))
        self.assertNotIn("Секрет", repr(self.requests[-1][0][0]))
        d._primary_retry_at = 0
        self.cfg.local_race_ms = 1
        self.cfg.fallback_base_url = "https://example.com/v1"
        calls = []

        async def slow(messages, fallback=False):
            calls.append(fallback)
            await asyncio.sleep(.02)
            yield "Основной ответ."

        d._tokens = slow
        self.assertEqual([s async for s in d.stream("c", "Вопрос")], ["Основной ответ."])
        self.assertEqual(calls, [False])

    async def test_midnight_refreshes_local_date_but_not_every_minute(self):
        from datetime import datetime
        with patch("alice_server.llm.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 31, 23, 58)
            await self.dialog.warm_local()
            clock.now.return_value = datetime(2026, 12, 31, 23, 59)
            await self.dialog.warm_local()
            self.assertEqual(len(self.requests), 2)
            before = self.dialog._messages("s", "Вопрос", cached=True)
            self.assertIn("31.12.2026", before[0]["content"])
            self.assertIn("23:59", before[-1]["content"])
            clock.now.return_value = datetime(2027, 1, 1, 0, 0)
            self.assertFalse(self.dialog.local_stats()["warmed"])
            await self.dialog.warm_local()
            after = self.dialog._messages("s", "Вопрос", cached=True)
            self.assertEqual(len(self.requests), 4)
            self.assertIn("01.01.2027", after[0]["content"])
            self.assertIn("00:00", after[-1]["content"])


class WarmVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_warm_voice_is_local_idle_silent_and_does_not_use_online_fallback(self):
        import tempfile
        from pathlib import Path

        from alice_server.config import TtsCfg
        from alice_server.tts import Synthesizer

        with tempfile.TemporaryDirectory() as tmp:
            cfg = TtsCfg(engine="openai", fallback_engine="gemini")
            voice = Synthesizer(cfg, Path(tmp))
            voice._client = Mock(post=AsyncMock(side_effect=ConnectionError))
            voice._gemini = AsyncMock()
            await voice.warm_local()
            cfg.preload_local = True
            for url in ("http://127.0.0.1@example.com", "https://example.com", "http://localhost:8778"):
                cfg.base_url = url
                await voice.warm_local()
            voice._client.post.assert_not_awaited()
            cfg.base_url = "http://127.0.0.1:8778/v1"
            await voice.warm_local()
            await voice.warm_local()
            voice._client.post.assert_awaited_once()
            self.assertEqual(voice._client.post.await_args.kwargs["json"]["input"], "Да.")
            voice._gemini.assert_not_awaited()
            self.assertFalse(list(voice.cache_dir.iterdir()))
