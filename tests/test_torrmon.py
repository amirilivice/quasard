import unittest
from alice_server.torrmon import parse


class StationTests(unittest.TestCase):
    def test_six_shortcuts(self):
        for text, intent, term in [
            ("Скачай последний сезон Клиники", "latest", "Клиника"),
            ("Найди этот фильм в хорошем качестве", "better", ""),
            ("Что сегодня вышло из моих сериалов?", "today", ""),
            ("Включи то, что только что скачалось", "last", ""),
            ("Поменяй озвучку на LostFilm", "audio", "lostfilm"),
            ("Выключи телевизор после этой серии", "after", ""),
        ]:
            with self.subTest(text=text):
                self.assertEqual(parse(text), (intent, term))

    def test_ordinary_commands_are_not_hijacked(self):
        for text in ("Включи телевизор", "Запиши заметку поменяй озвучку на LostFilm", "Что сегодня вышло", "Скачай"):
            self.assertIsNone(parse(text))

