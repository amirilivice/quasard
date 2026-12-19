"""Раунд 45: бюджет голосового ответа при холодном запуске Emby.

Полный путь от фразы «включи 11 сезон 9 серию Клиники» до произносимого ответа:
emby.match -> Emby.execute -> play -> ожидание управляемой сессии -> PlayNow ->
подтверждение. Бюджет 10 с — по прецеденту MUSIC_CONFIRM_TIMEOUT_S (proof of
start) и принципу samsung_tv «молчаливая полуминутная пауза хуже честной ошибки».
Синтетика: Samsung TV API и Emby API только в моках, управляемые виртуальные часы.
"""
import asyncio
import inspect
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from alice_server import emby as emby_module
from alice_server import samsung_tv as samsung_tv_module
from alice_server.emby import Emby
from alice_server.emby_commands import match

EPOCH = 1_796_851_160.0
BUDGET = 10.0  # PLAY_BUDGET_S в emby.py; здесь literal, чтобы красный прогон был виден
PHRASE = "включи 11 сезон 9 серию Клиники"


class FakeClock:
    """Виртуальные часы: sleep двигает время, реального ожидания нет."""

    def __init__(self):
        self.t = EPOCH

    def time(self):
        return self.t

    def monotonic(self):
        return self.t

    async def sleep(self, dt):
        self.t += dt


class Stand:
    """Emby с моками ТВ и API на управляемых часах."""

    def __init__(self, case, *, app_open=False, open_via_rest=True, rest_code=200,
                 ready_at_read=None, confirm=True):
        self.clock = FakeClock()
        real_time = emby_module.time
        emby_module.time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
        case.addCleanup(setattr, emby_module, "time", real_time)
        saved_asyncio = emby_module.asyncio
        emby_module.asyncio = SimpleNamespace(sleep=self.clock.sleep, Lock=asyncio.Lock,
                                              TimeoutError=asyncio.TimeoutError,
                                              wait_for=asyncio.wait_for)
        case.addCleanup(setattr, emby_module, "asyncio", saved_asyncio)
        saved_tv_asyncio = samsung_tv_module.asyncio
        samsung_tv_module.asyncio = SimpleNamespace(sleep=self.clock.sleep,
                                                   wait_for=asyncio.wait_for,
                                                   TimeoutError=asyncio.TimeoutError)
        case.addCleanup(setattr, samsung_tv_module, "asyncio", saved_tv_asyncio)

        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        account = Path(temp.name) / "account.json"
        account.write_text(json.dumps({
            "user_id": "viewer", "device_internal_id": 51, "tv_ip": "192.0.2.1",
            "tv_app_id": "test-emby",
        }))
        self.emby = Emby()
        self.emby.account = account
        self.emby.tv.account = account
        self.emby.tv.power_state = AsyncMock(return_value="on")
        self.emby.tv.power_on = AsyncMock()
        self.emby.tv.remote = AsyncMock(side_effect=self.remote)
        self.emby._request = AsyncMock(side_effect=self.request)

        self.open = app_open
        self.open_via_rest = open_via_rest
        self.rest_code = rest_code
        self.ready_at_read = ready_at_read
        self.confirm = confirm
        self.reads = 0
        self.plays = 0
        self.paths = []
        transport = httpx.MockTransport(self.tv_response)
        client_type = httpx.AsyncClient
        patcher = patch("alice_server.samsung_tv.httpx.AsyncClient",
                        side_effect=lambda **kwargs: client_type(transport=transport, **kwargs))
        patcher.start()
        case.addCleanup(patcher.stop)

    async def remote(self, batch):
        # Сокетный запуск ничего не открывает: приложение открывается только через REST.
        pass

    def tv_response(self, request):
        if request.url.path != "/api/v2/applications/test-emby":
            raise AssertionError(request.url.path)
        if request.method == "GET":
            return httpx.Response(200, json={"visible": self.open, "running": self.open})
        if request.method == "POST":
            if self.rest_code == 200 and self.open_via_rest:
                self.open = True
            return httpx.Response(self.rest_code)
        if request.method == "DELETE":
            return httpx.Response(500)
        raise AssertionError(request.method)

    async def request(self, method, path, **kwargs):
        self.paths.append((method, path))
        if path == "/Users/viewer/Items":
            return {"Items": [{"Id": "scrubs", "Name": "Клиника", "Type": "Series"}]}
        if path == "/Shows/NextUp":
            return {"Items": []}
        if path == "/Shows/scrubs/Episodes":
            return {"Items": [{"Id": "s11e09", "Name": "Серия",
                               "ParentIndexNumber": 11, "IndexNumber": 9}]}
        if path == "/Sessions":
            self.reads += 1
            fresh = self.ready_at_read is not None and self.reads >= self.ready_at_read
            stamp = datetime.fromtimestamp(self.clock.t, timezone.utc).isoformat()
            result = {"Id": "tv-session" if fresh else "stale", "UserId": "viewer",
                      "InternalDeviceId": 51, "RemoteEndPoint": "192.0.2.1",
                      "SupportsRemoteControl": fresh, "LastActivityDate": stamp}
            if fresh and self.plays:
                result["NowPlayingItem"] = {"Id": "s11e09"}
                result["PlayState"] = {"IsPaused": not self.confirm, "PositionTicks": 0}
            return [result]
        if method == "POST" and path == "/Sessions/tv-session/Playing":
            self.plays += 1
            return {}
        raise AssertionError((method, path))

    async def speak_phrase(self):
        command = match(PHRASE)
        started = self.clock.t
        speech = await self.emby.execute(command, "station-1")
        return command, speech, self.clock.t - started


class ResponseBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_deadline_closes_coroutine_without_starting_it(self):
        started = []

        async def operation():
            started.append(True)

        with patch.object(emby_module, "time", SimpleNamespace(monotonic=lambda: 10.0)):
            for deadline in (9.0, 10.0):
                with self.subTest(deadline=deadline):
                    coro = operation()
                    try:
                        with self.assertRaises(asyncio.TimeoutError):
                            await Emby()._within_budget(coro, deadline)
                        self.assertEqual(started, [])
                        self.assertEqual(inspect.getcoroutinestate(coro), inspect.CORO_CLOSED)
                    finally:
                        coro.close()

    async def test_fast_path_answers_within_budget(self):
        """Быстрый путь: ТВ готов, сессия управляемая сразу — ответ не хуже старого."""
        stand = Stand(self, app_open=True, ready_at_read=1)
        command, speech, elapsed = await stand.speak_phrase()
        self.assertEqual((command.action, command.season, command.episode), ("episode", 11, 9))
        self.assertTrue(speech.startswith("Включаю: Клиника, сезон 11, серия 9"))
        self.assertLess(elapsed, 2.0)
        self.assertLessEqual(elapsed, BUDGET)
        self.assertEqual(stand.plays, 1)

    async def test_slow_launch_beyond_budget_answers_honestly(self):
        """Медленный запуск: сессия появилась бы только после бюджета — честный ответ в бюджете."""
        stand = Stand(self, open_via_rest=True, ready_at_read=12)
        command, speech, elapsed = await stand.speak_phrase()
        self.assertLessEqual(elapsed, BUDGET + 0.001)
        self.assertIn("не готов к управлению", speech)
        self.assertIn("вручную", speech)
        self.assertIn("Воспроизведение не подтверждено", speech)
        self.assertNotIn("Включаю", speech)
        self.assertEqual(stand.plays, 0)
        self.assertLess(stand.reads, 20)

    async def test_slow_launch_within_budget_still_succeeds(self):
        """Запуск в пределах бюджета не деградирует: успех остаётся успехом."""
        stand = Stand(self, open_via_rest=True, ready_at_read=5)
        command, speech, elapsed = await stand.speak_phrase()
        self.assertTrue(speech.startswith("Включаю: Клиника, сезон 11, серия 9"))
        self.assertLessEqual(elapsed, BUDGET)
        self.assertEqual(stand.plays, 1)

    async def test_unavailable_is_bounded_and_honest(self):
        """Недоступность (500 + нет сессии): ответ в бюджете, ноль команд, ноль повторов."""
        stand = Stand(self, open_via_rest=False, rest_code=500, ready_at_read=None)
        command, speech, elapsed = await stand.speak_phrase()
        self.assertLessEqual(elapsed, BUDGET + 0.001)
        self.assertIn("не готов к управлению", speech)
        self.assertIn("вручную", speech)
        self.assertIn("Воспроизведение не подтверждено", speech)
        self.assertEqual(stand.plays, 0)
        self.assertLess(stand.reads, 20)
        self.assertEqual(sum(1 for method, _ in stand.paths if method != "GET"), 0)

    async def test_cancel_during_wait_sends_no_late_command(self):
        """Отмена в ожидании сессии: поздних команд нет, отмена не глотается."""
        stand = Stand(self, open_via_rest=False, rest_code=500, ready_at_read=None)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = stand.emby._request.side_effect

        async def gated(method, path, **kwargs):
            if path == "/Sessions" and not entered.is_set():
                entered.set()
                await release.wait()
            return await original(method, path, **kwargs)

        stand.emby._request.side_effect = gated
        task = asyncio.create_task(stand.emby.execute(match(PHRASE), "station-1"))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(stand.plays, 0)
        self.assertFalse(any(method == "POST" for method, _ in stand.paths))


if __name__ == "__main__":
    unittest.main()