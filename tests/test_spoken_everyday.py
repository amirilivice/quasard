"""Synthetic final transcripts through the voice session and temporary SQLite store."""
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from alice_server.assistant_time import when
from tests import test_voice_intent as voice

TZ = ZoneInfo("Europe/Moscow")


async def no_plan(*args, **kwargs):
    yield '{"steps":[]}'


class ConversationalRequests(unittest.IsolatedAsyncioTestCase):
    async def check_dialog(self, expected, turns):
        fx = voice.VoiceIntentTests()
        await fx.asyncSetUp()
        session, service, store = fx.session, fx.session.svc, fx.f.a.store
        try:
            session.send_json = AsyncMock()
            service.recognizer = SimpleNamespace(transcribe=AsyncMock())
            service.dialog._tokens = no_plan
            service.dialog._primary_retry_at = 0
            service.emby.tv.power_off = AsyncMock(return_value=True)
            service.emby.tv.power_on = AsyncMock(return_value=True)
            if fx.f.a.memory.embedder is not None:
                fx.f.a.memory.embedder.embed = AsyncMock(return_value=None)
            for i, turn in enumerate(turns):
                session.spoken.clear()
                service.recognizer.transcribe.return_value = turn
                req = SimpleNamespace(ref=f"r{i}", request_id=f"q{i}", sequence_number=i,
                    stream_id=1, partial_no=0, wake_ack=False, spotter_validation=False,
                    detector=SimpleNamespace(speech_started=True, speech_only=lambda pcm: pcm, duration_ms=1100),
                    decoder=SimpleNamespace(pcm=bytes(35200)))
                await session._process_voice(req, "vad")
                if i < len(turns) - 1:
                    self.assertFalse(store.jobs("speaker"))
            self.assertEqual(service.recognizer.transcribe.await_count, len(turns))
            service.vacuum.execute.assert_not_awaited()
            service.lotok.clean.assert_not_awaited()
            service.emby.tv.power_off.assert_not_awaited()
            if expected != "film":
                service.emby.tv.power_on.assert_not_awaited()
                service.emby.tv.ensure_emby.assert_not_awaited()
                service.emby.tv.restart_emby.assert_not_awaited()
                self.assertFalse(fx.f.control_writes())
                self.assertFalse(fx.played)
            else:
                self.assertEqual(fx.played, ["fast2001"])
                self.assertEqual(len(fx.f.control_writes()), 1)
            if expected.startswith("music:"):
                session._music_command.assert_awaited_once()
                self.assertEqual(session._music_command.await_args.args[1:], (expected.split(":")[1], ""))
            else:
                session._music_command.assert_not_awaited()
            if expected != "none":
                self.assertFalse(fx.model)
            if expected == "read":
                self.assertIn("Список покупок пуст", fx.f.said())
            if expected == "offer":
                self.assertIn("Поставить будильник", fx.f.said())
                self.assertEqual(store.context("speaker").get("pending"), "alarm_confirm")
            for kind in ("shopping", "note", "todo"):
                values = expected[len(kind)+1:].split(",") if expected.startswith(kind + ":") else []
                self.assertEqual([r["title"] for r in store.items("speaker", kind)], values)
            self.assertFalse(store.memories("speaker"))
            jobs = store.jobs("speaker")
            kind, _, value = expected.partition(":")
            if kind not in ("timer", "reminder", "alarm"):
                self.assertFalse(jobs)
                return
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job["kind"], kind)
            if kind == "alarm":
                due, now = (datetime.fromtimestamp(job[key], TZ) for key in ("due", "created"))
                self.assertEqual((due.date() - now.date()).days, 1)
                self.assertEqual(due.strftime("%H:%M"), value)
                self.assertEqual(job["label"], "Пора вставать")
            else:
                secs, _, label = value.partition(":")
                self.assertAlmostEqual(job["due"] - job["created"], int(secs), delta=1)
                self.assertEqual(job["label"], label or "таймер")
        finally:
            await fx.f.a.close()
            fx.f.tmp.cleanup()

    async def test_spoken_examples(self):
        lines = Path(__file__).with_name("spoken_examples.txt").read_text(encoding="utf-8").splitlines()
        with patch("alice_server.uniproxy._speaker_female", return_value=False):
            for line in lines:
                if not line or line.startswith("#"):
                    continue
                want, *turns = line.split("|")
                with self.subTest(dialog=turns):
                    await self.check_dialog(want, turns)

    async def test_alarm_offer_expires_on_delay_dialog_change_or_silence(self):
        for why in ("delay", "dialog", "silence", "new request"):
            fx = voice.VoiceIntentTests()
            await fx.asyncSetUp()
            self.addCleanup(fx.f.tmp.cleanup)
            self.addAsyncCleanup(fx.f.a.close)
            self.assertIn("Поставить будильник", await fx.say("Мне нужно встать завтра в восемь утра"))
            store = fx.f.a.store
            session = fx.session
            if why == "delay":
                ctx = store.context("speaker")
                store.set_context("speaker", **{**ctx, "ts": ctx["ts"] - 61})
            elif why == "dialog":
                session.session_id = "new"
            elif why == "silence":
                session.send_json = AsyncMock()
                req = SimpleNamespace(ref="r", request_id="q", sequence_number=1,
                    stream_id=1, partial_no=0, wake_ack=False, spotter_validation=False,
                    detector=SimpleNamespace(speech_started=False, has_speech=lambda: False,
                                             speech_only=lambda pcm: pcm, duration_ms=5000),
                    decoder=SimpleNamespace(pcm=bytes(160000)))
                await session._process_voice(req, "client_no_speech")
            else:
                await fx.say("Мои заметки")
            await fx.say("Да")
            self.assertFalse(store.jobs("speaker"), why)

    def test_clock_across_month_end_and_all_reference_hours(self):
        now = datetime(2032, 1, 31, 23, 58, tzinfo=TZ)
        ordinals = "первого второго третьего четвёртого пятого шестого седьмого восьмого девятого десятого одиннадцатого двенадцатого"
        for hour, word in enumerate(ordinals.split()):
            for phrase, minute in (("пол" + word, 30), ("четверть " + word, 15),
                                   ("десять минут " + word, 10), (f"без пяти {hour+1}", 55)):
                for part, offset in (("утра", 0), ("дня", 12)):
                    due, rec, label = when(f"завтра в {phrase} {part} забрать заказ", now.timestamp())
                    self.assertEqual(datetime.fromtimestamp(due, TZ), datetime(2032, 2, 1, hour+offset, minute, tzinfo=TZ))
                    self.assertEqual((rec, label), ({}, "забрать заказ"))
