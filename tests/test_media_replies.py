"""Public voice entry, synthetic catalogue and Vins messages, no physical transports."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from alice_server import uniproxy
from alice_server.music_zgpd import Music, Session, TrackInfo
from tests import test_voice_intent as fixture


class SyntheticMusic(Music):
    def __init__(self):
        self.sessions, self.player_states = {}, {}
        self._search_all = AsyncMock(return_value={"tracks": [
            {"id": 11, "title": "Сильный дождь", "artist_name": "Осень"},
            {"id": 12, "title": "Сильный дождь", "artist_name": "Весна"},
        ]})
        self.play_directives = AsyncMock(return_value=[{"name": "audio_play"}])
        self.wait_playback_started = AsyncMock(return_value=True)
        self.observe_player_state = Mock()

    @property
    def enabled(self):
        return True


class MediaReplies(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fx = fixture.VoiceIntentTests()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        self.svc, self.tv, self.a = fx.session.svc, fx.f.emby, fx.f.a
        self.svc.music = self.m = SyntheticMusic()
        self.svc.tts = SimpleNamespace(synth_pcm=AsyncMock(return_value=(Mock(size=1600, __len__=lambda _: 1600), 16000)))
        self.enterContext(patch.object(uniproxy, "OggOpusStreamEncoder"))
        self.weather = self.enterContext(patch("alice_server.webtools._weather", new_callable=AsyncMock))
        self.tv.execute = AsyncMock(return_value="OK")
        self.s = self.session("A")
        self.seq = 0

    def session(self, sid):
        ws = SimpleNamespace(headers={"x-uprx-device-id": "speaker", "x-uprx-ssid": sid})
        s = uniproxy.UniproxySession(ws, self.svc)
        s.send_json, s._send_audio, s.say_unsolicited = AsyncMock(), AsyncMock(), AsyncMock()
        s._speaker_busy = Mock()
        return s

    async def say(self, text):
        self.seq += 1
        self.s.send_json.reset_mock()
        await self.s._answer("m" + str(self.seq), "q" + str(self.seq), self.seq, text)
        replies = [c.args[0]["directive"]["payload"] for c in self.s.send_json.await_args_list
                   if c.args[0].get("directive", {}).get("header", {}).get("name") == "VinsResponse"]
        self.assertEqual(len(replies), 1)
        self.actions = [d for d in replies[0]["response"]["directives"] if d["name"] != "tts_play_placeholder"]
        voice = replies[0]["voice_response"]
        self.listen = voice["should_listen"]
        return voice.get("output_speech", {}).get("text", "")

    async def cancel(self, s):
        await s._on_message({"event": {"header": {"namespace": "Vins", "name": "CancelRequest"},
                                       "payload": {}}})

    def movies(self, dialog="A"):
        choices = [{"Name": "Город", "Type": "Movie", "ProductionYear": 2000+i, "Id": str(i)} for i in (1, 2)]
        self.a.store.set_context("speaker", pending="media_choice", dialog=dialog, choices=choices)

    def no_play(self):
        self.assertEqual(self.actions, [])
        self.tv.execute.assert_not_awaited()
        self.tv._request.assert_not_awaited()
        self.tv.tv.ensure_emby.assert_not_awaited()
        self.m.play_directives.assert_not_awaited()

    async def test_cancel_clears_timer_and_listens_outside_conversation(self):
        self.assertFalse(self.a.conversational("speaker"))
        self.assertTrue((await self.say("Таймер на семь минут, нет на")).endswith("?"))
        self.assertTrue(self.listen)
        await self.cancel(self.s)
        await self.say("на три минуты")
        self.assertEqual(self.a.store.jobs("speaker"), [])

    async def test_cancel_is_owned_by_dialog_and_does_not_remove_an_existing_job(self):
        await self.say("Таймер на семь минут")
        jobs = self.a.store.jobs("speaker")
        self.assertEqual(len(jobs), 1)
        for pending in ("schedule_label", "schedule_time", "note_text", "emby_episode", "media_choice"):
            self.a.store.set_context("speaker", pending=pending, dialog="A")
            await self.cancel(self.session("B"))
            self.assertEqual(self.a.store.context("speaker")["pending"], pending)
            await self.cancel(self.s)
            self.assertEqual(self.a.store.context("speaker"), {})
        self.assertEqual(self.a.store.jobs("speaker"), jobs)

    async def test_track_repeat_restores_offer_and_lines(self):
        self.s._track_offer = ("A", time.monotonic() + 60, "audio_index", "my-item",
                               ["1: дорожка раз", "2: дорожка два"])
        answer = await self.say("Повтори")
        self.assertIn("дорожка раз", answer)
        self.assertIn("дорожка два", answer)
        self.assertIsNotNone(self.s._track_offer)
        await self.say("Второй")
        self.tv.execute.assert_awaited()
        self.assertEqual(self.tv.execute.await_args.args[0].action, "audio_index")
        self.assertEqual(self.tv.execute.await_args.args[0].value, 2)

    async def test_cancel_removes_other_local_offers_without_touching_a_draft(self):
        self.a.store.set_context("speaker", pending="scenario_draft", name="Утро", dialog="A")
        self.s._media_domain_offer = ("A", time.monotonic() + 60, "Город")
        self.s._track_offer = ("A", time.monotonic() + 60, "audio_index", "my-item")
        await self.cancel(self.s)
        self.assertIsNone(self.s._media_domain_offer)
        self.assertIsNone(self.s._track_offer)
        self.assertEqual(self.a.store.context("speaker")["name"], "Утро")

    async def test_cancel_is_scoped_to_pending_series_and_player(self):
        self.tv.active_for = Mock(return_value=True)
        self.m.player_states["speaker"] = {"PlayerState": "Playing"}
        self.assertIn("или телевизор", await self.say("Пауза"))
        self.a.media_dialogue.pending["speaker"] = SimpleNamespace(dialog="A")
        await self.cancel(self.session("B"))
        self.assertIn("speaker", self.a.media_dialogue.pending)
        self.assertTrue(self.s._player_offer)
        await self.cancel(self.s)
        self.assertNotIn("speaker", self.a.media_dialogue.pending)
        await self.say("второй вариант")
        self.no_play()

    async def test_refusal_prevents_later_movie_launch(self):
        for phrase in ("Я передумал", "передумала, пожалуйста", "Ни один, не хочу"):
            self.movies()
            await self.say(phrase)
            self.assertEqual(self.a.store.context("speaker"), {})
            await self.say("Второй")
            self.no_play()
        self.movies("B")
        await self.say("Я передумала")
        self.assertEqual(self.a.store.context("speaker")["dialog"], "B")

    async def test_compound_refusal_or_topic_change_disarms_ordinal(self):
        for phrase in ("Нет, не включай, я передумал", "Не надо, я передумала",
                       "Ничего не запускай", "Сколько сейчас времени?"):
            with self.subTest(phrase=phrase):
                self.movies()
                await self.say(phrase)
                self.assertNotEqual(self.a.store.context("speaker").get("pending"), "media_choice")
                await self.say("Первый вариант")
                self.no_play()

    async def test_conversational_ordinal_only_in_fresh_unrestricted_offer(self):
        self.movies()
        await self.say("Давай второй вариант?")
        self.no_play()
        await self.say("Давай второй вариант")
        self.no_play()
        self.movies()
        await self.say("Давай второй вариант")
        self.tv.execute.assert_awaited_once()
        self.assertEqual(self.tv.execute.await_args.args[0].item_id, "2")

    async def test_repeated_or_quoted_number_does_not_choose(self):
        for phrase in ("Давай первый первый", "Первый первый", "«Второй вариант»", "Первый, первый"):
            with self.subTest(phrase=phrase):
                self.movies()
                self.assertIn("?", await self.say(phrase))
                self.no_play()
                await self.say("Второй")
                self.no_play()
        await self.say("Включи первый вариант")
        self.tv.execute.assert_awaited_once()
        self.assertEqual(self.tv.execute.await_args.args[0].item_id, "1")

    def movie_request(self, action="play", **opts):
        self.movies()
        ctx = self.a.store.context("speaker")
        self.a.store.set_context("speaker", **ctx, media_command={"action": action, "kind": "Movie"}, **opts)

    async def test_question_at_wake_word_never_confirms_a_choice(self):
        for phrase in ("Не второй, Алиса? А первый", "Алиса? Не второй, а первый",
                       "Яндекс? Первый", "Алиса? Включи вариант 2",
                       "Алиса? Можешь включить второй", "Алиса? Включить второй",
                       "Яндекс? Выбрать второй вариант", "Алиса? Можно первый",
                       "Алиса? Давай не второй, а первый", "Не номер 2, Алиса? А номер 1"):
            with self.subTest(phrase=phrase):
                self.movie_request()
                self.tv.execute.reset_mock()
                # ASR и текстовый вход проходят через одну и ту же очистку повторно.
                answer = await self.say(uniproxy._strip_wake_word(phrase))
                self.no_play()
                self.assertIn("?", answer)
                self.assertTrue(self.a.store.context("speaker").get("require_explicit_play"))
                await self.say("Первый")
                self.no_play()
        self.movie_request()
        await self.say("Алиса, не второй, а первый")
        self.tv.execute.assert_awaited_once()
        self.assertEqual(self.tv.execute.await_args.args[0].item_id, "1")

    async def test_fresh_movie_play_accepts_clear_change_of_number(self):
        for phrase, target in (("Не второй, а первый", "1"), ("Не первый а второй вариант", "2"),
                               ("Не 2, а 1, пожалуйста", "1"), ("Не номер один, а второй", "2"),
                               ("Давай не второй а первый", "1")):
            with self.subTest(phrase=phrase):
                self.movie_request()
                self.tv.execute.reset_mock()
                await self.say(phrase)
                self.tv.execute.assert_awaited_once()
                self.assertEqual(self.tv.execute.await_args.args[0].item_id, target)
                self.assertNotIn("pending", self.a.store.context("speaker"))

    async def test_movie_correction_needs_valid_numbers_and_play_permission(self):
        for phrase in ("Не второй, а первый?", "Не второй? А первый!", "«Не первый, а второй»",
                       "Не второй, а второй", "Не третий, а первый", "Не второй, а нулевой",
                       "Не второй, а первый первый", "Не второй, а первый, я передумал"):
            with self.subTest(phrase=phrase):
                self.movie_request()
                await self.say(phrase)
                self.no_play()
        for action, denied in (("find", False), ("episode", False), ("play", True)):
            self.movie_request(action, require_explicit_play=denied)
            await self.say("Не второй, а первый")
            self.no_play()
        self.movie_request()
        self.a.store.db.execute("UPDATE context SET updated=updated-61 WHERE device=?", ("speaker",))
        await self.say("Не второй, а первый")
        self.no_play()
        self.movie_request()
        self.s = self.session("B")
        await self.say("Не второй, а первый")
        self.no_play()

    async def test_uncertain_reply_disarms_correction_and_bare_number(self):
        for phrase in ("Не второй, а первый...", "Не первый а второй…", "Город?", "Город", "Третий",
                       "Можно не второй, а первый"):
            with self.subTest(phrase=phrase):
                self.movie_request()
                await self.say(phrase)
                self.assertTrue(self.a.store.context("speaker").get("require_explicit_play"))
                await self.say("Не первый, а второй")
                await self.say("Второй")
                self.no_play()
        await self.say("Включи второй вариант")
        self.tv.execute.assert_awaited_once()
        self.assertEqual(self.tv.execute.await_args.args[0].item_id, "2")

    async def test_correction_requires_explicit_play(self):
        self.movies()
        self.assertIn("?", await self.say("Первый?"))
        self.no_play()
        self.assertIn("?", await self.say("Не первый, а второй"))
        self.assertTrue(self.listen)
        self.no_play()
        await self.say("Второй")
        self.no_play()
        await self.say("Включи второй")
        self.tv.execute.assert_awaited_once()
        self.assertEqual(self.tv.execute.await_args.args[0].item_id, "2")

    async def test_duplicate_titles_do_not_touch_the_queue_until_choice(self):
        old = self.m.sessions["speaker"] = Session("list", "Было")
        response = await self.say("Поставь песню Сильный дождь")
        self.assertIn("Осень", response)
        self.assertIn("Весна", response)
        self.assertTrue(self.listen)
        self.assertIs(self.m.sessions["speaker"], old)
        self.no_play()
        await self.say("Вторую давай")
        self.assertEqual(self.m.sessions["speaker"].current.id, "12")
        self.assertEqual(self.m.play_directives.await_args.args[2].id, "12")
        self.m.wait_playback_started.assert_awaited_once()
        await self.say("Первую")
        self.m.play_directives.assert_awaited_once()
        self.m._search_all.assert_awaited_once()
        self.weather.assert_not_awaited()

    async def test_explicit_artist_resolves_only_one_song_without_a_second_query(self):
        await self.say("Включи песню Сильный дождь")
        await self.say("Давай Весна")
        self.assertEqual(self.m.play_directives.await_args.args[2].id, "12")
        self.m._search_all.assert_awaited_once()
        self.weather.assert_not_awaited()

    async def test_song_selection_cannot_survive_refusal_expiry_or_cancel(self):
        for action in ("я передумала", "ни одну, не хочу", "cancel", "expiry", "foreign"):
            await self.say("Включи трек Сильный дождь")
            if action == "cancel":
                await self.cancel(self.s)
            elif action in ("expiry", "foreign"):
                sid, expiry, *rest = self.s._song_offer
                self.s._song_offer = (sid if action == "expiry" else "B",
                                      time.monotonic() - 1 if action == "expiry" else expiry, *rest)
            else:
                await self.say(action)
            await self.say("Первую")
            self.no_play()
            self.assertIsNone(self.s._song_offer)
        self.weather.assert_not_awaited()

    async def test_song_choice_does_not_sum_numbers_or_launch_on_a_question(self):
        for reply in ("Вторую?", "Не вторую, а первую", "Первую первую"):
            await self.say("Включи песню Сильный дождь")
            await self.say(reply)
            self.no_play()
        await self.say("Включи первую")
        self.assertEqual(self.m.play_directives.await_args.args[2].id, "11")

    async def test_volume_skips_music_and_tv_catalogues(self):
        for active in (True, False):
            self.tv.active_for = Mock(return_value=active)
            await self.say("Поставь громкость на шестьдесят процентов")
            self.assertEqual([a["payload"]["new_percent_level"] for a in self.actions], [60])
            await self.say("Не тише, а громче")
            self.assertEqual([a["name"] for a in self.actions], ["sound_louder"])
            await self.say("Не громче, а тише?")
            self.no_play()
        self.m._search_all.assert_not_awaited()

    async def test_return_needs_a_matching_fresh_pause(self):
        self.m.sessions["speaker"] = Session("list", "Очередь", queue=[TrackInfo("11", "А", "Б", 30, "")], pos=0)
        state = self.m.player_states["speaker"] = {"PlayerState": "Paused", "CurrentlyPlaying": {"StreamId": "11"}}
        self.s._note_player_state(state)
        self.s._last_player_state_at -= 1000
        self.assertIn("?", await self.say("Я вернулась, давай дальше"))
        self.no_play()
        self.s._note_player_state(state)
        await self.say("Я вернулась, давай дальше")
        self.m.play_directives.assert_awaited_once()
