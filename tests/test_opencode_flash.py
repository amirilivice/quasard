"""DeepSeek Go streaming, routing and account isolation without live credentials."""
import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from alice_server.config import LlmCfg
from alice_server.llm import DEEPSEEK_FLASH, OPENCODE_BASE, Dialog


def sse(model, text):
    events = [{"model": model, "choices": [{"delta": delta}]} for delta in (
        {"role": "assistant", "reasoning_content": "Не озвучивать."}, {"content": text}, {})]
    data = "".join(f"data: {json.dumps(item)}\n\n" for item in events)
    return httpx.Response(200, text=data + "data: [DONE]\n\n")


class FlashTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.cfg = LlmCfg(base_url=OPENCODE_BASE + "/", api_key="only-primary", model=DEEPSEEK_FLASH,
                          fallback_base_url="http://127.0.0.1:19137/v1", fallback_model="qwen4-kolonka",
                          system_prompt_file="/does-not-exist", fallback_api_key="only-local",
                          preload_fallback=True)
        self.dialog = Dialog(self.cfg)
        self.dialog._internet_context = AsyncMock(return_value="")
        await self.dialog._client.aclose()
        self.dialog._client = httpx.AsyncClient(transport=httpx.MockTransport(self.route))
        self.primary = lambda request: sse(DEEPSEEK_FLASH, "Столица Италии — Рим.")

    async def asyncTearDown(self):
        await self.dialog._client.aclose()

    def route(self, request):
        self.requests.append(request)
        if request.url.host == "127.0.0.1":
            return sse("qwen4-kolonka", "Ответ резерва.")
        return self.primary(request)

    async def answer(self, user="example-user"):
        return " ".join([p async for p in self.dialog.stream(user, "Назови столицу Италии")])

    async def test_stream_and_private_sessions(self):
        for user in ("alice-device", "alice-device", "bob-panel"):
            self.assertEqual(await self.answer(user), "Столица Италии — Рим.")
        sessions = []
        for req in self.requests:
            self.assertEqual(str(req.url), OPENCODE_BASE + "/chat/completions")
            self.assertEqual(req.headers["Authorization"], "Bearer only-primary")
            session = req.headers["x-opencode-session"]
            self.assertRegex(session, "^ses_[0-9a-f]{32}$")
            sessions.append(session)
            data = json.loads(req.content)
            self.assertEqual(data["model"], "deepseek-v4.1-flash")
            self.assertTrue(data["stream"])
            self.assertEqual(data["thinking"], {"type": "disabled"})
            self.assertNotIn("reasoning_effort", data)
            self.assertNotIn("alice-device", req.content.decode())
        self.assertEqual(sessions[0], sessions[1])
        self.assertNotEqual(sessions[0], sessions[2])
        stats = self.dialog.local_stats()["last_answer"]
        self.assertEqual(stats["source"], "DeepSeek Flash")
        self.assertGreaterEqual(stats["ms"], 0)
        self.assertNotIn("Италии", str(stats))

    async def test_quota_falls_back_without_sharing_credentials(self):
        self.primary = lambda request: httpx.Response(429, text="ignored body")
        self.assertEqual(await self.answer(), "Ответ резерва.")
        self.assertEqual(await self.answer(), "Ответ резерва.")
        self.assertEqual(len(self.requests), 3)
        for req in self.requests[1:]:
            self.assertEqual(req.url.host, "127.0.0.1")
            self.assertEqual(req.headers["Authorization"], "Bearer only-local")
            self.assertNotIn("x-opencode-session", req.headers)
            self.assertNotIn("thinking", json.loads(req.content))
        self.assertEqual(self.dialog.local_stats()["last_answer"]["source"], "Qwen4")

    async def test_no_substitution_of_wrong_model(self):
        self.primary = lambda request: sse("wrong", "Чужой ответ.")
        self.assertEqual(await self.answer(), "Ответ резерва.")

    async def test_missing_secret_does_not_send_another_provider_key(self):
        self.cfg.api_key = ""
        with patch.dict(os.environ, {"GROQ_API_KEY": "unrelated"}):
            self.assertEqual(await self.answer(), "Ответ резерва.")
        self.assertEqual([x.url.host for x in self.requests], ["127.0.0.1"])

    async def test_no_key_or_query_leak_from_rejected_request(self):
        self.primary = lambda request: httpx.Response(403, text="only-primary secret payload")
        with self.assertRaisesRegex(RuntimeError, "^LLM HTTP 403$"):
            _ = [p async for p in self.dialog._tokens([])]

    async def test_structured_response_without_reasoning(self):
        self.primary = lambda req: sse(DEEPSEEK_FLASH, '{"steps":[]}')
        tokens = [p async for p in self.dialog._tokens([], json_mode=True, max_tokens=50)]
        self.assertEqual(json.loads("".join(tokens)), {"steps": []})
        body = json.loads(self.requests[0].content)
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["max_tokens"], 50)
        self.assertEqual(body["thinking"], {"type": "disabled"})

    async def test_parallel_requests_keep_separate_sessions(self):
        answers = await asyncio.gather(self.answer("one"), self.answer("two"))
        self.assertEqual(len(answers), 2)
        self.assertEqual({r.headers["x-opencode-session"] for r in self.requests},
                         {self.dialog._go_session("one"), self.dialog._go_session("two")})
