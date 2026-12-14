"""Spoken requests go through the public interpreter and the mocked voice session."""
import time
import unittest
from unittest.mock import AsyncMock

from alice_server.voice_intent import VoiceIntent, interpret_voice
from tests import test_voice_intent as voice


class SpokenForms(unittest.TestCase):
    def test_request_word_order(self):
        for phrase, target in (
            ("Ты можешь мне включить фильм Форсаж?", "включи фильм Форсаж?"),
            ("А можешь нам поставить таймер на десять минут?", "поставь таймер на десять минут?"),
            ("Слушай, покажи список покупок", "список покупок"),
            ("Ты не могла бы мне, пожалуйста, убрать кухню?", "убери кухню?"),
            ("Поставь, пожалуйста, мне таймер на полчаса", "поставь таймер на полчаса"),
            ("Выключи, пожалуйста, телевизор", "выключи телевизор"),
            ("Включи мне, пожалуйста, фильм Форсаж", "включи фильм Форсаж"),
            ("Таймер на пятнадцать минут поставь", "поставь таймер на пятнадцать минут"),
            ("Будильник на семь утра, пожалуйста, установи", "установи будильник на семь утра"),
            ("А ты можешь записать в заметки Слушай, поставь музыку на паузу",
             "запиши в заметки Слушай, поставь музыку на паузу"),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(interpret_voice(phrase), VoiceIntent(target))

    def test_questions_negation_quotes_and_literals(self):
        for phrase in (
            "А ты можешь объяснить, как поставить музыку на паузу?",
            "Ты можешь включить телевизор без пульта?",
            "Ты можешь включить телевизор в принципе?",
            "Ты можешь включить телевизор по расписанию?",
            "А ты можешь включить телевизор и выключить свет?",
            "Слушай, включи музыку — это команда?",
            "Ты можешь включить телевизор, если он отключён от сети?",
            "Слушай, как поставить таймер на пять минут?",
            "Слушай, «поставь музыку на паузу» — это команда?",
            "А можешь не включать музыку?",
            "Мне включить телевизор?",
            "Слушай, я сам включу музыку",
            "Таймер на пять минут не поставь",
            "запиши заметку: Слушай, поставь, пожалуйста, будильник",
            "поставь музыку «На паузу»",
            "поставь песню На паузу",
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(interpret_voice(phrase), VoiceIntent(phrase))
        self.assertTrue(interpret_voice("А можешь включить Форсаж, но не сейчас").declined)


class SpokenVoiceEntry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.VoiceIntentTests()
        await self.fx.asyncSetUp()
        self.addCleanup(self.fx.f.tmp.cleanup)
        self.addAsyncCleanup(self.fx.f.a.close)

    async def test_only_music_pause(self):
        music = self.fx.session._music_command
        for phrase in ("Поставь музыку на паузу", "Можешь поставить музыку на паузу?",
                       "Слушай, поставь на паузу музыку", "Музыку поставь на паузу",
                       "Ты можешь мне поставить, пожалуйста, музыку на паузу?"):
            with self.subTest(phrase=phrase):
                music.reset_mock()
                self.fx.model.clear()
                self.fx.f.emby.execute.reset_mock()
                self.fx.f.emby._request.reset_mock()
                await self.fx.say(phrase)
                music.assert_awaited_once_with("req", "pause", "")
                self.fx.f.emby.execute.assert_not_awaited()
                self.fx.f.emby._request.assert_not_awaited()
                self.assertEqual(self.fx.model, [])

    async def test_one_timer_exact_duration_and_label(self):
        start = time.time()
        await self.fx.say("А ты не могла бы мне поставить таймер чай на восемь минут?")
        jobs = self.fx.f.a.store.jobs("speaker", ("timer",))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["label"], "чай")
        self.assertLessEqual(start + 480, jobs[0]["due"])
        self.assertLessEqual(jobs[0]["due"], time.time() + 480)
        self.fx.session._music_command.assert_not_awaited()
        self.assertEqual(self.fx.model, [])

    async def test_timer_does_not_save_the_verb_as_a_label(self):
        await self.fx.say("Таймер на семь минут поставь")
        jobs = self.fx.f.a.store.jobs("speaker", ("timer",))
        self.assertEqual([j["label"] for j in jobs], ["таймер"])

    async def test_explicit_tv_and_room_are_preserved(self):
        off = self.fx.f.emby.tv.power_off = AsyncMock(return_value=True)
        await self.fx.say("Слушай, выключи телевизор")
        off.assert_awaited_once()
        await self.fx.say("Ты не могла бы нам убрать кухню?")
        vacuum = self.fx.session.svc.vacuum.execute
        vacuum.assert_awaited_once()
        self.assertEqual(vacuum.await_args.args[0].room, "кухня")
        off.assert_awaited_once()
        self.fx.session._music_command.assert_not_awaited()
        self.assertEqual(self.fx.model, [])
