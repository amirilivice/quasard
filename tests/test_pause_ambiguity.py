"""«Пауза»/«продолжи» при двух активных плеерах — вопрос, а не запись в какой-либо сервис."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server.uniproxy import UniproxySession


class PauseAmbiguityTests(unittest.IsolatedAsyncioTestCase):
    def make(self, music_session=True, player_state="Playing", tv_active=True):
        s = UniproxySession.__new__(UniproxySession)
        s.device_id = "speaker"
        s.session_id = "sess"
        s.spoken = []

        async def speak(ref, request_id, seq, it, directives, listen_on_question=False, **kw):
            s.spoken.extend([x async for x in it])
            s.spoken.append({"directives": directives, "listen": listen_on_question})

        s._speak_sentences = speak
        states = {"speaker": {"PlayerState": player_state}} if player_state else {}
        music = SimpleNamespace(
            sessions={"speaker": object()} if music_session else {},
            player_states=states,
            pause_directives=AsyncMock(return_value=[{"name": "playback_pause"}]),
            resume_directives=AsyncMock(return_value=[]),
        )
        emby = SimpleNamespace(active_for=lambda d: tv_active,
                               execute=AsyncMock(return_value="Пауза."),
                               target=lambda d, on: None,
                               last_choices=[])
        s.cfg = SimpleNamespace(device=SimpleNamespace(timezone="Europe/Moscow"))
        s.svc = SimpleNamespace(assistant=None, emby=emby, music=music, cfg=s.cfg)
        return s, emby, music

    def said(self, s):
        return " ".join(x for x in s.spoken if isinstance(x, str))

    async def test_bare_pause_with_two_players_asks_and_writes_nothing(self):
        s, emby, music = self.make()
        await s._answer("ref", "req", 1, "пауза")
        self.assertIn("музыку или телевизор", self.said(s))
        emby.execute.assert_not_called()
        music.pause_directives.assert_not_called()
        self.assertTrue(s.spoken[-1]["listen"])

    async def test_bare_resume_with_two_players_asks(self):
        s, emby, music = self.make()
        await s._answer("ref", "req", 1, "продолжи")
        self.assertIn("музыку или телевизор", self.said(s))
        emby.execute.assert_not_called()
        music.resume_directives.assert_not_called()

    async def test_named_music_pause_goes_to_music_only(self):
        s, emby, music = self.make()
        await s._answer("ref", "req", 1, "останови музыку")
        self.assertNotIn("музыку или телевизор", self.said(s))
        emby.execute.assert_not_called()
        music.pause_directives.assert_awaited_once()

    async def test_named_tv_pause_goes_to_tv_only(self):
        s, emby, music = self.make()
        await s._answer("ref", "req", 1, "пауза на телевизоре")
        self.assertNotIn("музыку или телевизор", self.said(s))
        music.pause_directives.assert_not_called()
        emby.execute.assert_awaited_once()

    async def test_tv_active_but_no_music_player_skips_question(self):
        s, emby, music = self.make(music_session=False, player_state=None)
        await s._answer("ref", "req", 1, "пауза")
        self.assertNotIn("музыку или телевизор", self.said(s))
        emby.execute.assert_awaited_once()
        music.pause_directives.assert_not_called()

    async def test_stale_music_session_does_not_block_tv_pause(self):
        s, emby, music = self.make(player_state="Stopped")
        await s._answer("ref", "req", 1, "пауза")
        self.assertNotIn("музыку или телевизор", self.said(s))
        emby.execute.assert_awaited_once()
        music.pause_directives.assert_not_called()

    async def test_question_text_ends_with_question_mark_for_mic(self):
        s, _, _ = self.make()
        await s._answer("ref", "req", 1, "пауза")
        text = " ".join(x for x in s.spoken if isinstance(x, str))
        self.assertTrue(text.rstrip().endswith("?"))
    async def test_bare_stop_pauses_when_music_playing(self):
        s, emby, music = self.make(player_state="Playing", tv_active=False)
        await s._answer("ref", "req", 1, "стоп")
        music.pause_directives.assert_awaited_once()
        emby.execute.assert_not_called()

    async def test_bare_stop_is_silent_when_idle(self):
        s, emby, music = self.make(player_state=None, tv_active=False)
        await s._answer("ref", "req", 1, "стоп")
        self.assertEqual(self.said(s), "")
        music.pause_directives.assert_not_called()
        emby.execute.assert_not_called()

    async def test_bare_next_with_two_players_asks(self):
        s, emby, music = self.make()
        await s._answer("ref", "req", 1, "дальше")
        self.assertIn("музыку или телевизор", self.said(s))
        emby.execute.assert_not_called()

    async def test_bare_prev_with_two_players_asks(self):
        s, emby, music = self.make()
        await s._answer("ref", "req", 1, "назад")
        self.assertIn("музыку или телевизор", self.said(s))
        emby.execute.assert_not_called()

    async def test_next_answer_music_executes_music_only(self):
        s, emby, music = self.make()
        music.enabled = True
        music.play_directives = AsyncMock(return_value=[])
        music.step = AsyncMock(return_value=SimpleNamespace(id="t1", artists="Кто-то", title="Песня"))
        await s._answer("ref", "req", 1, "дальше")
        await s._answer("ref", "req", 2, "музыка")
        emby.execute.assert_not_called()
        music.play_directives.assert_awaited()

    async def test_timer_offer_restored_after_player_answer(self):
        import time as _time

        s, emby, music = self.make()
        s._timer_offer = (s.session_id, _time.monotonic() + 60)
        s._player_offer = (s.session_id, _time.monotonic() + 60, "pause")
        await s._answer("ref", "req", 1, "музыка")
        self.assertIsNotNone(s._timer_offer)



