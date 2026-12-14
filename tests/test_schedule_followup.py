"""Synthetic turns through the voice session, checking stored jobs and device adapters."""
from datetime import datetime
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from tests import test_voice_intent as voice
from tests.test_spoken_everyday import no_plan

TZ = ZoneInfo("Europe/Moscow")


class ScheduleFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.VoiceIntentTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.s = self.fx.session
        self.store = self.fx.f.a.store
        self.s.svc.dialog._tokens = no_plan
        self.s.svc.dialog._primary_retry_at = 0
        self.seq = 0

    async def asyncTearDown(self):
        self.s._music_command.assert_not_awaited()
        self.s.svc.vacuum.execute.assert_not_awaited()
        self.s.svc.lotok.clean.assert_not_awaited()
        self.assertFalse(self.fx.f.control_writes())
        self.assertFalse(self.fx.played)

    async def say(self, text, ref=None):
        self.seq += 1
        self.s.spoken.clear()
        await self.s._answer(ref or f"r{self.seq}", f"q{self.seq}", self.seq, text)
        return self.fx.f.said()

    def jobs(self):
        return [dict(row) for row in self.store.db.execute("SELECT * FROM jobs ORDER BY id")]

    async def silence(self):
        self.s.send_json = AsyncMock()
        req = SimpleNamespace(ref="empty", request_id="q", sequence_number=50, stream_id=1,
            partial_no=0, wake_ack=False, spotter_validation=False, decoder=SimpleNamespace(pcm=bytes(160000)),
            detector=SimpleNamespace(speech_started=False, has_speech=lambda: False,
                                     speech_only=lambda pcm: pcm, duration_ms=5000))
        await self.s._process_voice(req, "client_no_speech")
        self.assertFalse(self.s.send_json.await_args.args[0]["directive"]["payload"]["voice_response"]["should_listen"])

    async def test_exact_target_and_shift_direction(self):
        await self.say("Таймер чай на пять минут")
        await self.say("Таймер яйца на десять минут")
        original, egg = self.jobs()
        for text, seconds in (
            ("На полчаса позже", 1800), ("На пять минут пораньше", -300),
            ("Перенеси его на четверть часа позже", 900), ("Добавь ещё пару минут", 120),
            ("Сократи на две с половиной минуты", -150), ("Ещё минуту с половиной", 90),
            ("Продли на час с четвертью", 4500), ("Сдвинь на пятнадцать секунд раньше", -15),
            ("На три минуты попозже", 180), ("Давай пораньше на пять минут", -300), ("Минус одна минута", -60),
        ):
            with self.subTest(text=text):
                before = self.jobs()[1]["due"]
                reply = await self.say(text)
                self.assertEqual(len(self.jobs()), 2)
                untouched, changed = self.jobs()
                self.assertEqual(original, untouched)
                self.assertEqual((egg["id"], "яйца"), (changed["id"], changed["label"]))
                self.assertEqual(before + seconds, changed["due"], reply)
        self.assertFalse(self.fx.model)

    async def test_replace_duration_instead_of_adding(self):
        for start, reply, seconds in (
            ("Таймер на пять минут", "Нет, лучше на семь", 420),
            ("Таймер на две минуты", "Точнее, на десять секунд", 10),
            ("Таймер на двадцать секунд", "Вернее, на тридцать", 30),
            ("Таймер на четверть часа", "Лучше на полминуты", 30),
            ("Напомни через десять минут перезвонить", "Нет, лучше через двадцать", 1200),
            ("Напомни через пять минут про чай", "Нет, лучше на десять", 600),
            ("Напомни через час проверить почту", "Давай через полчаса", 1800),
            ("Напомни мне через полчаса вынуть пирог", "Нет, через пару минут", 120),
        ):
            with self.subTest(phrase=reply):
                await self.say(start)
                before = self.jobs()
                await self.say(reply)
                self.assertEqual(before[:-1], self.jobs()[:-1])
                row = self.jobs()[-1]
                for field in ("id", "kind", "created", "label", "status"):
                    self.assertEqual(row[field], before[-1][field])
                self.assertAlmostEqual(row["due"]-time.time(), seconds, delta=2)
        self.assertFalse(self.fx.model)

    async def test_wall_clock_keeps_day_and_subject(self):
        for start, correction, hm in (
            ("Разбуди завтра в семь утра", "Нет, в полвосьмого утра", "07:30"),
            ("Напомни завтра в девять забрать ключи", "Точнее, в 11:15", "11:15"),
            ("Напомни завтра в шесть утра про чай", "Лучше без четверти восемь утра", "07:45"),
            ("Разбуди послезавтра в восемь утра", "Перенеси на девять вечера", "21:00"),
        ):
            with self.subTest(phrase=correction):
                await self.say(start)
                original = self.jobs()[-1]
                await self.say(correction)
                row = self.jobs()[-1]
                self.assertEqual(row["id"], original["id"])
                self.assertEqual(row["label"], original["label"])
                due = datetime.fromtimestamp(row["due"], TZ)
                self.assertEqual(due.date(), datetime.fromtimestamp(original["due"], TZ).date())
                self.assertEqual(due.strftime("%H:%M"), hm)

    async def test_read_only_then_change(self):
        await self.say("Напомни через десять минут проверить чай")
        before = self.jobs()
        for text in ("А сколько осталось?", "Когда сработает?", "Во сколько напомнишь?"):
            self.assertIn("проверить чай", await self.say(text))
            self.assertEqual(before, self.jobs())
        await self.say("Передвинь на пять минут позже")
        self.assertEqual(self.jobs()[0]["due"], before[0]["due"]+300)

    async def test_deadline_is_not_a_countdown(self):
        for start, questions, expected in (
            ("Разбуди завтра в семь утра", ("А во сколько разбудишь?", "На сколько стоит будильник?",
                                            "Когда он прозвенит?"), "завтра в семь часов"),
            ("Напомни завтра в восемь утра забрать ключи", ("Когда напомнишь?", "Во сколько напомнишь?",
                                                           "Когда сработает?"), "завтра в восемь часов"),
        ):
            await self.say(start)
            before = self.jobs()
            for question in questions:
                with self.subTest(question=question):
                    self.assertIn(expected, await self.say(question))
                    self.assertEqual(self.jobs(), before)
            self.assertIn("Осталось", await self.say("А сколько времени осталось?"))
            self.assertEqual(self.jobs(), before)
        await self.say("Таймер чай на пять минут")
        self.assertIn("сработает", await self.say("Когда закончится?"))
        await self.say("Приостанови таймер чай")
        paused = self.jobs()
        self.assertEqual(paused[-1]["status"], "paused")
        self.assertIn("на паузе", await self.say("Когда он сработает?"))
        self.assertEqual(self.jobs(), paused)
        self.assertFalse(self.fx.model)

    async def test_no_mutation_for_ambiguous_or_retracted_requests(self):
        for text in ("Ещё пять минут?", "На десять минут позже?", "Нет, лучше на ноль",
                     "На десять минут позже, нет, не надо", "Еще пять минут но не надо",
                     "Добавь ещё пять минут или десять", "Еще две три минуты",
                     "Нет, лучше на минус пять минут", "Нет, потом", "Лучше на двадцать…",
                     "Ещё пять минут, если я попрошу", "Продли на пять минут?",
                     "Сократи на полчаса", "Сократи таймер на полчаса",
                     "Сократи таймер на пять минут?", "Нет, на час или на два"):
            with self.subTest(text=text):
                await self.say("Таймер на десять минут")
                before = self.jobs()
                await self.say(text)
                self.assertEqual(self.jobs(), before)

    async def test_followup_requires_current_unchanged_target(self):
        for change in ("different dialog", "late", "silence", "new topic", "note", "edited", "paused", "cancelled", "other time"):
            with self.subTest(change=change):
                await self.say("Таймер на десять минут")
                row = self.jobs()[-1]
                if change == "different dialog":
                    self.s.session_id += "-other"
                elif change == "late":
                    ctx = self.store.context("speaker")
                    self.store.set_context("speaker", **{**ctx, "ts": ctx["ts"] - 61})
                elif change == "silence":
                    await self.silence()
                elif change == "new topic":
                    await self.say("Который час?")
                elif change == "note":
                    await self.say("Запиши заметку на пять минут позже")
                elif change == "edited":
                    self.store.update_job(row["id"], "speaker", label="изменено")
                elif change == "other time":
                    self.store.update_job(row["id"], "speaker", due=row["due"] + 20)
                else:
                    self.store.update_job(row["id"], "speaker", status=change)
                before = self.jobs()
                await self.say("Ещё пять минут")
                self.assertEqual(before, self.jobs())

    async def test_idempotence_is_per_delivery_not_per_phrase(self):
        await self.say("Таймер чай на пять минут")
        due = self.jobs()[0]["due"]
        for ref, delta in (("x", 120), ("x", 120), ("y", 240), ("x", 240)):
            await self.say("Еще две минуты", ref=ref)
            self.assertEqual(self.jobs()[0]["due"], due + delta)

    async def test_pause_is_preserved(self):
        await self.say("Таймер чай на десять минут")
        await self.say("Приостанови таймер чай")
        before = self.jobs()[0]["remaining"]
        await self.say("Ещё три минуты")
        after = self.jobs()[0]
        self.assertEqual(after["status"], "paused")
        self.assertEqual(after["remaining"], before + 180)
        await self.say("Продолжи таймер чай")
        self.assertAlmostEqual(self.jobs()[0]["due"] - time.time(), before + 180, delta=2)

    async def test_no_implicit_edits_for_devices_or_recurrences(self):
        for text in ("Выключи телевизор через час", "Останови музыку через час",
                     "Разбуди меня каждый день в семь утра", "Напомни по будням в девять про чай"):
            with self.subTest(text=text):
                count = len(self.jobs())
                await self.say(text)
                before = self.jobs()
                self.assertEqual(len(before), count+1)
                await self.say("Еще пять минут")
                await self.say("На полчаса позже")
                self.assertEqual(before, self.jobs())

    async def test_contrast_corrects_only_matching_target(self):
        await self.say("Напомни через десять минут перезвонить")
        await self.say("Не через десять, а через двадцать")
        self.assertAlmostEqual(self.jobs()[0]["due"] - time.time(), 1200, delta=2)
        original = self.jobs()
        await self.say("Не через пять минут, а через пятнадцать")
        self.assertEqual(self.jobs(), original)
        await self.say("Разбуди завтра в семь утра")
        before = self.jobs()
        await self.say("Не в восемь утра, а в девять утра")
        self.assertEqual(self.jobs(), before)
        await self.say("Нет, не в семь, а в полвосьмого утра")
        self.assertEqual(self.jobs()[1]["due"], before[1]["due"] + 1800)

    async def test_contrast_checks_original_seconds_not_elapsed_time(self):
        await self.say("Таймер на сорок секунд")
        original = self.jobs()
        self.assertIn("не совпало", await self.say("Не на пять секунд а на десять секунд"))
        self.assertEqual(self.jobs(), original)
        await self.say("Не на сорок секунд, а на одну минуту")
        self.assertAlmostEqual(self.jobs()[0]["due"] - time.time(), 60, delta=1)
        await self.say("Не на минуту, а на полторы минуты")
        self.assertAlmostEqual(self.jobs()[0]["due"] - time.time(), 90, delta=1)

    async def test_concurrent_edit_wins(self):
        await self.say("Таймер чай на пять минут")
        row = self.jobs()[0]
        self.store.update_job(row["id"], "speaker", due=row["due"] + 11)
        self.assertFalse(self.store.retime(row, time.time()+300, 300))
        self.assertEqual(self.jobs()[0]["due"], row["due"]+11)

    async def test_whole_media_denial_closes_offer(self):
        self.s.svc.music.has_exact_catalog_title.return_value = True
        for text in ("Только не включай", "Пока ничего не запускай", "Давай пока не включай",
                     "Не надо ничего включать", "Ничего не воспроизводи"):
            with self.subTest(text=text):
                self.assertIn("в Эмби или музыку", await self.say("Включи Форсаж"))
                self.assertIn("ничего не меняю", await self.say(text))
                self.assertIsNone(self.s._media_domain_offer)
                await self.say("Фильм")
