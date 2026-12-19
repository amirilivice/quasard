"""Exercise the full Samsung launch to Emby PlayNow path without a TV."""
from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from alice_server.emby import Emby
from alice_server.emby_commands import Command


class EmbyAutostartTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.emby = Emby()
        account = Path(temp.name) / "account.json"
        account.write_text(json.dumps({
            "user_id": "viewer", "device_internal_id": 51, "tv_ip": "192.0.2.1", "tv_app_id": "test-emby",
        }))
        self.emby.account = self.emby.tv.account = account
        self.emby.tv.power_state = AsyncMock(return_value="on")
        self.emby.tv.power_on = AsyncMock()
        self.emby.tv.remote = AsyncMock(side_effect=self.remote)
        self.emby._request = AsyncMock(side_effect=self.emby_request)
        self.open = False
        self.launch_events = []
        self.rest_code = 200
        self.rest_opens = True
        self.ws_opens = None
        self.make_ready = True
        self.confirm_play = True
        self.played = False
        self.session_reads = 0
        self.launch_attempts = 0
        self.emby_paths = []
        self.play_posts = 0
        self.play_body = None
        self.other_active = False
        client_type = httpx.AsyncClient
        transport = httpx.MockTransport(self.tv_response)
        patcher = patch("alice_server.samsung_tv.httpx.AsyncClient",
                        side_effect=lambda **kwargs: client_type(transport=transport, **kwargs))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def remote(self, batch):
        action = batch[0]["params"]["data"]["action_type"]
        self.launch_events.append(action)
        if action == self.ws_opens:
            self.open = True

    def tv_response(self, request):
        self.assertEqual(request.url.path, "/api/v2/applications/test-emby")
        if request.method == "GET":
            return httpx.Response(200, json={"visible": self.open, "running": self.open})
        self.launch_events.append(request.method)
        if request.method == "POST":
            self.launch_attempts += 1
            if self.rest_code == 200 and self.rest_opens:
                self.open = True
            return httpx.Response(self.rest_code)
        if request.method == "DELETE":
            return httpx.Response(500)
        raise AssertionError(request.method)

    async def emby_request(self, method, path, **kwargs):
        self.emby_paths.append((method, path))
        if path == "/Users/viewer/Items":
            return {"Items": [{"Id": "scrubs", "Name": "Клиника", "Type": "Series"}]}
        if path == "/Shows/NextUp":
            return {"Items": []}
        if path == "/Shows/scrubs/Episodes":
            return {"Items": [{"Id": "s11e09", "Name": "Серия", "ParentIndexNumber": 11, "IndexNumber": 9}]}
        if path == "/Sessions":
            self.session_reads += 1
            fresh = self.open and self.make_ready and self.session_reads >= 6
            result = {"Id": "fresh" if fresh else "stale", "UserId": "viewer", "InternalDeviceId": 51,
                      "RemoteEndPoint": "192.0.2.1", "SupportsRemoteControl": fresh,
                      "LastActivityDate": datetime.now(timezone.utc).isoformat() if fresh else "2024-01-01T00:00:00Z"}
            if self.played:
                result["NowPlayingItem"] = {"Id": "s11e09"}
                result["PlayState"] = {"IsPaused": not self.confirm_play, "PositionTicks": 0}
            sessions = [result]
            if self.other_active:
                sessions.insert(0, {"Id": "phone", "UserId": "viewer", "InternalDeviceId": 99,
                                    "RemoteEndPoint": "192.0.2.99:50000", "SupportsRemoteControl": True,
                                    "NowPlayingItem": {"Id": "music"}, "PlayState": {"IsPaused": False},
                                    "LastActivityDate": datetime.now(timezone.utc).isoformat()})
            return sessions
        if method == "POST" and path == "/Sessions/fresh/Playing":
            self.assertGreaterEqual(self.session_reads, 6)
            self.assertEqual(kwargs["body"]["ItemIds"], ["s11e09"])
            self.play_posts += 1
            self.play_body = kwargs["body"]
            self.played = True
            return {}
        raise AssertionError((method, path))

    async def play(self):
        return await self.emby.play(Command("episode", "клиника", "Series", season=11, episode=9))

    async def test_native_launch_ignored_rest_opens_and_fresh_session_plays_episode(self):
        self.assertIn("Включаю: Клиника, сезон 11, серия 9", await self.play())
        self.assertEqual(self.launch_events, ["NATIVE_LAUNCH", "POST"])
        self.assertTrue(self.played)
        self.emby.tv.power_on.assert_awaited_once()

    async def test_native_launch_succeeds_without_fallback(self):
        self.ws_opens = "NATIVE_LAUNCH"
        self.assertIn("Включаю", await self.play())
        self.assertEqual(self.launch_events, ["NATIVE_LAUNCH"])

    async def test_rest_500_falls_back_to_deep_link(self):
        self.rest_code = 500
        self.ws_opens = "DEEP_LINK"
        self.assertIn("Включаю", await self.play())
        self.assertEqual(self.launch_events, ["NATIVE_LAUNCH", "POST", "DEEP_LINK"])

    async def test_no_fresh_session_never_sends_play_or_delete(self):
        self.make_ready = False
        self.assertIn("Воспроизведение не подтверждено", await self.play())
        self.assertEqual(self.launch_events, ["NATIVE_LAUNCH", "POST"])
        self.assertFalse(self.played)

    async def test_open_app_restart_500_allows_late_session_recovery(self):
        self.open = True
        self.assertIn("Включаю", await self.play())
        self.assertEqual(self.launch_events, ["DELETE"])

    async def test_paused_item_is_not_counted_as_playing(self):
        self.confirm_play = False
        self.assertIn("пока не подтвердил", await self.play())
        self.assertTrue(self.played)

    async def test_already_visible_app_does_not_send_launch(self):
        self.open = True
        self.session_reads = 5
        self.assertIn("Включаю", await self.play())
        self.assertEqual(self.launch_events, [])
        self.emby.tv.power_on.assert_not_awaited()

    async def test_pairing_refusal_does_not_switch_to_another_transport(self):
        self.emby.tv.remote.side_effect = RuntimeError("Пульт не авторизован")
        self.assertIn("не готов", await self.play())
        self.assertEqual(self.launch_events, [])
        self.assertFalse(self.played)

    async def test_other_client_active_gets_zero_operations(self):
        """Включённый ТВ без управляемой сессии, но другой клиент активен: не трогаем его."""
        self.other_active = True
        self.rest_opens = False
        result = await self.play()
        self.assertIn("Воспроизведение не подтверждено", result)
        self.assertIn("вручную", result)
        self.assertFalse(self.played)
        self.assertEqual(self.play_posts, 0)
        self.assertEqual(self.launch_attempts, 1)
        self.assertEqual(self.launch_events, ["NATIVE_LAUNCH", "POST", "DEEP_LINK"])
        self.assertLessEqual(self.session_reads, 20)
        self.assertTrue(all(method == "GET" for method, _ in self.emby_paths))
        self.assertFalse(any("phone" in path for _, path in self.emby_paths))

    async def test_success_sends_exactly_one_playnow_for_chosen_episode(self):
        self.assertIn("Включаю: Клиника, сезон 11, серия 9", await self.play())
        self.assertEqual(self.play_posts, 1)
        self.assertEqual(self.play_body["ItemIds"], ["s11e09"])
        self.assertEqual(self.play_body["PlayCommand"], "PlayNow")

    async def test_rest_500_no_support_times_out_without_retry(self):
        self.rest_code = 500
        result = await self.play()
        self.assertIn("Воспроизведение не подтверждено", result)
        self.assertIn("вручную", result)
        self.assertEqual(self.launch_attempts, 1)
        self.assertEqual(self.launch_events.count("POST"), 1)
        self.assertFalse(self.played)
        self.assertLessEqual(self.session_reads, 20)

    async def test_unconfirmed_play_does_not_enable_device_target(self):
        self.confirm_play = False
        result = await self.emby.execute(
            Command("episode", "клиника", "Series", season=11, episode=9), "station-1")
        self.assertTrue(result.startswith("Команда отправлена"))
        self.assertEqual(self.play_posts, 1)
        saved = json.loads(self.emby.account.read_text())
        self.assertNotIn("station-1", saved.get("voice_devices", []))
