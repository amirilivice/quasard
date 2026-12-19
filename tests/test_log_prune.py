"""Обрезка по возрасту для traffic-логов и TTS-кэша (только tmp-файлы)."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from alice_server.uniproxy import _prune_traffic, _traffic_day, _traffic_path
from alice_server.tts import _cache_prune_due, _prune_tts_cache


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

class TrafficDayLogic(unittest.TestCase):
    def test_day_boundary_in_server_local_time(self):
        import datetime as _dt

        before = _dt.datetime(2026, 12, 15, 20, 30, tzinfo=_dt.timezone.utc).timestamp()
        after = _dt.datetime(2026, 12, 15, 21, 30, tzinfo=_dt.timezone.utc).timestamp()
        self.assertEqual(_traffic_day(before), time.strftime('%Y%m%d', time.localtime(before)))
        self.assertNotEqual(_traffic_day(before), _traffic_day(after))

    def test_traffic_path_uses_day_and_device(self):
        import datetime as _dt

        ts = _dt.datetime(2026, 12, 15, 10, 0, tzinfo=_dt.timezone.utc).timestamp()
        p = _traffic_path(Path("/tmp/x"), "DEV1", ts)
        self.assertEqual(p.name, _traffic_day(ts) + "_DEV1.jsonl")

class CachePruneDueTests(unittest.TestCase):
    def test_due_every_100_writes(self):
        self.assertTrue(_cache_prune_due(100))
        self.assertTrue(_cache_prune_due(200))

    def test_not_due_otherwise(self):
        self.assertFalse(_cache_prune_due(0))
        self.assertFalse(_cache_prune_due(1))
        self.assertFalse(_cache_prune_due(99))
        self.assertFalse(_cache_prune_due(101))

