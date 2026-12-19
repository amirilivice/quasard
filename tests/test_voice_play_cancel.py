"""An explicit cancellation at the end of a playback request overrides the action."""
import unittest

from alice_server.voice_intent import VoiceIntent, interpret_voice


class VoicePlaybackCancellationTests(unittest.TestCase):
    def test_explicit_cancellation_wins_over_playback(self):
        for phrase in (
            "Включи Клинику 11 сезон 9 серию, но пока не надо включать",
            "Включи Клинику 11 сезон 9 серию, включать пока не надо",
            "Хочу посмотреть Клинику 11 сезон 9 серию, но запускать не нужно",
            "Я бы хотела послушать песню Форсаж, но пока не надо включать",
            "Оформить просмотр фильма Форсаж, но не стоит запускать.",
            "Не могла бы ты запустить фильм Форсаж, но включать не надо?",
            "Запусти музыку запускать пока не нужно",
            "Поставь фильм Форсаж, но сейчас не надо запускать",
            "Музыку включи, но НЕ НАДО включать!",
            "Хочу послушать музыку, но включать не надо, пожалуйста",
        ):
            with self.subTest(phrase=phrase):
                intent = interpret_voice(phrase)
                self.assertTrue(intent.declined, intent)
                self.assertEqual(intent, VoiceIntent(phrase, declined=True))

    def test_playback_without_cancellation_and_previous_guards(self):
        self.assertEqual(interpret_voice("Хочу посмотреть Форсаж"), VoiceIntent("включи видео Форсаж"))
        self.assertEqual(interpret_voice("музыку включи"), VoiceIntent("включи музыку"))
        self.assertTrue(interpret_voice("Включи Форсаж, но не сейчас").declined)
        self.assertTrue(interpret_voice("Хочу посмотреть Форсаж, потом запусти пылесос").multiple_actions)

    def test_content_and_lookup_are_not_playback(self):
        for phrase in (
            "запиши заметку, что телевизор включать не надо",
            "поставь напоминание на завтра, что фильм запускать не нужно",
            "найди в Emby 9 серию 11 сезона Клиники, но запускать не надо",
            "включи фильм «Не надо включать»",
            "включи фильм Не надо включать свет",
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(interpret_voice(phrase), VoiceIntent(phrase))
        self.assertEqual(interpret_voice("хочу, чтобы ты записала в заметки телевизор включать не надо"),
                         VoiceIntent("запиши в заметки телевизор включать не надо"))
