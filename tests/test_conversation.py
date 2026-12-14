import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import wake_listener
from alice_server.uniproxy import UniproxySession


class SpeakerStateTests(unittest.TestCase):
    """Состояние «колонка говорит» — общий файл для uniproxy (пишет) и wake (читает)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.obj = SimpleNamespace(cfg=SimpleNamespace(data_path=Path(self.tmp.name)))
        self.path = Path(self.tmp.name) / "speaker_state.json"

    def state(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_speaker_busy_writes_state_file(self):
        UniproxySession._speaker_busy(self.obj, time.time() + 10, "tts")
        state = self.state()
        self.assertEqual(state["reason"], "tts")
        self.assertGreater(state["until"], time.time())

    def test_music_does_not_overwrite_active_tts(self):
        UniproxySession._speaker_busy(self.obj, time.time() + 10, "tts")
        UniproxySession._speaker_busy(self.obj, time.time() + 20, "music")
        self.assertEqual(self.state()["reason"], "tts")

    def test_music_takes_over_after_tts_expires(self):
        UniproxySession._speaker_busy(self.obj, time.time() - 1, "tts")
        UniproxySession._speaker_busy(self.obj, time.time() + 20, "music")
        self.assertEqual(self.state()["reason"], "music")

    def test_missing_file_or_broken_content_is_not_a_crash(self):
        UniproxySession._speaker_busy(self.obj, time.time() + 5, "tts")
        self.path.write_text("не json", encoding="utf-8")
        UniproxySession._speaker_busy(self.obj, time.time() + 5, "tts")  # перезапись без падения
        self.assertEqual(self.state()["reason"], "tts")


class WakeGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "speaker_state.json"
        self._patch("SPEAKER_STATE", str(self.state_path))

    def _patch(self, name, value):
        original = getattr(wake_listener, name)
        setattr(wake_listener, name, value)
        self.addCleanup(setattr, wake_listener, name, original)

    def test_latin_in_hypothesis_is_fixed_before_matching(self):
        self.assertEqual(wake_listener.fix_hypothesis("гoвно"), "говно")
        self.assertEqual(wake_listener.fix_hypothesis("говно"), "говно")
        self.assertEqual(wake_listener.fix_hypothesis("новость"), "новость")

    def test_long_hypothesis_is_background_speech_not_activation(self):
        self._patch("MAX_WAKE_WORDS", 5)
        self.assertTrue(wake_listener.wake_allowed("говно"))
        self.assertTrue(wake_listener.wake_allowed("говно поставь музыку"))
        self.assertFalse(wake_listener.wake_allowed("говно а теперь убери кухню и коридор и напомни"))

    def test_speaker_state_blocks_activation_while_column_talks(self):
        UniproxySession._speaker_busy(SimpleNamespace(cfg=SimpleNamespace(data_path=Path(self.tmp.name))),
                                      time.time() + 10, "tts")
        self.assertTrue(wake_listener.speaker_active())
        self.state_path.write_text(json.dumps({"until": time.time() - 1, "reason": "tts"}), encoding="utf-8")
        self.assertFalse(wake_listener.speaker_active())

    def test_missing_or_broken_state_means_speaker_is_free(self):
        self.assertFalse(wake_listener.speaker_active())  # файла нет
        self.state_path.write_text("{", encoding="utf-8")
        self.assertFalse(wake_listener.speaker_active())

    def test_control_prefers_cancel_over_wake_and_ignores_noise(self):
        self._patch("WAKE_WORDS", ["говно", "гавно"])
        self.assertEqual(wake_listener.control_for("заткнись"), "cancel")
        self.assertEqual(wake_listener.control_for("эй говно"), "listen")
        self.assertEqual(wake_listener.control_for("заткнись и гавно"), "cancel")
        self.assertIsNone(wake_listener.control_for("какая погода"))