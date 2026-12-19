"""Правило позиции wake-word: обращение к колонке, а не фоновая речь/телевизор."""
import os
import unittest

os.environ["WAKE_WORDS"] = "говно,гавно,гoвно"

import wake_listener


class WakePositionTests(unittest.TestCase):
    def test_latin_wake_words_are_normalized(self):
        self.assertIn("говно", wake_listener.WAKE_WORDS)
        self.assertEqual(wake_listener.fix_hypothesis("гoвно"), "говно")

    def test_wake_word_must_be_first_or_after_interjection(self):
        self.assertEqual(wake_listener.control_for("говно"), "listen")
        self.assertEqual(wake_listener.control_for("эй говно"), "listen")
        self.assertEqual(wake_listener.control_for("говно поставь таймер"), "listen")
        self.assertIsNone(wake_listener.control_for("давно говно"))
        self.assertIsNone(wake_listener.control_for("плетей говно"))
        self.assertIsNone(wake_listener.control_for("и кирпича формы говно"))

    def test_stop_phrases_work_anywhere(self):
        self.assertEqual(wake_listener.control_for("заткнись"), "cancel")
        self.assertEqual(wake_listener.control_for("ну заткнись"), "cancel")


if __name__ == "__main__":
    unittest.main()

class WakeEnvGuardTests(unittest.TestCase):
    def test_safe_int_fallback_and_clamp(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {"WAKE_PORT": "abc"}):
            self.assertEqual(wake_listener._safe_int("WAKE_PORT", 5999, 1, 65535), 5999)
        with patch.dict(os.environ, {"WAKE_PORT": "99999"}):
            self.assertEqual(wake_listener._safe_int("WAKE_PORT", 5999, 1, 65535), 65535)
        with patch.dict(os.environ, {"MAX_WAKE_WORDS": ""}):
            self.assertEqual(wake_listener._safe_int("MAX_WAKE_WORDS", 5, 0, 1000), 5)

    def test_cancel_token_with_punctuation_anywhere(self):
        self.assertEqual(wake_listener.control_for("ну заткнись!"), "cancel")
        self.assertEqual(wake_listener.control_for("заткнись, пожалуйста"), "cancel")

class WakeWiringTests(unittest.TestCase):
    def test_flush_path_processes_hypothesis(self):
        from pathlib import Path

        src = Path(wake_listener.__file__).read_text(encoding="utf-8")
        self.assertIn("await process(text)", src)
        self.assertEqual(src.count("create_task(_run_cancel())"), 1)
        self.assertNotIn("to_thread(send_cancel, dev))", src)
