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