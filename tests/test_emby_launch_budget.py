"""Раунд 52: честный общий таймаут запуска Emby.

R45 ограничил лишь опрос сессии и цикл подтверждения; ensure_emby (открытие ТВ)
и один медленный in-flight await могут выходить за общий бюджет, а PlayNow мог
уходить после истечения бюджета. Здесь — единый монотонный дедлайн от начала
оркестрации: короткие реальные asyncio sleeps на моках, изолированный стенд,
никаких запросов к живым ТВ, Emby или ЗГПД.
"""
import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from alice_server import emby as emby_module
from alice_server.emby import Emby
from alice_server.emby_commands import match

PHRASE = "включи 11 сезон 9 серию Клиники"


class Stand:
    """Emby на моках ТВ и API с короткими реальными задержками."""

    def __init__(self, case, *, budget=0.5, open_sleep=0.0, get_latency=0.0,
                 confirm=False, playnow_error=None, playnow_error_sleep=0.0):
        self.budget = budget
        self.open_sleep = open_sleep
        self.get_latency = get_latency
        self.confirm = confirm
        self.playnow_error = playnow_error
        self.playnow_error_sleep = playnow_error_sleep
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
        self.emby.tv.ensure_emby = AsyncMock(side_effect=self.ensure_emby)
        self.emby.tv.restart_emby = AsyncMock()
        self.plays = 0
        self.calls = []
        self.emby._request = AsyncMock(side_effect=self.request)
        patcher = patch.object(emby_module, "PLAY_BUDGET_S", self.budget)
        patcher.start()
        case.addCleanup(patcher.stop)

    async def ensure_emby(self):
        if self.open_sleep:
            await asyncio.sleep(self.open_sleep)
        return False  # приложение уже открыто — команд запуска не требуется

    async def request(self, method, path, **kwargs):
        self.calls.append((method, path, time.monotonic()))
        if path == "/Users/viewer/Items":
            return {"Items": [{"Id": "scrubs", "Name": "Клиники", "Type": "Series"}]}
        if path == "/Shows/NextUp":
            return {"Items": []}
        if path == "/Shows/scrubs/Episodes":
            return {"Items": [{"Id": "s11e09", "Name": "Серия",
                               "ParentIndexNumber": 11, "IndexNumber": 9}]}
        if path == "/Sessions" and method == "GET":
            if self.get_latency:
                await asyncio.sleep(self.get_latency)
            stamp = datetime.now(timezone.utc).isoformat()
            result = {"Id": "tv-session", "UserId": "viewer", "InternalDeviceId": 51,
                      "RemoteEndPoint": "192.0.2.1", "SupportsRemoteControl": True,
                      "LastActivityDate": stamp}
            if self.confirm and self.plays:
                result["NowPlayingItem"] = {"Id": "s11e09"}
                result["PlayState"] = {"IsPaused": False, "PositionTicks": 0}
            return [result]
        if method == "POST" and path == "/Sessions/tv-session/Playing":
            self.plays += 1
            if self.playnow_error_sleep:
                await asyncio.sleep(self.playnow_error_sleep)
            if self.playnow_error is not None:
                raise self.playnow_error
            return {}
        raise AssertionError((method, path))

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]

    async def speak(self):
        started = time.monotonic()
        speech = await self.emby.execute(match(PHRASE), "station-1")
        return speech, time.monotonic() - started


class LaunchBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_open_is_bounded_and_sends_nothing(self):
        """Медленное открытие выходит за бюджет: ответ в бюджете, ноль команд после дедлайна."""
        stand = Stand(self, budget=0.5, open_sleep=0.9)
        speech, elapsed = await stand.speak()
        self.assertLessEqual(elapsed, 0.8, f"бюджет 0.5 exceeded: {elapsed:.2f}s")
        self.assertEqual(stand.plays, 0)
        self.assertIn("вручную", speech)
        self.assertNotIn("Команда отправлена", speech)
        posts = len(stand.posts())
        self.assertIsNone(stand.emby.audio_queue)
        await asyncio.sleep(0.15)
        self.assertEqual(len(stand.posts()), posts, "поздняя команда после дедлайна")

    async def test_slow_inflight_get_is_bounded(self):
        """Один медленный in-flight await не выводит ответ за общий бюджет."""
        stand = Stand(self, budget=1.2, get_latency=1.0, confirm=False)
        speech, elapsed = await stand.speak()
        self.assertLessEqual(elapsed, 1.45, f"бюджет 1.2 exceeded: {elapsed:.2f}s")
        self.assertEqual(stand.plays, 1)
        self.assertIn("проверь экран", speech)
        self.assertIn("не подтвердил", speech)
        self.assertNotIn("Включаю", speech)

    async def test_fast_path_stays_consistent(self):
        """Согласованный быстрый путь не деградировал: успех и сообщение прежние."""
        stand = Stand(self, budget=5.0, confirm=True)
        speech, elapsed = await stand.speak()
        self.assertTrue(speech.startswith("Включаю: Клиники, сезон 11, серия 9"))
        self.assertLess(elapsed, 2.0)
        self.assertEqual(stand.plays, 1)

    async def test_interrupted_playnow_is_honest_unknown(self):
        """Прерванный PlayNow: запуск не подтверждён, без дубля и без обещания тишины."""
        stand = Stand(self, budget=5.0, playnow_error=httpx.ReadTimeout("mid-flight"),
                      playnow_error_sleep=0.05)
        speech, elapsed = await stand.speak()
        self.assertIn("не подтверждён", speech)
        self.assertIn("проверь экран", speech)
        self.assertNotIn("ничего не отправлял", speech)
        self.assertNotIn("Включаю", speech)
        self.assertEqual(stand.plays, 1, "дубль/автоповтор PlayNow")
        await asyncio.sleep(0.1)
        self.assertEqual(stand.plays, 1)

    async def test_deadline_exhausted_before_playnow_sends_nothing(self):
        """Бюджет исчерпан до отправки: ноль команд, понятная подсказка."""
        # ожидание сессии сжирает весь бюджет — PlayNow после дедлайна не уходит
        stand = Stand(self, budget=0.3, get_latency=0.35, confirm=True)
        speech, elapsed = await stand.speak()
        self.assertLessEqual(elapsed, 0.5, f"бюджет 0.3 exceeded: {elapsed:.2f}s")
        self.assertEqual(stand.plays, 0)
        self.assertIn("вручную", speech)
        self.assertNotIn("Команда отправлена", speech)


if __name__ == "__main__":
    unittest.main()