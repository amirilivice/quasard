"""ZGPD stream proxy against a dead upstream: clean 502, never a traceback 500."""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ZgpdProxyDeadUpstreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["ZGPD_BASE"] = "http://127.0.0.1:8799"
        os.environ["KOLONKA_MUSIC_CACHE"] = self.tmp.name
        token_file = Path(self.tmp.name) / "token.txt"
        token_file.write_text("dummy-token")
        os.environ["ZGPD_TOKEN_FILE"] = str(token_file)
        import zgpd_stream_proxy as proxy

        self.proxy = importlib.reload(proxy)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.proxy.app), base_url="http://proxy.test")
        self.addAsyncCleanup(self.client.aclose)

    async def test_track_dead_upstream_is_502_not_500(self):
        r = await self.client.get("/t/999999")
        self.assertEqual(r.status_code, 502)
        self.assertIn("upstream error", r.json()["detail"])

    async def test_radio_dead_upstream_is_502_and_health_ok(self):
        r = await self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        r = await self.client.get("/r/teststation")
        self.assertEqual(r.status_code, 502)
        self.assertIn("upstream error", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
