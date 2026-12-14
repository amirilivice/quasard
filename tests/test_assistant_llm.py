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
