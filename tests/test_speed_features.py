"""Задержки и новые команды: прочитанные объявления, недосмотренное, тихая речь вне client_*."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from alice_server.assistant import Assistant
from alice_server.assistant_store import AssistantStore
from alice_server.config import Config
from alice_server.uniproxy import UniproxySession


class SpokenAlertsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AssistantStore(Path(self.tmp.name) / "assistant.sqlite3")

    def _announce(self, when):
        jid = self.store.add_job("speaker", "reminder", "позвонить маме", when - 5)
        self.store.fire_due(when, "Europe/Moscow", lambda j, n: j["label"])
        row = self.store.db.execute("SELECT token FROM outbox WHERE job_id=?", (jid,)).fetchone()
        self.store.spoken(row[0], when)

    def test_read_announcements_come_back(self):
        self._announce(time.time())
        rows = self.store.spoken_alerts("speaker")
        self.assertEqual(len(rows), 1)
        self.assertIn("позвонить", rows[0]["text"])

    def test_old_announcements_fall_out_of_window(self):
        self._announce(time.time() - 90000)
        self.assertEqual(self.store.spoken_alerts("speaker"), [])


class AssistantFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        emby = SimpleNamespace(
            account=SimpleNamespace(read_text=lambda: json.dumps({"user_id": "u"})),
            _request=AsyncMock(return_value={"Items": [
                {"Id": "1", "Name": "Начало", "Type": "Movie", "ProductionYear": 2010,
                 "UserData": {"PlaybackPositionTicks": 60 * 600_000_000}},
                {"Id": "2", "Name": "Другой", "Type": "Movie", "ProductionYear": 2012,
                 "UserData": {"PlaybackPositionTicks": 0}},
            ]}),
            execute=AsyncMock(return_value="Включаю."),
        )
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://x", execute=AsyncMock(return_value="Готово")),
                                   emby=emby)
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    async def test_missed_announcements_are_read_back(self):
        with patch.object(self.a.store, "spoken_alerts", lambda device=None, **kw: [{"text": "позвонить маме"}]):
            reply = await self.a.handle("s", "что ты недавно объявляла")
        self.assertIn("позвонить", reply.text)

    async def test_unwatched_list_and_choice(self):
        reply = await self.a.handle("s", "что я не досмотрел")
        self.assertIn("Начало", reply.text)
        self.assertEqual(self.a.store.context("s").get("pending"), "media_choice")
        reply = await self.a.handle("s", "один")
        self.svc.emby.execute.assert_awaited_once()
        self.assertIn("Включаю", reply.text)


class QuietSpeechTests(unittest.IsolatedAsyncioTestCase):
    async def test_quiet_speech_transcribed_even_on_server_close(self):
        req = SimpleNamespace(
            ref="r", request_id="q", stream_id=1, partial_no=0, sequence_number=0,
            spotter_validation=False, finalized=False, wake_ack=False,
            detector=SimpleNamespace(speech_started=False, duration_ms=0,
                                    has_speech=lambda: True, speech_only=lambda pcm: pcm),
            decoder=SimpleNamespace(pcm=np.zeros(16000, dtype=np.int16).tobytes()))
        session = UniproxySession.__new__(UniproxySession)
        session.device_id = "s"
        session._voice = {1: req}
        session._current = None
        session._empty_streak = 0
        session._last_female = False
        session.send_json = AsyncMock()
        session._answer = AsyncMock()
        session._speak_sentences = AsyncMock()
        session.svc = SimpleNamespace(
            assistant=SimpleNamespace(conversational=lambda d: False, conversation_silence=Mock(),
                                      store=SimpleNamespace(setting=lambda *a: False)),
            recognizer=SimpleNamespace(transcribe=AsyncMock(return_value="привет")))
        await session._process_voice(req, "vad")
        session._answer.assert_awaited_once()
        self.assertEqual(session._answer.await_args.args[3].lower(), "привет")