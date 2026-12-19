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
            store=SimpleNamespace(context=lambda _: {}, setting=lambda *_: False, history=lambda _: []),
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
