"""Раунд 49: «что дальше в очереди ЗГПД» — read-only превью очереди.

Только синтетика: моки адаптера сессии, настоящие Session/TrackInfo и стенд
из test_playing_status. Ответ читает существующую очередь и позицию без POST,
skip и воспроизведения и обязан различать: следующие треки (не более трёх),
конец очереди, пустую очередь, отсутствие свежего контекста, недоступный
сервис и режим волны/радио, где порядок не гарантирован.
"""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from alice_server import intents
from alice_server.config import MusicCfg
from alice_server.music import Session, TrackInfo
from alice_server.music_zgpd import Music
from alice_server.uniproxy import WHAT_STATE_FRESH_S, UniproxySession


def _state(player="Playing", stream="t0", title="Текущий", artists="Исполнитель"):
    return {"PlayerState": player,
            "CurrentlyPlaying": {"StreamId": stream, "Title": title, "SubTitle": artists},
            "OffsetMs": 0, "DurationMs": 300000}


def _track(i):
    return TrackInfo(id=str(i), title="Песня " + str(i), artists="Исполнитель " + str(i),
                     duration_ms=200000, cover="")


def _music(enabled=True):
    return SimpleNamespace(enabled=enabled, player_states={}, sessions={},
                           start_wave=AsyncMock(), step=AsyncMock(), enqueue=AsyncMock(),
                           rate=AsyncMock(), pause_directives=AsyncMock(),
                           resume_directives=AsyncMock(), play_directives=AsyncMock(),
                           stream_url=AsyncMock(), observe_player_state=AsyncMock(),
                           track_started=AsyncMock())


def _stand(device="speaker", music=None):
    session = UniproxySession.__new__(UniproxySession)
    session.device_id = device
    session.svc = SimpleNamespace(music=music or _music())
    session._last_player_state = {}
    session._last_player_state_at = 0.0
    return session


def _fresh(session, player="Playing", age=5.0):
    session._last_player_state = _state(player=player)
    session._last_player_state_at = time.time() - age


class QueuePhraseTests(unittest.TestCase):
    def test_task_phrases_route_to_queue(self):
        for phrase in ("Что дальше в очереди ЗГПД?", "Какие три песни дальше?", "А после этой что?"):
            self.assertEqual(intents.match_music(phrase), ("queue", ""))

    def test_close_variants(self):
        for phrase in ("что дальше", "что дальше в очереди", "что в очереди", "что сейчас в очереди",
                       "какие песни дальше", "какие следующие песни", "что после этой песни",
                       "после этой трека что"):
            self.assertEqual(intents.match_music(phrase), ("queue", ""))

    def test_existing_actions_untouched(self):
        self.assertEqual(intents.match_music("дальше"), ("next", ""))
        self.assertEqual(intents.match_music("включи музыку дальше"), ("next", ""))
        self.assertEqual(intents.match_music("музыку дальше"), ("next", ""))
        self.assertEqual(intents.match_music("что играет"), ("what", ""))
        self.assertEqual(intents.match_music("что сейчас играет"), ("what", ""))
        self.assertEqual(intents.match_music("поставь песню летать следующим"), ("enqueue", "песню летать"))
        self.assertEqual(intents.match_music("добавь дуршлаг в очередь"), ("enqueue", "дуршлаг"))
        self.assertEqual(intents.match_music("включи музыку"), ("wave", ""))


class QueuePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def _ask(self, session):
        speech, directives, attempt = await session._music_command("req", "queue", "")
        self.assertEqual(directives, [])
        self.assertIsNone(attempt)
        return speech

    def _no_side_effects(self, music):
        music.step.assert_not_called()
        music.play_directives.assert_not_called()
        music.start_wave.assert_not_called()
        music.enqueue.assert_not_called()
        music.rate.assert_not_called()
        music.pause_directives.assert_not_called()
        music.resume_directives.assert_not_called()

    async def test_three_next_tracks_not_history(self):
        queue = [_track(0), _track(1), _track(2), _track(3), _track(4)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        _fresh(s)
        speech = await self._ask(s)
        for name in ("Песня 1", "Песня 2", "Песня 3"):
            self.assertIn(name, speech)
        self.assertNotIn("Песня 4", speech)
        self.assertNotIn("Текущий", speech)
        self.assertEqual(s.svc.music.sessions["speaker"].pos, 0)
        self._no_side_effects(s.svc.music)

    async def test_fewer_than_three_says_what_there_is(self):
        queue = [_track(0), _track(1)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        _fresh(s)
        speech = await self._ask(s)
        self.assertIn("Песня 1", speech)
        self.assertNotIn("Песня 0", speech)

    async def test_end_of_queue_is_distinct(self):
        queue = [_track(0), _track(1)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=1)
        _fresh(s)
        speech = await self._ask(s)
        self.assertIn("последн", speech.lower())
        self.assertNotIn("Песня 1", speech)
        self.assertNotIn("Песня 0", speech)

    async def test_empty_queue_is_distinct(self):
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=[], pos=-1)
        _fresh(s)
        speech = await self._ask(s)
        self.assertIn("пуста", speech.lower())

    async def test_no_session_no_guessing(self):
        s = _stand(music=_music())
        _fresh(s)
        speech = await self._ask(s)
        self.assertNotIn("Песня", speech)
        self.assertIn("очереди", speech.lower())

    async def test_stale_context_does_not_promise_queue(self):
        queue = [_track(0), _track(1)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        _fresh(s, age=WHAT_STATE_FRESH_S + 30)
        speech = await self._ask(s)
        self.assertNotIn("Песня 1", speech)
        self.assertIn("не подтвержда", speech.lower())

    async def test_stopped_player_does_not_promise_queue(self):
        queue = [_track(0), _track(1)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        _fresh(s, player="Stopped")
        speech = await self._ask(s)
        self.assertNotIn("Песня 1", speech)

    async def test_paused_queue_is_answerable(self):
        queue = [_track(0), _track(1), _track(2)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        _fresh(s, player="Paused")
        speech = await self._ask(s)
        self.assertIn("Песня 1", speech)

    async def test_wave_mode_order_not_guaranteed(self):
        queue = [_track(0), _track(1)]
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("radio", "Волна ЗГПД", queue=queue, pos=0)
        _fresh(s)
        speech = await self._ask(s)
        self.assertIn("не гарантирован", speech)
        self.assertNotIn("Песня 1", speech)

    async def test_radio_station_order_not_guaranteed(self):
        stream = TrackInfo(id="radio:5", title="Радио Хит", artists="Радио", duration_ms=0, cover="")
        s = _stand(music=_music())
        s.svc.music.sessions["speaker"] = Session("list", "Радио Хит", queue=[stream, _track(1)], pos=0)
        _fresh(s)
        speech = await self._ask(s)
        self.assertIn("не гарантирован", speech)

    async def test_disabled_service_is_unavailable(self):
        s = _stand(music=_music(enabled=False))
        s.svc.music.sessions["speaker"] = Session("list", "Плейлист", queue=[_track(0)], pos=0)
        _fresh(s)
        speech = await self._ask(s)
        self.assertIn("недоступна", speech.lower())


class QueueReadOnlyTests(unittest.IsolatedAsyncioTestCase):
    """Настоящий Music-адаптер: ответ не трогает сеть и не меняет очередь."""

    async def test_real_music_no_http_no_state_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Music(MusicCfg(), Path(tmp))
            music._token = "tok"
            music._get = AsyncMock(side_effect=AssertionError("сеть в превью очереди"))
            music.rate = AsyncMock(side_effect=AssertionError("POST в превью очереди"))
            queue = [_track(0), _track(1), _track(2), _track(3)]
            music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
            s = _stand(music=music)
            _fresh(s)
            speech, directives, attempt = await s._music_command("req", "queue", "")
            self.assertEqual(directives, [])
            self.assertIsNone(attempt)
            self.assertIn("Песня 1", speech)
            music._get.assert_not_called()
            music.rate.assert_not_called()
            self.assertEqual(music.sessions["speaker"].pos, 0)
            self.assertEqual([t.id for t in music.sessions["speaker"].queue], ["0", "1", "2", "3"])


class QueueE2ETests(unittest.IsolatedAsyncioTestCase):
    """Сквозной путь: фраза -> пост-ASR вход -> ответ без побочных эффектов."""

    async def asyncSetUp(self):
        self.music = _music()
        self.emby = SimpleNamespace(active_for=Mock(return_value=False), target=Mock(),
                                    execute=AsyncMock())
        self.svc = SimpleNamespace(music=self.music, emby=self.emby)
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

    async def test_e2e_first_phrase_answers_from_queue(self):
        queue = [_track(0), _track(1), _track(2), _track(3), _track(4)]
        self.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        self.s._last_player_state = _state()
        self.s._last_player_state_at = time.time() - 3
        await self.answer("Что дальше в очереди ЗГПД?")
        text = self.said()
        self.assertIn("Песня 1", text)
        self.assertIn("Песня 3", text)
        self.assertNotIn("Песня 4", text)
        self.music.step.assert_not_called()
        self.music.play_directives.assert_not_called()
        self.music.start_wave.assert_not_called()
        self.emby.target.assert_not_called()
        self.emby.execute.assert_not_called()

    async def test_e2e_second_phrase_answers_from_queue(self):
        queue = [_track(0), _track(1), _track(2), _track(3)]
        self.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        self.s._last_player_state = _state()
        self.s._last_player_state_at = time.time() - 3
        await self.answer("Какие три песни дальше?")
        text = self.said()
        self.assertIn("Песня 1", text)
        self.assertIn("Песня 2", text)
        self.assertIn("Песня 3", text)
        self.assertNotIn("Текущий", text)

    async def test_e2e_third_phrase_answers_from_queue(self):
        queue = [_track(0), _track(1), _track(2), _track(3)]
        self.music.sessions["speaker"] = Session("list", "Плейлист", queue=queue, pos=0)
        self.s._last_player_state = _state()
        self.s._last_player_state_at = time.time() - 3
        await self.answer("А после этой что?")
        text = self.said()
        self.assertIn("Песня 1", text)

    async def test_e2e_emby_active_no_service_guessing(self):
        self.emby.active_for = Mock(return_value=True)
        self.s._last_player_state = _state(title="Вчерашняя")
        self.s._last_player_state_at = time.time() - (WHAT_STATE_FRESH_S + 60)
        await self.answer("Что дальше в очереди ЗГПД?")
        text = self.said()
        self.assertNotIn("Вчерашняя", text)
        self.assertNotIn("Песня", text)
        self.emby.target.assert_not_called()
        self.emby.execute.assert_not_called()
        self.music.step.assert_not_called()
        self.music.play_directives.assert_not_called()

    async def test_e2e_plain_next_still_skips(self):
        self.music.sessions["speaker"] = Session("list", "Плейлист",
                                                 queue=[_track(0), _track(1)], pos=0)
        self.music.step = AsyncMock(return_value=_track(1))
        self.music.play_directives = AsyncMock(return_value=[])
        self.s._last_player_state = _state()
        self.s._last_player_state_at = time.time() - 3
        await self.answer("дальше")
        self.music.step.assert_awaited_with("speaker", 1, skipped=True)


if __name__ == "__main__":
    unittest.main()