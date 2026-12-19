import asyncio
import unittest
from unittest.mock import AsyncMock

from alice_server.config import LlmCfg
from alice_server.llm import Dialog


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_is_temporary_and_primary_is_retried(self):
        dialog=Dialog(LlmCfg(base_url="http://primary/v1",fallback_base_url="http://fallback/v1",fallback_model="backup"))
        self.addAsyncCleanup(dialog._client.aclose)
        dialog._internet_context=AsyncMock(return_value="")
        calls=[]
        async def tokens(messages,fallback=False):
            calls.append(fallback)
            if not fallback:
                raise ConnectionError("offline")
            yield "Привет."
        dialog._tokens=tokens
        self.assertEqual([s async for s in dialog.stream("s","Привет")],["Привет."])
        self.assertEqual(calls,[False,True])
        calls.clear()
        self.assertEqual([s async for s in dialog.stream("s","Привет")],["Привет."])
        self.assertEqual(calls,[True])
        dialog._primary_retry_at=0
        calls.clear()
        self.assertEqual([s async for s in dialog.stream("s","Привет")],["Привет."])
        self.assertEqual(calls,[False,True])


class FirstPhraseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dialog = Dialog(LlmCfg(fallback_base_url="http://backup", first_token_timeout=0.1))
        self.addAsyncCleanup(self.dialog._client.aclose)
        self.dialog._internet_context = AsyncMock(return_value="")
        self.calls = []

    async def collect(self):
        return [s async for s in self.dialog.stream("s", "Вопрос")]

    async def test_broken_and_empty_streams_retry_without_leaking_prefix(self):
        async def tokens(messages, fallback=False):
            self.calls.append(fallback)
            if fallback:
                yield "Запасной ответ."
                return
            yield " "
            yield "<thi"
            yield "nk>Не читать.</think>"
            yield "Ошибка" if broken else ""
            if broken:
                raise ConnectionError

        self.dialog._tokens = tokens
        for broken in (False, True):
            self.dialog._primary_retry_at = 0
            self.calls.clear()
            self.assertEqual(await self.collect(), ["Запасной ответ."])
            self.assertEqual(self.calls, [False, True])
        self.assertNotIn("Ошибка", str(self.dialog._history))

    async def test_reasoning_does_not_extend_deadline_or_leak_task(self):
        closed = asyncio.Event()

        async def tokens(messages, fallback=False):
            if fallback:
                self.assertTrue(closed.is_set())
                yield "Ответ."
                return
            try:
                yield "<think>"
                await asyncio.Event().wait()
            finally:
                closed.set()

        self.dialog._tokens = tokens
        self.assertEqual(await asyncio.wait_for(self.collect(), 2), ["Ответ."])

    async def test_no_second_answer_if_first_phrase_was_emitted(self):
        async def tokens(messages, fallback=False):
            self.calls.append(fallback)
            yield "Это первая фраза."
            raise ConnectionError

        self.dialog._tokens = tokens
        output = self.dialog.stream("s", "Вопрос")
        self.assertEqual(await anext(output), "Это первая фраза.")
        with self.assertRaises(ConnectionError):
            await anext(output)
        self.assertEqual(self.calls, [False])

    async def test_interruption_closes_primary_without_retry(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def tokens(messages, fallback=False):
            self.calls.append(fallback)
            try:
                started.set()
                await asyncio.Event().wait()
                yield "Ответ."
            finally:
                closed.set()

        self.dialog._tokens = tokens
        task = asyncio.create_task(self.collect())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertEqual(self.calls, [False])
