"""Catalogue title, file index and confirmed audio choice are separate values."""
from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from alice_server.emby import Emby
from alice_server.emby_commands import Command, match


class AudioChoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.emby = Emby()
        self.emby.account = Path(temp.name) / "account.json"
        self.emby.account.write_text(json.dumps({
            "user_id": "viewer", "device_internal_id": 51, "tv_ip": "192.0.2.1",
        }))
        self.emby.tv.ensure_emby = AsyncMock(return_value=False)
        self.emby.tv.restart_emby = AsyncMock()
        self.series = {"Id": "6358", "Name": "Клиника", "Type": "Series"}
        self.first = self.episode("e9", 9, 2)
        self.next = self.episode("e10", 10, 4)
        self.playing = None
        self.audio_index = None
        self.respect_start_index = True
        self.commands = []
        self.emby._request = AsyncMock(side_effect=self.request)
        patcher = patch("alice_server.emby.asyncio.sleep", new_callable=AsyncMock)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def episode(item_id, number, audio_index):
        return {"Id": item_id, "Type": "Episode", "ParentIndexNumber": 11, "IndexNumber": number,
                "MediaStreams": [{"Type": "Video", "Index": 0},
                                 {"Type": "Audio", "Index": 1, "Title": "WinMedia", "Language": "rus"},
                                 {"Type": "Audio", "Index": audio_index, "Title": "Red Head Sound",
                                  "DisplayTitle": "Russian AAC stereo", "Language": "rus"}]}

    async def request(self, method, path, **kwargs):
        if path == "/Users/viewer/Items":
            return {"Items": [self.series]}
        if path == "/Shows/NextUp":
            return {"Items": []}
        if path == f"/Shows/{self.series['Id']}/Episodes":
            return {"Items": [self.first, self.next]}
        if path == "/Sessions":
            return [{"Id": "home", "UserId": "viewer", "InternalDeviceId": 51, "RemoteEndPoint": "192.0.2.1",
                     "SupportsRemoteControl": True, "SupportedCommands": ["SetAudioStreamIndex"],
                     "LastActivityDate": datetime.now(timezone.utc).isoformat(),
                     "NowPlayingItem": self.playing or {},
                     "PlayState": {"AudioStreamIndex": self.audio_index, "IsPaused": False}}]
        if method == "POST" and path == "/Sessions/home/Playing":
            self.commands.append(kwargs["body"])
            self.playing = self.first
            self.audio_index = kwargs["body"].get("AudioStreamIndex", 1) if self.respect_start_index else 1
            return {}
        if method == "POST" and path == "/Sessions/home/Command":
            self.commands.append(kwargs["body"])
            self.audio_index = int(kwargs["body"]["Arguments"]["Index"])
            return {}
        raise AssertionError((method, path))

    async def play(self):
        return await self.emby.execute(Command("episode", "клиника", "Series", season=11, episode=9), "speaker")

    async def test_default_uses_episode_index_and_next_episode_is_resolved_again(self):
        self.assertIn("Включаю", await self.play())
        self.assertEqual(self.commands[0]["AudioStreamIndex"], 2)
        self.assertEqual(self.commands[0]["ItemIds"], ["e9", "e10"])
        self.playing, self.audio_index = self.next, 1
        await self.emby.poll_audio_queue()
        self.assertEqual(self.commands[1], {"Name": "SetAudioStreamIndex", "Arguments": {"Index": "4"}})

    async def test_tv_ignores_start_index_and_confirmed_live_command_applies_default(self):
        self.respect_start_index = False
        self.assertEqual(await self.play(), "Включаю: Клиника, сезон 11, серия 9.")
        self.assertEqual(self.commands[-1]["Arguments"], {"Index": "2"})

    async def test_absent_default_starts_episode_with_regular_audio(self):
        self.first["MediaStreams"].pop()
        self.assertIn("Дорожку Red Head Sound для этой серии не нашла", await self.play())
        self.assertNotIn("AudioStreamIndex", self.commands[0])

    async def test_default_never_applies_to_another_series(self):
        self.series["Id"] = "other"
        self.assertIn("Включаю", await self.play())
        self.assertNotIn("AudioStreamIndex", self.commands[0])
        self.assertIsNone(self.emby.audio_queue)

    async def test_voice_lists_names_and_selects_by_name_and_number(self):
        self.playing = self.first
        self.assertIn("Вторая дорожка. Рэд Хэд Саунд.", await self.emby.execute(match("какие есть голосовые дорожки"), "speaker"))
        for utterance in ("включи озвучку Red Head Sound", "переключи на голосовую дорожку рэд хэд саунд",
                          "выбери вторую голосовую дорожку"):
            with self.subTest(utterance=utterance):
                self.assertEqual(await self.emby.execute(match(utterance), "speaker"), "Озвучка: Рэд Хэд Саунд.")
                self.assertEqual(self.audio_index, 2)

    async def test_duplicate_name_requires_track_number(self):
        self.playing = self.first
        self.first["MediaStreams"].append(dict(self.first["MediaStreams"][-1], Index=8))
        text = await self.emby.execute(match("включи озвучку Red Head Sound"), "speaker")
        self.assertIn("несколько дорожек", text)
        self.assertEqual(self.commands, [])

    async def test_manual_choice_on_new_episode_is_not_undone_by_poll(self):
        await self.play()
        self.playing = self.next
        self.assertEqual(await self.emby.execute(match("включи озвучку WinMedia"), "speaker"), "Озвучка: Вин Медиа.")
        await self.emby.poll_audio_queue()
        self.assertEqual(self.audio_index, 1)
        self.assertEqual(len(self.commands), 2)

    async def test_queue_stops_when_other_media_starts(self):
        await self.play()
        self.playing = self.episode("unrelated", 12, 4)
        await self.emby.poll_audio_queue()
        self.assertEqual(len(self.commands), 1)
        self.assertIsNone(self.emby.audio_queue)

    async def test_a_search_or_negation_does_not_change_audio(self):
        for phrase in ("не включай озвучку Red Head Sound", "покажи озвучку Red Head Sound",
                       "найди песню Red Head Sound"):
            cmd = match(phrase)
            self.assertTrue(cmd is None or cmd.action == "find", phrase)

    async def test_real_voice_router_lists_and_switches_named_audio(self):
        import tests.test_emby_suggest as existing
        fixture = existing.SuggestE2ETests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.addAsyncCleanup(fixture.a.close)
        fixture.s.svc.emby = self.emby
        await fixture.answer("Включи Клинику 11 сезон 9 серию")
        self.assertIn("сезон 11, серия 9", fixture.said())
        self.assertEqual(self.audio_index, 2)
        fixture.s.spoken.clear()
        await fixture.answer("Какие есть озвучки?")
        self.assertIn("Вторая дорожка. Рэд Хэд Саунд.", fixture.said())
        fixture.s.spoken.clear()
        await fixture.answer("Переключи озвучку на Рэд Хэд Саунд")
        self.assertIn("Озвучка: Рэд Хэд Саунд", fixture.said())
        self.assertEqual(self.audio_index, 2)

    async def test_explicit_play_of_current_episode_applies_default_without_restart(self):
        self.playing, self.audio_index = self.first, 1
        self.assertIn("Продолжаю",await self.play())
        self.assertEqual(self.commands, [{"Name": "SetAudioStreamIndex", "Arguments": {"Index": "2"}}])

    async def test_list_reads_each_track_and_opens_microphone_on_real_voice_pipeline(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import numpy as np
        import tests.test_emby_suggest as existing
        from alice_server.uniproxy import UniproxySession

        fixture = existing.SuggestE2ETests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.addAsyncCleanup(fixture.a.close)
        session = fixture.s
        session.svc.emby = self.emby
        session.cfg = session.svc.cfg
        session._tasks = set()
        session._next_out_stream = 2
        session._speak_sentences = UniproxySession._speak_sentences.__get__(session)
        session.send_json = AsyncMock()
        session._send_audio = AsyncMock()
        synth = AsyncMock(return_value=(np.ones(480), 48000))
        session.svc.tts = SimpleNamespace(synth_pcm=synth)
        encoder = SimpleNamespace(add=lambda *args: b"audio", close=lambda: b"end", silence=lambda *args: b"")
        self.playing = self.first
        with patch("alice_server.uniproxy.OggOpusStreamEncoder", return_value=encoder):
            await fixture.answer("Какие есть озвучки?")
            response = next(call.args[0]["directive"]["payload"] for call in session.send_json.await_args_list
                            if call.args[0].get("directive", {}).get("header", {}).get("name") == "VinsResponse")
            self.assertTrue(response["voice_response"]["should_listen"])
            self.assertEqual([call.args[0] for call in synth.await_args_list], [
                "Доступны озвучки.", "Первая дорожка. Вин Медиа.", "Вторая дорожка. Рэд Хэд Саунд.",
                "Какую дорожку включить? Скажи номер.",
            ])
            await fixture.answer("вторую")
        self.assertEqual(self.commands[-1]["Arguments"], {"Index": "2"})

    async def test_number_cannot_select_track_after_episode_changes(self):
        import tests.test_emby_suggest as existing
        fixture = existing.SuggestE2ETests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.addAsyncCleanup(fixture.a.close)
        fixture.s.svc.emby = self.emby
        self.playing = self.first
        await fixture.answer("Какие есть озвучки?")
        self.playing = self.next
        await fixture.answer("вторую")
        self.assertIn("Видео сменилось", fixture.said())
        self.assertEqual(self.commands, [])

    async def test_empty_audio_list_does_not_offer_selection(self):
        import tests.test_emby_suggest as existing
        fixture = existing.SuggestE2ETests()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.tmp.cleanup)
        self.addAsyncCleanup(fixture.a.close)
        fixture.s.svc.emby = self.emby
        self.playing = dict(self.first, MediaStreams=[{"Type": "Video", "Index": 0}])
        await fixture.answer("Какие есть озвучки?")
        self.assertIn("нет доступных дорожек", fixture.said())
        self.assertIsNone(fixture.s._track_offer)
        self.assertFalse(fixture.said().endswith("?"))
