"""A one-word answer must resolve the action just offered, never start a fresh search."""
import time
import unittest
from unittest.mock import AsyncMock
from tests import test_pause_ambiguity as fixture


class FollowupTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, action):
        self.s,self.tv,_ = fixture.PauseAmbiguityTests().make()
        self.s._music_command = AsyncMock(return_value=("Принято",[],None))
        self.s._last_female = False
        self.s.cfg.llm = type("Llm", (), {"listen_after_question": False})()
        self.chat = []
        async def speak(device,text,**kwargs):
            self.chat.append(text)
            yield "Разговор"
        self.s.svc.dialog = type("Chat", (), {"stream": staticmethod(speak)})()
        await self.s._answer("one","1",1,"пауза" if action=="pause" else "продолжи")
        self.s._music_command.assert_not_awaited()
        self.tv.execute.assert_not_awaited()
        self.assertIn("музыку или телевизор", self.s.spoken[0])

    async def test_music_answer_resolves_the_original_action(self):
        for action in ("pause","resume"):
            for answer in ("Музыку", "На колонке", "Не телевизор, а музыку", "Первый вариант"):
                with self.subTest(action=action,answer=answer):
                    await self.start(action)
                    await self.s._answer("two","2",2,answer)
                    self.s._music_command.assert_awaited_once_with("2",action,"")
                    self.tv.execute.assert_not_awaited()
                    self.assertFalse(self.chat)
                    self.assertIsNone(self.s._player_offer)

    async def test_video_answer_sends_exactly_one_control(self):
        for action in ("pause","resume"):
            for answer in ("Телевизор", "На телевизоре, пожалуйста", "Не музыку, а фильм", "Второй вариант"):
                with self.subTest(action=action,answer=answer):
                    await self.start(action)
                    await self.s._answer("two","2",2,answer)
                    self.tv.execute.assert_awaited_once()
                    self.assertEqual(self.tv.execute.await_args.args[0].action,action)
                    self.s._music_command.assert_not_awaited()
                    self.assertFalse(self.chat)
                    self.assertIsNone(self.s._player_offer)

    async def test_resume_question_and_cancellation(self):
        await self.start("resume")
        self.assertIn("продолжить",self.s.spoken[0])
        await self.s._answer("two","2",2,"Ни то ни другое")
        self.assertFalse(self.chat)
        self.tv.execute.assert_not_awaited()
        self.s._music_command.assert_not_awaited()
        self.assertIsNone(self.s._player_offer)

    async def test_other_question_consumes_offer_and_does_not_change_players(self):
        await self.start("pause")
        await self.s._answer("two","2",2,"Который час?")
        await self.s._answer("three","3",3,"Я про телевизор")
        self.tv.execute.assert_not_awaited()
        self.s._music_command.assert_not_awaited()
        self.assertIsNone(getattr(self.s,"_player_offer",None))

    async def test_no_old_or_cross_session_choice(self):
        for session,deadline in (("other",time.monotonic()+60),("sess",time.monotonic()-1)):
            await self.start("pause")
            self.s._player_offer=(session,deadline,"pause")
            await self.s._answer("two","2",2,"Я про музыку")
            self.tv.execute.assert_not_awaited()
            self.s._music_command.assert_not_awaited()
            self.assertIsNone(self.s._player_offer)
