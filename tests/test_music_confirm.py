"""Раунды 27–28: подтверждение фактического запуска музыки, а не приёма команды.

Раунд 28: запасной путь состояния больше не подменяет исходную метку события
(LastPlayTimestamp — начало сессии воспроизведения) временем приёма. Одиночный
старый или повторный снимок, продолжение старой попытки и поздние события
отменённой/заменённой попытки не должны подтверждать запуск; без различимости —
«Команда отправлена, запуск не подтверждён» и без повторной отправки Play.
Синтетика: две станции, мок адаптера, поддельные часы (виртуальные сек эпохи).
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server import music_zgpd, uniproxy
from alice_server.config import MusicCfg
from alice_server.music import CB_PREFIX, Session, TrackInfo
from alice_server.music_zgpd import Music
from alice_server.uniproxy import UniproxySession

EPOCH = 1_796_851_160.0  # виртуальные часы стартуют в реальной эпохе (сек)


class FakeClock:
    """Виртуальные часы: sleep двигает время и выполняет хуки внедрения."""

    def __init__(self) -> None:
        self.t = EPOCH
        self.hooks: list = []

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, dt: float) -> None:
        self.t += dt
        for hook in self.hooks:
            hook()


def player_state(player="Playing", stream="track-b", offset=0, mark=None,
                 title="Песня", artists="Кто-то"):
    """Снимок audio_player_state; mark — исходная метка сессии в секундах эпохи."""
    state = {"PlayerState": player,
             "CurrentlyPlaying": {"StreamId": stream, "Title": title, "SubTitle": artists},
             "OffsetMs": offset, "DurationMs": 300000}
    if mark is not None:
        state["LastPlayTimestamp"] = mark * 1000.0  # в поле станции — epoch-миллисекунды
    return state


class Stand:
    """Стенд: поддельные часы в обоих модулях, настоящий Music с заглушками сети."""

    def __init__(self, case) -> None:
        self.clock = FakeClock()
        for mod in (music_zgpd, uniproxy):
            real_time = mod.time
            mod.time = SimpleNamespace(time=self.clock.time, monotonic=self.clock.monotonic)
            case.addCleanup(setattr, mod, "time", real_time)
        saved_asyncio = getattr(music_zgpd, "asyncio", None)
        music_zgpd.asyncio = SimpleNamespace(sleep=self.clock.sleep)
        case.addCleanup(setattr, music_zgpd, "asyncio", saved_asyncio)
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.music = Music(MusicCfg(), Path(temp.name))
        self.music._token = "test-token"
        self.track_b = TrackInfo("track-b", "Песня", "Кто-то", 300000, "")

    def session(self, device="st-a") -> UniproxySession:
        session = UniproxySession.__new__(UniproxySession)
        session.device_id = device
        session.session_id = "sess-st-a"
        session.svc = SimpleNamespace(music=self.music, assistant=None)
        session.sent = []
        session.spoken = []
        session.send_json = AsyncMock(side_effect=lambda msg: session.sent.append(msg))
        session.say_unsolicited = AsyncMock(side_effect=lambda text: session.spoken.append(text))
        self.music.start_wave = AsyncMock(return_value=Session("list", "Волна", queue=[self.track_b], pos=0))
        self.music.start_search = AsyncMock(return_value=Session("list", "Поиск", queue=[self.track_b], pos=0))
        self.music.step = AsyncMock(return_value=self.track_b)
        self.music.play_directives = AsyncMock(return_value=[{"name": "audio_play", "payload": {}},
                                                             {"name": "get_next", "payload": {}}])
        return session


class WaitProofTests(unittest.IsolatedAsyncioTestCase):
    """Матрица доказательств wait_playback_started: что подтверждает запуск, что нет."""

    def setUp(self):
        self.stand = Stand(self)
        self.music = self.stand.music
        self.track_id = self.stand.track_b.id

    async def run_wait(self, request_id="req-1", device="st-a", since_delta=0.0):
        since = self.stand.clock.t + since_delta
        return await self.music.wait_playback_started(device, request_id, self.track_id, since)

    async def test_no_signal_at_all_times_out(self):
        t0 = self.stand.clock.t
        self.assertFalse(await self.run_wait())
        self.assertLessEqual(self.stand.clock.t - t0,
                             music_zgpd.MUSIC_CONFIRM_TIMEOUT_S + music_zgpd.MUSIC_CONFIRM_POLL_S)

    async def test_stale_snapshot_does_not_confirm(self):
        self.music.observe_player_state("st-a", player_state(offset=1000, mark=self.stand.clock.t - 3600))
        self.assertFalse(await self.run_wait(since_delta=1.0))  # снимок старше команды

    async def test_buffering_state_does_not_confirm(self):
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(player="Buffering")))
        self.assertFalse(await self.run_wait())

    async def test_other_station_state_does_not_confirm(self):
        # трек B играет на другой станции — целевая молчит
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-b", player_state(offset=500)))
        self.assertFalse(await self.run_wait())

    async def test_playing_other_track_does_not_confirm(self):
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(stream="track-a")))
        self.assertFalse(await self.run_wait())

    async def test_old_attempt_progression_does_not_confirm(self):
        # продвижение старой попытки: та же старая сессия, позиция растёт
        self.music.observe_player_state("st-a", player_state(offset=120000, mark=self.stand.clock.t - 125))
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=125000, mark=self.stand.clock.t - 120)))
        self.assertFalse(await self.run_wait())

    async def test_single_old_snapshot_small_offset_does_not_confirm(self):
        # одиночный старый снимок нужного трека с малой позицией после новой команды
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=800, mark=self.stand.clock.t - 3600)))
        self.assertFalse(await self.run_wait())

    async def test_repeated_identical_old_snapshot_never_confirms_and_wait_stays_bounded(self):
        # повтор тех же позиции и исходной метки; ожидание не растягивается телеметрией
        t0 = self.stand.clock.t
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=800, mark=t0 - 3600)))
        self.assertFalse(await self.run_wait())
        self.assertLessEqual(self.stand.clock.t - t0,
                             music_zgpd.MUSIC_CONFIRM_TIMEOUT_S + music_zgpd.MUSIC_CONFIRM_POLL_S)

    async def test_position_progression_without_mark_does_not_confirm(self):
        # продвижение позиции без исходной метки неразличимо со старой попыткой
        samples = [40000, 41000]
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=samples.pop(0))) if samples else None)
        self.assertFalse(await self.run_wait())

    async def test_started_callback_from_another_attempt_does_not_confirm(self):
        self.music.note_playback_started("st-a", "req-old", "track-b")
        self.assertFalse(await self.run_wait(request_id="req-1"))

    async def test_replay_same_track_without_new_signal_does_not_confirm(self):
        # «включи снова»: тот же трек играл до команды, после — ни нового сигнала
        self.music.observe_player_state("st-a", player_state(offset=120000, mark=self.stand.clock.t - 125))
        self.assertFalse(await self.run_wait())

    async def test_started_callback_from_this_attempt_confirms(self):
        self.music.note_playback_started("st-a", "req-1", "track-b")
        t0 = self.stand.clock.t
        self.assertTrue(await self.run_wait())
        self.assertEqual(self.stand.clock.t, t0)  # подтверждено на первой проверке, без ожидания

    async def test_fresh_session_mark_confirms_without_callback(self):
        # случай без ID: достаточное доказательство от целевого плеера — свежая исходная метка
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=40000, mark=self.stand.clock.t + 0.5)))
        self.assertTrue(await self.run_wait())

    async def test_fresh_state_of_exact_track_after_other_track_confirms(self):
        # целевая станция играла трек A; свежее состояние — точь-в-точь трек B
        self.music.observe_player_state("st-a", player_state(stream="track-a", offset=300000,
                                                             mark=self.stand.clock.t - 300))
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=500, mark=self.stand.clock.t + 0.5)))
        self.assertTrue(await self.run_wait())

    async def test_restart_of_same_track_confirms(self):
        # «включи снова»: та же сессия сменилась новой — исходная метка свежая
        self.music.observe_player_state("st-a", player_state(offset=120000, mark=self.stand.clock.t - 125))
        self.stand.clock.hooks.append(
            lambda: self.music.observe_player_state("st-a", player_state(offset=300, mark=self.stand.clock.t + 0.5)))
        self.assertTrue(await self.run_wait())

    async def test_state_arriving_at_deadline_still_counts(self):
        # запрос состояния на границе: снимок в последний момент всё ещё оценивается
        t0 = self.stand.clock.t
        deadline = t0 + music_zgpd.MUSIC_CONFIRM_TIMEOUT_S

        def inject_at_deadline():
            if self.stand.clock.t >= deadline:
                self.music.observe_player_state("st-a", player_state(offset=300, mark=self.stand.clock.t + 0.5))

        self.stand.clock.hooks.append(inject_at_deadline)
        self.assertTrue(await self.run_wait())
        self.assertLessEqual(self.stand.clock.t - t0,
                             music_zgpd.MUSIC_CONFIRM_TIMEOUT_S + music_zgpd.MUSIC_CONFIRM_POLL_S)


class MusicCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stand = Stand(self)

    async def test_search_returns_confirmation_attempt(self):
        session = self.stand.session("st-a")
        speech, directives, attempt = await session._music_command("req-1", "search", "песню")
        self.assertEqual(speech, "")
        self.assertEqual(len(directives), 2)
        self.assertEqual(attempt[0], self.stand.track_b)
        self.assertEqual(attempt[1], "Включила: Кто-то, Песня.")
        self.assertEqual(self.stand.music.play_directives.await_count, 1)

    async def test_wave_returns_confirmation_attempt(self):
        session = self.stand.session("st-a")
        speech, directives, attempt = await session._music_command("req-1", "wave", "")
        self.assertEqual(attempt[1], "Включила «Мою волну».")
        self.assertEqual(self.stand.music.play_directives.await_count, 1)

    async def test_next_has_no_confirmation_attempt(self):
        session = self.stand.session("st-a")
        speech, directives, attempt = await session._music_command("req-2", "next", "")
        self.assertEqual(speech, "")
        self.assertEqual(len(directives), 2)
        self.assertIsNone(attempt)
        self.assertEqual(self.stand.music.play_directives.await_count, 1)

    async def test_not_found_is_known_cause(self):
        session = self.stand.session("st-a")
        self.stand.music.start_search = AsyncMock(return_value=None)
        speech, directives, attempt = await session._music_command("req-3", "search", "де еда")
        self.assertIn("Не нашла", speech)
        self.assertIsNone(attempt)
        self.assertEqual(directives, [])

    async def test_exhausted_tracks_is_known_cause(self):
        session = self.stand.session("st-a")
        self.stand.music.step = AsyncMock(return_value=None)
        speech, directives, attempt = await session._music_command("req-4", "search", "песню")
        self.assertEqual(speech, "Треки закончились.")
        self.assertEqual(self.stand.music.play_directives.await_count, 0)
        self.assertIsNone(attempt)

    async def test_disabled_music_is_known_cause(self):
        session = self.stand.session("st-a")
        self.stand.music._token = ""
        speech, directives, attempt = await session._music_command("req-5", "search", "песню")
        self.assertIn("недоступна", speech)
        self.assertIsNone(attempt)
        self.assertEqual(directives, [])


class ConfirmPlaybackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stand = Stand(self)

    async def _run(self, device="st-a"):
        session = self.stand.session(device)
        speech, directives, attempt = await session._music_command("req-1", "search", "песню")
        t0 = self.stand.clock.t
        await session._confirm_playback("ref-1", "req-1", 0, directives, attempt)
        return session, t0

    async def test_unproven_start_says_not_confirmed(self):
        session, t0 = await self._run()
        self.assertEqual(session.spoken, ["Команда отправлена, запуск не подтверждён."])
        self.assertLessEqual(self.stand.clock.t - t0,
                             music_zgpd.MUSIC_CONFIRM_TIMEOUT_S + music_zgpd.MUSIC_CONFIRM_POLL_S)
        # Play отправлен ровно один раз и до ожидания; ожидание ничего не перепосылает
        self.assertEqual(self.stand.music.play_directives.await_count, 1)
        payload = session.sent[0]["directive"]["payload"]  # vins_response оборачивает всё в directive-сообщение
        names = [d.get("name") for d in payload["response"]["directives"]]
        self.assertIn("audio_play", names)
        self.assertFalse(payload["voice_response"]["has_voice_response"])

    async def test_indistinguishable_state_says_not_confirmed_without_resend(self):
        # неразличимый снимок (старая метка, малая позиция) — не «Включила», Play не дублируется
        self.stand.clock.hooks.append(
            lambda: self.stand.music.observe_player_state(
                "st-a", player_state(offset=800, mark=self.stand.clock.t - 3600)))
        session, t0 = await self._run()
        self.assertEqual(session.spoken, ["Команда отправлена, запуск не подтверждён."])
        self.assertEqual(self.stand.music.play_directives.await_count, 1)
        self.assertLessEqual(self.stand.clock.t - t0,
                             music_zgpd.MUSIC_CONFIRM_TIMEOUT_S + music_zgpd.MUSIC_CONFIRM_POLL_S)

    async def test_proven_start_says_turned_on(self):
        self.stand.clock.hooks.append(
            lambda: self.stand.music.note_playback_started("st-a", "req-1", "track-b"))
        session, t0 = await self._run()
        self.assertEqual(session.spoken, ["Включила: Кто-то, Песня."])
        self.assertLess(self.stand.clock.t - t0, music_zgpd.MUSIC_CONFIRM_TIMEOUT_S)

    async def test_proof_from_other_attempt_is_not_accepted(self):
        # запоздавший on_started от заменённой попытки — не доказательство для этой
        self.stand.clock.hooks.append(
            lambda: self.stand.music.note_playback_started("st-a", "req-OLD", "track-b"))
        session, _ = await self._run()
        self.assertEqual(session.spoken, ["Команда отправлена, запуск не подтверждён."])


class CallbackWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stand = Stand(self)

    async def test_next_track_failure_speaks_instead_of_silent_stop(self):
        from alice_server.music import GET_NEXT

        session = self.stand.session("st-a")
        self.stand.music.sessions["st-a"] = SimpleNamespace()
        self.stand.music.step = AsyncMock(side_effect=RuntimeError("zgpd down"))
        await session._on_server_action(
            {"messageId": "m-9"}, {"header": {"request_id": "r-9", "sequence_number": 1}},
            {"name": GET_NEXT, "payload": {}})
        self.assertIn("Не получилось включить следующий трек.", str(session.sent))

    async def test_on_started_payload_ties_attempt(self):
        session = self.stand.session("st-a")
        await session._on_server_action(
            {"messageId": "m-1"}, {"header": {"request_id": "r-1"}},
            {"name": CB_PREFIX + "on_started",
             "payload": {"track_id": "track-b", "@request_id": "req-1"}})
        tied = self.stand.music.playback_starts["st-a"]
        self.assertEqual(tied, ("req-1", "track-b", self.stand.clock.t))
        self.assertTrue(session.sent)  # ответ станции отправлен как раньше


if __name__ == "__main__":
    unittest.main()