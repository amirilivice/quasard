"""Synthetic final ASR, real voice routing. Verify device effects, not text echoes."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tests import test_voice_intent as fixture


class FinalTranscriptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = fixture.VoiceIntentTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.s = self.fx.session
        self.s.send_json = AsyncMock()
        self.s.svc.recognizer = SimpleNamespace(transcribe=AsyncMock())
        self.actions = []
        speak = self.s._speak_sentences
        async def collect(ref, request_id, seq, it, directives, *args, **kwargs):
            self.actions.extend(directives)
            return await speak(ref, request_id, seq, it, directives, *args, **kwargs)
        self.s._speak_sentences = collect
        self.sequence = 0

    async def transcript(self, text):
        self.sequence += 1
        self.s.spoken.clear()
        self.actions.clear()
        self.s.svc.recognizer.transcribe.return_value = text
        req = SimpleNamespace(ref=str(self.sequence), request_id="q"+str(self.sequence),
                stream_id=1, partial_no=0, sequence_number=self.sequence, spotter_validation=False, wake_ack=False,
                detector=SimpleNamespace(speech_started=True, speech_only=lambda pcm: pcm, duration_ms=1300),
                decoder=SimpleNamespace(pcm=bytes(41600)))
        await self.s._process_voice(req)
        self.assertEqual(self.s.svc.recognizer.transcribe.await_count,self.sequence)
        return self.fx.f.said()

    def timers(self):
        return self.fx.f.a.store.jobs("speaker",("timer",))

    async def test_unpunctuated_interruption_and_repair(self):
        await self.transcript("алиса поставь таймер на три минуты ой нет лучше на семь")
        self.assertEqual(len(self.timers()),1)
        self.assertAlmostEqual(self.timers()[0]["due"]-time.time(),420,delta=2)
        await self.transcript("таймер на пять минут нет на секундочку я передумала")
        self.assertEqual(len(self.timers()),1)
        self.assertEqual(self.fx.model,[])

    async def test_incomplete_correction_then_explicit_reply(self):
        self.assertIn("время",await self.transcript("таймер на пять минут нет на"))
        self.assertEqual(self.timers(),[])
        await self.transcript("на две минуты пожалуйста")
        self.assertEqual(len(self.timers()),1)
        self.assertAlmostEqual(self.timers()[0]["due"]-time.time(),120,delta=2)
        self.assertEqual(self.fx.model,[])

    async def test_timer_offer_does_not_bind_after_context_switch(self):
        for sid, until in (("elsewhere",time.monotonic()+60),(self.s.session_id,time.monotonic()-1)):
            self.s._timer_offer=(sid,until)
            await self.transcript("на две минуты")
            self.assertEqual(self.timers(),[])
            self.assertIsNone(self.s._timer_offer)

    async def test_ask_about_a_timer_is_not_a_request_to_create_one(self):
        for t in ("Как поставить таймер на две минуты?", "Ты уже поставила таймер на две минуты?"):
            with self.subTest(t=t):
                await self.transcript(t)
                self.assertEqual(self.timers(),[])
                self.assertEqual(self.actions,[])
                self.s._music_command.assert_not_awaited()

    async def test_pause_then_title_choice(self):
        await self.transcript("слушай алиса ты не могла бы мне поставить музыку на паузу")
        self.s._music_command.assert_awaited_once_with("q1","pause","")
        self.s._music_command.reset_mock()
        self.s.svc.music.has_exact_catalog_title.return_value = True
        self.assertIn("или музыку",await self.transcript("Алиса включи Форсаж"))
        self.fx.f.emby.execute.assert_not_awaited()
        self.s._music_command.assert_not_awaited()
        await self.transcript("нет я имела в виду песню")
        self.s._music_command.assert_awaited_once_with("q3","search","форсаж")
        self.fx.f.emby.execute.assert_not_awaited()
        self.assertEqual(self.fx.model,[])

    async def test_do_not_turn_a_retracted_request_into_playback(self):
        for text in ("Включи Форсаж нет передумал", "Хочу послушать музыку отбой",
                     "Поставь песню Форсаж ой нет не надо", "Алиса включи музыку нет не надо",
                     "Включи Форсаж я передумала", "Таймер на пять минут не ставь"):
            with self.subTest(phrase=text):
                self.s._music_command.reset_mock()
                self.fx.f.emby.execute.reset_mock()
                reply=await self.transcript(text)
                self.s._music_command.assert_not_awaited()
                self.fx.f.emby.execute.assert_not_awaited()
                self.assertIn("ничего не меняю",reply)
                self.assertEqual(self.timers(),[])
        self.assertEqual(self.fx.played,[])
        self.assertEqual(self.fx.model,[])

    async def test_volume_on_speaker_even_with_active_video(self):
        self.fx.f.emby.active_for = Mock(return_value=True)
        self.fx.f.emby.execute = AsyncMock(return_value="Команда на телевизор")
        await self.transcript("алиса сделай громкость на колонке десять процентов")
        self.assertEqual([a["payload"]["new_percent_level"] for a in self.actions],[10])
        for text in ("Громкость -5", "Громкость 5?", "Громкость на телевизоре не меняй",
                     "Не меняй громкость на пять", "Как поставить громкость на пять?"):
            with self.subTest(text=text):
                self.fx.f.emby.execute.reset_mock()
                await self.transcript(text)
                self.assertEqual(self.actions,[])
                self.fx.f.emby.execute.assert_not_awaited()
                self.s._music_command.assert_not_awaited()
        await self.transcript("Сделай громкость 40 процентов на телевизоре")
        self.assertEqual(self.fx.f.emby.execute.await_args.args[0].action,"volume")
        self.assertEqual(self.fx.f.emby.execute.await_args.args[0].value,40)
        self.assertEqual(self.actions,[])

    async def test_schedule_question_reads_live_list_not_chat(self):
        await self.transcript("Поставь таймер паста на восемь минут")
        await self.transcript("Напомни через семь минут проверить фильтр")
        before = self.fx.f.a.store.jobs("speaker")
        self.assertEqual(len(before),2)
        for text, wanted, other in (
            ("Какие у меня сейчас таймеры?", "паста", "фильтр"),
            ("А что у меня с напоминаниями?", "фильтр", "паста"),
            ("Есть ли у меня активные таймеры?", "паста", "фильтр"),
            ("Какие сейчас у меня напоминания?", "фильтр", "паста"),
            ("Покажи мои активные таймеры", "паста", "фильтр"),
        ):
            with self.subTest(text=text):
                answer = await self.transcript(text)
                self.assertIn(wanted,answer)
                self.assertNotIn(other,answer)
                self.assertEqual(self.fx.f.a.store.jobs("speaker"), before)
        self.s._music_command.assert_not_awaited()
        self.assertEqual(self.fx.model,[])

    async def test_quoted_and_dictated_withdrawals_survive(self):
        await self.transcript("Запиши заметку таймер на пять минут нет не надо")
        self.assertIn("нет не надо", self.fx.f.a.store.items("speaker","note")[0]["title"])
        self.assertEqual(self.timers(), [])
        await self.transcript("Поставь песню Отбой")
        self.s._music_command.assert_awaited_once_with("q2","search","отбой")
        self.s._music_command.reset_mock()
        await self.transcript("Включи песню «Я передумала»")
        self.s._music_command.assert_awaited_once_with("q3","search","я передумала")
