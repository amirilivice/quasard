"""Патчер с сохранением окончаний: CRLF не сносится в LF и наоборот."""
import importlib.util
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _load():
    spec = importlib.util.spec_from_file_location(
        "replace_preserve_eol", TOOLS / "replace_preserve_eol.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PreserveEolTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_crlf_preserved(self):
        out, n = self.mod.replace_in_text("a\r\nb\r\n", "b", "c")
        self.assertEqual(n, 1)
        self.assertEqual(out, "a\r\nc\r\n")

    def test_lf_preserved(self):
        out, n = self.mod.replace_in_text("a\nb\n", "b", "c")
        self.assertEqual(n, 1)
        self.assertEqual(out, "a\nc\n")

    def test_mixed_majority_crlf_wins(self):
        out, _n = self.mod.replace_in_text("a\r\nb\r\nc\n", "b", "x")
        self.assertNotIn("\n", out.replace("\r\n", ""))

    def test_not_exactly_once_raises(self):
        with self.assertRaises(ValueError):
            self.mod.replace_in_text("a\na\n", "a", "b")
        with self.assertRaises(ValueError):
            self.mod.replace_in_text("a\nb\n", "zzz", "b")


if __name__ == "__main__":
    unittest.main()
