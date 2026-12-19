"""Synthetic speech input through UniproxySession._answer with mocked adapters."""
import unittest
from tests import test_voice_intent as fixture


class Spoken(unittest.IsolatedAsyncioTestCase):
    tv_session = fixture.VoiceIntentTests.tv_session
    request = fixture.VoiceIntentTests.request
    say = fixture.VoiceIntentTests.say

    async def asyncSetUp(self):
        await fixture.VoiceIntentTests.asyncSetUp(self)
        self.directives = []
        speak = self.session._speak_sentences

        async def collect(ref, request_id, seq, it, directives, *args, **kwargs):
            self.directives.extend(directives or [])
            return await speak(ref, request_id, seq, it, directives, *args, **kwargs)

        self.session._speak_sentences = collect

    async def volume(self, phrase, name=None, level=None):
        self.directives.clear()
        self.model.clear()
        self.session._music_command.reset_mock()
        self.f.emby.execute.reset_mock()
        self.session.svc.vacuum.execute.reset_mock()
        answer = await self.say(phrase)
        payload = {} if level is None else {"new_level": level, "new_percent_level": level * 10}
        expected = [] if name is None else [{"type": "client_action", "name": name, "payload": payload}]
        self.assertEqual(self.directives, expected)
        self.assertEqual(self.model, [])
        self.session._music_command.assert_not_awaited()
        self.f.emby.execute.assert_not_awaited()
        self.session.svc.vacuum.execute.assert_not_awaited()
        self.assertEqual(self.f.a.store.jobs("speaker", ("timer", "reminder")), [])
        if name is None:
            self.assertTrue(answer.strip())

    async def test_questions_negation_and_ambiguous_values_do_not_change_volume(self):
        for phrase in ("Не меняй громкость на пять", "Пожалуйста, не ставь громкость на 7",
                       "Не надо менять громкость на три", "Какая сейчас громкость, 5 или 6?",
                       "Скажи, громкость сейчас на пять?", "Как поставить громкость на пять?",
                       "Что будет, если поставить громкость на 10?", "Громкость 5 или 6", "Громкость 5?",
                       "Поставь громкость на минус пять", "Громкость -5", "Громкость 11",
                       "Громкость 5 процентов", "Поставь громкость на 105 процентов"):
            with self.subTest(phrase=phrase):
                await self.volume(phrase)

    async def test_absolute_levels_and_percentages(self):
        for phrase, level in (("Сделай громкость на пять", 5), ("Громкость на ноль", 0),
                              ("Поставь громкость на максимум", 10), ("Уровень громкости 7", 7),
                              ("Громкость на полную", 10), ("Громкость 10 процентов", 1), ("Громкость 10%", 1),
                              ("Громкость 40 процентов", 4), ("Громкость сто процентов", 10),
                              ("Поставь громкость на шестьдесят процентов", 6)):
            with self.subTest(phrase=phrase):
                await self.volume(phrase, "sound_set_level", level)

    async def test_relative_volume_with_conversational_fillers(self):
        for phrase, name in (("Можно чуть потише?", "sound_quiter"),
                             ("Сделай, пожалуйста, чуть погромче", "sound_louder"),
                             ("Убавь немного громкость", "sound_quiter"),
                             ("Можно сделать потише?", "sound_quiter"),
                             ("Прибавь звук", "sound_louder")):
            with self.subTest(phrase=phrase):
                await self.volume(phrase, name)

    async def test_literal_note_and_reminder_are_preserved(self):
        await self.say("Запиши заметку громкость 5")
        await self.say("Напомни через пять минут проверить громкость")
        self.assertEqual(self.f.a.store.items("speaker", "note")[0]["title"], "громкость 5")
        self.assertEqual(len(self.f.a.store.jobs("speaker", ("reminder",))), 1)
        self.assertEqual(self.directives, [])
        self.assertEqual(self.model, [])
