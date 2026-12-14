"""Separate combinations held out from the candidate test matrix."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo
from tests import test_voice_intent as voice


class Holdout(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.VoiceIntentTests()
        await self.fx.asyncSetUp()
        self.addCleanup(self.fx.f.tmp.cleanup)
        self.addAsyncCleanup(self.fx.f.a.close)

    async def test_unseen_pause(self):
        music = self.fx.session._music_command
        for phrase in ("А ты можешь поставить музыку на паузу, пожалуйста?",
                       "Поставь мне, пожалуйста, на паузу музыку.",
                       "Слушай, не могла бы ты нам поставить на паузу музыку?"):
            with self.subTest(phrase=phrase):
                music.reset_mock()
                await self.fx.say(phrase)
                music.assert_awaited_once_with("req", "pause", "")
                self.fx.f.emby.execute.assert_not_awaited()

    async def test_unseen_alarm(self):
        await self.fx.say("Будильник на 08:15 установи.")
        jobs = self.fx.f.a.store.jobs("speaker", ("alarm",))
        self.assertEqual(len(jobs),1)
        self.assertEqual(jobs[0]["label"],"Пора вставать")
        local = datetime.fromtimestamp(jobs[0]["due"], ZoneInfo("Europe/Moscow"))
        self.assertEqual((local.hour,local.minute),(8,15))

    async def test_unseen_room(self):
        await self.fx.say("Слушай, ты не могла бы мне, пожалуйста, убрать спальню?")
        vacuum = self.fx.session.svc.vacuum.execute
        vacuum.assert_awaited_once()
        self.assertEqual(vacuum.await_args.args[0].room,"спальня")
        self.fx.session._music_command.assert_not_awaited()
        self.fx.f.emby.execute.assert_not_awaited()

    async def test_unseen_no_device_action(self):
        for phrase in ("Ты можешь поставить музыку на паузу без интернета?",
                       "А можешь не запускать пылесос?",
                       "Слушай, «поставь музыку на паузу» — это просьба?",
                       "Слушай, как выключить телевизор?"):
            with self.subTest(phrase=phrase):
                await self.fx.say(phrase)
                self.fx.session._music_command.assert_not_awaited()
                self.fx.session.svc.vacuum.execute.assert_not_awaited()
                self.fx.f.emby.execute.assert_not_awaited()
                self.fx.f.emby._request.assert_not_awaited()
                self.assertEqual(self.fx.f.a.store.jobs("speaker"), [])
