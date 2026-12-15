"""Обрезка по возрасту для traffic-логов и TTS-кэша (только tmp-файлы)."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from alice_server.uniproxy import _prune_traffic
from alice_server.tts import _prune_tts_cache


class LogPruneTests(unittest.TestCase):
    def _mk(self, root, name, age_days):
        p = root / name
        p.write_text("x")
        ts = time.time() - age_days * 86400
        os.utime(p, (ts, ts))
        return p

    def test_traffic_prunes_old_jsonl_keeps_fresh_and_other(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = self._mk(root, "20260101_dev.jsonl", 31)
            fresh = self._mk(root, "20261215_dev.jsonl", 1)
            other = self._mk(root, "notes.txt", 40)
            removed = _prune_traffic(root)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(other.exists())

    def test_tts_cache_prunes_old_npz_keeps_fresh(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = self._mk(root, "old.npz", 31)
            fresh = self._mk(root, "fresh.npz", 2)
            removed = _prune_tts_cache(root)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())


if __name__ == "__main__":
    unittest.main()
