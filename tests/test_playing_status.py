"""Раунд 22: «что играет» — ответ по свежей телеметрии нужной станции.

Только синтетика: живых устройств, ЗГПД и личных данных нет. Часы управляются
метками событий, адаптеры — моки. Ответ обязан различать играет/пауза/ничего/
статус недоступен и не выдавать оптимистичную очередь за подтверждённое воспроизведение.
"""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server import intents
from alice_server.music_zgpd import TrackInfo
from alice_server.uniproxy import WHAT_STATE_FRESH_S, UniproxySession


def _state(player="Playing", stream="t1", title="Песня", artists="Кто-то", offset=0, duration=300000):
    return {"PlayerState": player,
            "CurrentlyPlaying": {"StreamId": stream, "Title": title, "SubTitle": artists},
            "OffsetMs": offset, "DurationMs": duration}


def _session(device="speaker", queued=None):
    session = UniproxySession.__new__(UniproxySession)
    session.device_id = device
    music = SimpleNamespace(enabled=True, player_states={}, sessions={},
                            start_wave=AsyncMock(), step=AsyncMock(), enqueue=AsyncMock(),
                            rate=AsyncMock(), pause_directives=AsyncMock(), resume_directives=AsyncMock(),
                            play_directives=AsyncMock(), stream_url=AsyncMock(),
                            observe_player_state=AsyncMock(), track_started=AsyncMock())
    if queued is not None:
        music.sessions[device] = SimpleNamespace(current=queued)
    session.svc = SimpleNamespace(music=music)
    session._last_player_state = {}
    session._last_player_state_at = 0.0
    return session, music


class RoutingTests(unittest.TestCase):
    def test_three_phrases_reach_what(self):
        for phrase in ("Что у меня сейчас играет?", "Как называется эта песня?",
                       "Что сейчас играет на колонке?"):
            self.assertEqual(intents.match_music(phrase), ("what", ""))

    def test_old_phrases_still_map(self):
        self.assertEqual(intents.match_music("что играет"), ("what", ""))
        self.assertEqual(intents.match_music("кто поет"), ("what", ""))
        self.assertEqual(intents.match_music("что это за песня"), ("what", ""))
        self.assertEqual(intents.match_music("сколько минут уже играет"), ("what", ""))

    def test_other_actions_untouched(self):
        self.assertEqual(intents.match_music("стоп"), ("pause", ""))
        self.assertEqual(intents.match_music("дальше"), ("next", ""))
        self.assertEqual(intents.match_music("поставь на паузу"), ("pause", ""))

    def test_tv_phrases_not_stolen(self):
        result = intents.match_music("что играет на телевизоре")
        self.assertNotEqual(result, ("what", ""))


class WhatStatusTests(unittest.IsolatedAsyncioTestCase):
    async def _ask(self, session):
        speech, directives, _attempt = await session._music_command("req", "what", "")
        self.assertEqual(directives, [])
        return speech

    async def test_fresh_playing_names_track_and_progress(self):
        session, music = _session()
        session._last_player_state = _state(offset=90000)
        session._last_player_state_at = time.time() - 5
        speech = await self._ask(session)
        self.assertIn("Песня", speech)
        self.assertIn("Кто-то", speech)
        self.assertIn("Прошло 1 минут", speech)
        music.start_wave.assert_not_called()
        music.step.assert_not_called()
        music.pause_directives.assert_not_called()
        music.play_directives.assert_not_called()
        music.enqueue.assert_not_called()
        music.rate.assert_not_called()

    async def test_stale_playing_not_confirmed(self):
        session, music = _session()
        session._last_player_state = _state()
        session._last_player_state_at = time.time() - (WHAT_STATE_FRESH_S + 30)
        speech = await self._ask(session)
        self.assertNotIn("Песня", speech)
        self.assertIn("не могу подтвердить", speech)
        music.step.assert_not_called()

    async def test_paused_is_distinct_from_playing(self):
        session, _ = _session()
        session._last_player_state = _state(player="Paused")
        session._last_player_state_at = time.time() - 10
        speech = await self._ask(session)
        self.assertIn("На паузе", speech)
        self.assertIn("Песня", speech)
        self.assertNotIn("играет", speech.lower())

    async def test_paused_without_track(self):
        session, _ = _session()
        session._last_player_state = {"PlayerState": "Paused"}
        session._last_player_state_at = time.time() - 10
        speech = await self._ask(session)
        self.assertEqual(speech, "Музыка на паузе.")

    async def test_stopped_says_nothing_playing(self):
        session, _ = _session()
        session._last_player_state = _state(player="Stopped", title="Старая", artists="Кто-то")
        session._last_player_state_at = time.time() - 10
        speech = await self._ask(session)
        self.assertEqual(speech, "Сейчас ничего не играет.")
        self.assertNotIn("Старая", speech)

    async def test_silent_stream_is_nothing_playing(self):
        session, _ = _session()
        session._last_player_state = _state(stream="silence", title="", artists="")
        session._last_player_state_at = time.time() - 2
        speech = await self._ask(session)
        self.assertEqual(speech, "Сейчас ничего не играет.")

    async def test_no_telemetry_unavailable_even_with_queue(self):
        queued = TrackInfo("t9", "Из очереди", "Кто-то", 0, "")
        session, music = _session(queued=queued)
        speech = await self._ask(session)
        self.assertNotIn("Из очереди", speech)
        self.assertIn("не могу подтвердить", speech)
        music.step.assert_not_called()

    async def test_two_rooms_do_not_mix(self):
        qa = TrackInfo("ta", "В гостиной", "А", 0, "")
        session_a, _ = _session(device="a")
        session_a._last_player_state = _state(stream="ta", title="В гостиной", artists="А")
        session_a._last_player_state_at = time.time() - 2
        qb = TrackInfo("tb", "На кухне", "Б", 0, "")
        session_b, music_b = _session(device="b", queued=qb)
        speech_a = await self._ask(session_a)
        speech_b = await self._ask(session_b)
        self.assertIn("В гостиной", speech_a)
        self.assertNotIn("В гостиной", speech_b)
        self.assertNotIn("На кухне", speech_b)
        self.assertIn("не могу подтвердить", speech_b)
        music_b.step.assert_not_called()

    async def test_track_change_latest_event_wins(self):
        session, _ = _session()
        session._note_player_state(_state(stream="t1", title="Первая"))
        session._note_player_state(_state(stream="t2", title="Вторая", artists="Другой"))
        speech = await self._ask(session)
        self.assertIn("Вторая", speech)
        self.assertNotIn("Первая", speech)

    async def test_two_sources_disagree_short_question(self):
        queued = TrackInfo("t9", "Из очереди", "Кто-то", 0, "")
        session, _ = _session(queued=queued)
        session._last_player_state = _state(stream="t1", title="Сейчас", artists="Первый")
        session._last_player_state_at = time.time() - 2
        speech = await self._ask(session)
        self.assertTrue(speech.rstrip().endswith("?"))
        self.assertIn("Сейчас", speech)
        self.assertIn("Из очереди", speech)

    async def test_matching_sources_answer_directly(self):
        queued = TrackInfo("t1", "Песня", "Кто-то", 0, "")
        session, _ = _session(queued=queued)
        session._last_player_state = _state()
        session._last_player_state_at = time.time() - 2
        speech = await self._ask(session)
        self.assertNotIn("?", speech)
        self.assertIn("Песня", speech)


class PlayingE2ETests(unittest.IsolatedAsyncioTestCase):
    """Сквозная проверка штатного пост-ASR входа: фраза -> свежая телеметрия -> ответ."""

    async def asyncSetUp(self):
        self.music = SimpleNamespace(enabled=True, sessions={}, player_states={},
                                     start_wave=AsyncMock(), step=AsyncMock(), enqueue=AsyncMock(),
                                     rate=AsyncMock(), pause_directives=AsyncMock(), resume_directives=AsyncMock(),
                                     play_directives=AsyncMock(), stream_url=AsyncMock(),
                                     observe_player_state=AsyncMock(), track_started=AsyncMock())
        self.svc = SimpleNamespace(music=self.music)
        s = UniproxySession.__new__(UniproxySession)
        s.device_id = "speaker"
        s.session_id = "sess"
        s.svc = self.svc
        s.cfg = SimpleNamespace(device=SimpleNamespace(timezone="Europe/Moscow"))
        s._last_player_state = {}
        s._last_player_state_at = 0.0
        s.spoken = []

        async def speak(ref, request_id, seq, it, directives, listen_on_question=False, **kw):
            s.spoken.extend([x async for x in it])
            s.spoken.append({"listen": kw.get("force_listen", listen_on_question)})

        s._speak_sentences = speak
        self.s = s

    def said(self):
        return " ".join(x for x in self.s.spoken if isinstance(x, str))

    async def answer(self, text):
        await self.s._answer("ref", "req", 1, text)

    async def test_e2e_fresh_telemetry_answers_track(self):
        self.s._last_player_state = _state(title="Гостная", artists="Ночной", offset=120000)
        self.s._last_player_state_at = time.time() - 3
        await self.answer("Что у меня сейчас играет?")
        text = self.said()
        self.assertIn("Гостная", text)
        self.assertIn("Ночной", text)
        self.assertIn("Прошло 2 минут", text)
        self.music.step.assert_not_called()
        self.music.start_wave.assert_not_called()
        self.music.pause_directives.assert_not_called()
        self.music.play_directives.assert_not_called()

    async def test_e2e_stale_telemetry_does_not_name_track(self):
        self.s._last_player_state = _state(title="Вчерашняя", artists="Кто-то")
        self.s._last_player_state_at = time.time() - (WHAT_STATE_FRESH_S + 60)
        await self.answer("Что сейчас играет на колонке?")
        text = self.said()
        self.assertNotIn("Вчерашняя", text)
        self.assertIn("не могу подтвердить", text)

    async def test_e2e_disagreement_asks_and_opens_mic(self):
        self.music.sessions["speaker"] = SimpleNamespace(current=TrackInfo("t9", "Из очереди", "Кто-то", 0, ""))
        self.s._last_player_state = _state(stream="t1", title="Сейчас", artists="Первый")
        self.s._last_player_state_at = time.time() - 2
        await self.answer("Как называется эта песня?")
        self.assertIn("?", self.said())
        self.assertIn("Сейчас", self.said())
        self.assertIn("Из очереди", self.said())
        listen = [x for x in self.s.spoken if isinstance(x, dict)]
        self.assertTrue(any(x["listen"] for x in listen))


if __name__ == "__main__":
    unittest.main()