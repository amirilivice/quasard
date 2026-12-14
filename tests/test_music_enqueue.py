"""Вставка трека в очередь ЗГПД: фразы, позиция в очереди, честность без плеера."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server import intents
from alice_server.config import MusicCfg
from alice_server.music import Session, TrackInfo
from alice_server.music_zgpd import Music
from alice_server.uniproxy import UniproxySession


class EnqueuePhraseTests(unittest.TestCase):
    def test_enqueue_phrases(self):
        self.assertEqual(intents.match_music("поставь этот трек следующим"), ("enqueue", "этот трек"))
        self.assertEqual(intents.match_music("поставь песню летать следующим"), ("enqueue", "песню летать"))
        self.assertEqual(intents.match_music("добавь дуршлаг в очередь"), ("enqueue", "дуршлаг"))
        self.assertEqual(intents.match_music("поставь этот трек следующим в ЗГПД"), ("enqueue", "этот трек"))
        self.assertEqual(intents.match_music("поставь песню после текущей"), ("enqueue", "песню"))
        self.assertEqual(intents.match_music("поставь дуршлаг пожалуйста следующим"), ("enqueue", "дуршлаг"))
        self.assertEqual(intents.match_music("добавь пожалуйста дуршлаг в очередь"), ("enqueue", "дуршлаг"))

    def test_existing_actions_untouched(self):
        self.assertEqual(intents.match_music("дальше"), ("next", ""))
        self.assertEqual(intents.match_music("включи музыку"), ("wave", ""))
        self.assertEqual(intents.match_music("пауза"), ("pause", ""))
        self.assertEqual(intents.match_music("поставь музыку дальше"), ("next", ""))
        self.assertEqual(intents.match_music("включи следующую песню"), ("next", ""))


class EnqueueTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.music = Music(MusicCfg(), Path(self.temp.name))
        self.music._token = "tok"
        self.track = TrackInfo("42", "Трек", "Исполнитель", 200000, "")
        self.session = Session("list", "Плейлист", queue=[self.track], pos=0)
        self.music.sessions["speaker"] = self.session

    async def test_nothing_playing_is_honest(self):
        text = await self.music.enqueue("other", "песню летать")
        self.assertIn("ничего не играет", text)

    async def test_current_track_reference_requeues_it(self):
        text = await self.music.enqueue("speaker", "этот трек")
        self.assertEqual([t.id for t in self.session.queue], ["42", "42"])
        self.assertIn("Поставила", text)
        self.assertIn("Трек", text)

    async def test_feminine_current_reference_requeues_it(self):
        text = await self.music.enqueue("speaker", "текущую песню")
        self.assertEqual([t.id for t in self.session.queue], ["42", "42"])
        self.assertIn("Поставила", text)

    async def test_found_track_is_inserted_after_current(self):
        self.music._get = AsyncMock(return_value={
            "artists": [], "albums": [],
            "tracks": [{"id": "7", "title": "Новый", "artist_name": "Кто-то", "duration": 100}],
        })
        text = await self.music.enqueue("speaker", "песню новый")
        self.assertEqual([t.id for t in self.session.queue], ["42", "7"])
        self.assertIn("Новый", text)
        self.assertEqual(self.session.pos, 0)

    async def test_nothing_found_leaves_queue_untouched(self):
        self.music._get = AsyncMock(return_value={})
        text = await self.music.enqueue("speaker", "де еда")
        self.assertIn("Не нашла", text)
        self.assertEqual([t.id for t in self.session.queue], ["42"])

    async def test_bare_queue_phrase_asks_for_a_title(self):
        text = await self.music.enqueue("speaker", "музыку")
        self.assertIn("Назови трек", text)
        self.assertEqual([t.id for t in self.session.queue], ["42"])

    async def test_enqueued_track_is_the_next_one(self):
        self.music._get = AsyncMock(return_value={
            "artists": [], "albums": [],
            "tracks": [{"id": "7", "title": "Новый", "artist_name": "Кто-то", "duration": 100}],
        })
        await self.music.enqueue("speaker", "песню новый")
        track = await self.music.step("speaker", 1)
        self.assertIsNotNone(track)
        self.assertEqual(track.id, "7")

    async def test_enqueue_never_claims_playback(self):
        self.music._get = AsyncMock(return_value={
            "artists": [], "albums": [],
            "tracks": [{"id": "7", "title": "Новый", "artist_name": "Кто-то", "duration": 100}],
        })
        text = await self.music.enqueue("speaker", "песню новый")
        for word in ("играет", "включаю", "заиграл", "включила"):
            self.assertNotIn(word, text.lower())


class EnqueueUniproxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_uniproxy_returns_speech_and_no_directives(self):
        session = UniproxySession.__new__(UniproxySession)
        session.device_id = "speaker"
        music = AsyncMock()
        music.enabled = True
        music.enqueue = AsyncMock(return_value="Поставила «Новый» следующим.")
        session.svc = SimpleNamespace(music=music)
        speech, directives, _attempt = await session._music_command("req", "enqueue", "новый трек")
        self.assertEqual(directives, [])
        self.assertIn("Поставила", speech)
        music.enqueue.assert_awaited_once_with("speaker", "новый трек")

    async def test_uniproxy_failure_is_honest(self):
        session = UniproxySession.__new__(UniproxySession)
        session.device_id = "speaker"
        music = AsyncMock()
        music.enabled = True
        music.enqueue = AsyncMock(side_effect=RuntimeError("boom"))
        session.svc = SimpleNamespace(music=music)
        speech, directives, _attempt = await session._music_command("req", "enqueue", "новый трек")
        self.assertIn("Не получилось", speech)
        self.assertEqual(directives, [])