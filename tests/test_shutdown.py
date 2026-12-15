"""Остановка сервиса закрывает соединения станций: иначе graceful shutdown
виснет до SIGKILL от systemd, а станция теряет сессию посреди ответа."""
import tempfile
import unittest

from alice_server.config import Config
from alice_server.uniproxy import Services, UniproxySession


class _Ws:
    headers: dict = {}

    def __init__(self, fail=False):
        self.closed = 0
        self.fail = fail

    async def close(self):
        self.closed += 1
        if self.fail:
            raise RuntimeError("соединение уже закрыто")


class _Session:
    def __init__(self):
        self.closed = 0

    async def close(self):
        self.closed += 1


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.server.log_traffic = False
        self.svc = Services(cfg)

    async def test_close_connections_closes_every_session(self):
        first, second = _Session(), _Session()
        self.svc.connections["one"] = {first}
        self.svc.connections["two"] = {second}
        await self.svc.close_connections()
        self.assertEqual((first.closed, second.closed), (1, 1))

    async def test_close_connections_survives_broken_session(self):
        class Broken:
            async def close(self):
                raise RuntimeError("упало")

        self.svc.connections["one"] = {Broken()}
        await self.svc.close_connections()  # не должно raising наружу

    async def test_session_close_calls_ws(self):
        ws = _Ws()
        session = UniproxySession(ws, self.svc)
        await session.close()
        self.assertEqual(ws.closed, 1)

    async def test_session_close_swallows_ws_error(self):
        ws = _Ws(fail=True)
        session = UniproxySession(ws, self.svc)
        await session.close()
        self.assertEqual(ws.closed, 1)


    async def test_finalize_voice_cancels_previous_current_first(self):
        import asyncio as _asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        session = UniproxySession(_Ws(), self.svc)

        async def _slow():
            await _asyncio.sleep(60)

        prev = _asyncio.create_task(_slow())
        session._current = prev
        session._process_voice = AsyncMock()
        req = SimpleNamespace(finalized=False, request_id="12345678",
                            decoder=SimpleNamespace(pcm=SimpleNamespace(size=16000)))
        await session._finalize_voice(req, reason="test")
        self.assertTrue(prev.done())
        self.assertIsNot(session._current, prev)

if __name__ == "__main__":
    unittest.main()