"""Пауза облачного ASR переживает рестарт моста: состояние живёт в файле data-каталога."""
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from alice_server.asr import Recognizer
from alice_server.config import AsrCfg


def _exc429():
    exc = Exception("429 от облака")
    exc.response = SimpleNamespace(status_code=429)
    return exc


class CloudCooldownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = AsrCfg(engine="openai")

    def test_cooldown_survives_restart(self):
        first = Recognizer(self.cfg, state_dir=self.tmp.name)
        first._note_cloud_failure(_exc429())
        self.assertEqual(first._cloud_429s, 1)
        second = Recognizer(self.cfg, state_dir=self.tmp.name)
        self.assertGreater(second._cloud_down_until, 0.0)
        self.assertEqual(second._cloud_429s, 1)

    def test_expired_state_is_ignored(self):
        with open(os.path.join(self.tmp.name, "asr_cloud.json"), "w", encoding="utf-8") as f:
            json.dump({"until": time.time() - 10, "n429": 3, "nslow": 0}, f)
        third = Recognizer(self.cfg, state_dir=self.tmp.name)
        self.assertEqual(third._cloud_down_until, 0.0)
        self.assertEqual(third._cloud_429s, 0)

    def test_broken_state_file_does_not_break_startup(self):
        with open(os.path.join(self.tmp.name, "asr_cloud.json"), "w", encoding="utf-8") as f:
            f.write("{не json")
        fourth = Recognizer(self.cfg, state_dir=self.tmp.name)
        self.assertEqual(fourth._cloud_down_until, 0.0)

    def test_without_state_dir_nothing_is_written(self):
        fifth = Recognizer(self.cfg)
        fifth._note_cloud_failure(_exc429())
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "asr_cloud.json")))


if __name__ == "__main__":
    unittest.main()