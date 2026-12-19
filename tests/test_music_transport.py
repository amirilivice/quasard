import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from alice_server import intents
from alice_server.config import MusicCfg
from alice_server.music import Session, TrackInfo
from alice_server.music_zgpd import Music
from alice_server.uniproxy import UniproxySession


class MusicTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.music = Music(MusicCfg(), Path(self.temp.name))
        self.track = TrackInfo("42", "Трек", "Исполнитель", 200000, "")
        self.session = Session("list", "Плейлист", queue=[self.track], pos=0)
        self.music.sessions["speaker"] = self.session

    async def test_pause_keeps_track_and_queue(self):
        directives = await self.music.pause_directives("speaker", "request")
        self.assertEqual([d["name"] for d in directives], ["playback_pause"])
        self.assertIs(self.session.current, self.track)
        self.assertEqual(self.session.pos, 0)
        self.assertEqual(self.session.queue, [self.track])

    async def test_resume_uses_exact_device_offset(self):
        self.music.observe_player_state("speaker", {
            "PlayerState": "Paused", "OffsetMs": 47123,
            "CurrentlyPlaying": {"StreamId": "42"},
        })
        self.music.stream_url = AsyncMock(return_value=("http://local/t/42", 320))
        directives = await self.music.resume_directives("speaker", "request")
        self.assertEqual(directives[0]["payload"]["stream"]["offset_ms"], 47123)
        self.assertEqual(directives[0]["payload"]["stream"]["id"], "42")
        self.assertEqual(self.session.pos, 0)

    async def test_resume_already_playing_does_not_restart(self):
        self.music.observe_player_state("speaker", {
            "PlayerState": "Playing", "CurrentlyPlaying": {"StreamId": "42"}, "OffsetMs": 9999,
        })
        self.music.play_directives = AsyncMock()
        self.assertEqual(await self.music.resume_directives("speaker", "request"), [])
        self.music.play_directives.assert_not_called()

    async def test_unsolicited_transport_command_is_push(self):
        session = UniproxySession.__new__(UniproxySession)
        session.send_json = AsyncMock()
        await session.speak_directives([{"name": "playback_pause", "type": "client_action"}])
        message = session.send_json.await_args.args[0]
        self.assertEqual(message["directive"]["header"]["namespace"], "System")
        self.assertEqual(message["directive"]["header"]["name"], "Push")

    async def test_pause_and_resume_phrases(self):
        for phrase in ("стоп", "пауза", "останови музыку", "выключи музыку"):
            self.assertEqual(intents.match_music(phrase), ("pause", ""))
        for phrase in ("продолжи", "продолжи музыку", "продолжай", "возобнови"):
            self.assertEqual(intents.match_music(phrase), ("resume", ""))

class RateFailureTests(unittest.IsolatedAsyncioTestCase):
    def test_info_missing_id_defaults_empty(self):
        from alice_server.music_zgpd import Music

        info = Music._info({"title": "x"})
        self.assertEqual(info.id, "")

    async def test_rate_failure_returns_none_not_current(self):
        import contextlib
        from types import SimpleNamespace

        from alice_server.music_zgpd import Music

        music = Music.__new__(Music)
        current = Music._info({"id": 7, "title": "Семь", "artist_name": "A", "duration": 1})
        music.sessions = {"speaker": SimpleNamespace(current=current)}

        class DeadClient:
            async def post(self, url):
                raise RuntimeError("zgpd down")

        @contextlib.asynccontextmanager
        async def dead_http():
            yield DeadClient()

        music._http = dead_http
        result = await music.rate("speaker", True)
        self.assertIsNone(result)

class RadioDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_radio_genre_loop_stops_at_deadline(self):
        import asyncio as _asyncio
        from unittest.mock import patch

        from alice_server import music_zgpd
        from alice_server.music_zgpd import Music

        music = Music.__new__(Music)
        calls = []

        async def fake_get(path):
            calls.append(path)
            if path.endswith("/api/radio/genres"):
                return {"genres": [{"key": f"g{i}", "label": f"жанр{i}"} for i in range(6)]}
            await _asyncio.sleep(0.2)
            return {"stations": []}

        music._get = fake_get
        with patch.object(music_zgpd, "_RADIO_DEADLINE_S", 0.35):
            result = await music._radio_station("джаз")
        self.assertIsNone(result)
        station_calls = [c for c in calls if "stations?genre=" in c]
        self.assertLessEqual(len(station_calls), 3)
