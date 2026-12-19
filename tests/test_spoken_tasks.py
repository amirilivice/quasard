"""Synthetic speech entry and persisted effects for task clarifications."""
import time
import unittest
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from alice_server.assistant_time import duration, say_duration, when
from tests import test_voice_intent as fixture


class SpokenTaskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.v = fixture.VoiceIntentTests()
        self.v.addCleanup, self.v.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.v.asyncSetUp()
        self.say = self.v.say
        self.store = self.v.f.a.store
        if self.v.f.a.memory.embedder is not None:
            self.v.f.a.memory.embedder.embed = AsyncMock(return_value=None)

    async def asyncTearDown(self):
        self.v.f.emby.execute.assert_not_called()
        self.v.session._music_command.assert_not_called()
        self.v.session.svc.vacuum.execute.assert_not_called()
        self.v.session.svc.lotok.clean.assert_not_called()
        self.assertEqual(self.v.f.control_writes(), [])

    def tasks(self):
        return [(r["kind"], r["label"], round(r["due"] - r["created"]))
                for r in self.store.jobs("speaker")]

    def notes(self):
        return [r["title"] for r in self.store.items("speaker", "note")]

    def pending(self):
        return self.store.context("speaker").get("pending")

    def test_duration_grammar_depends_on_preposition(self):
        self.assertEqual(say_duration(61), "одна минута одна секунда")
        self.assertEqual(say_duration(90, accusative=True), "одну минуту тридцать секунд")
        self.assertEqual(say_duration(21 * 60 + 1, accusative=True), "двадцать одну минуту одну секунду")
        self.assertEqual(say_duration(671, accusative=True), "одиннадцать минут одиннадцать секунд")

    async def test_duration_is_spoken_without_repeating_timer(self):
        started = await self.say("Таймер на три с половиной минуты")
        self.assertIn("Таймер на ", started)
        self.assertNotIn("таймер таймер", started.lower())
        job = self.store.jobs("speaker")[0]
        self.assertEqual(self.v.f.a.render(job, job["due"]), "Таймер закончился.")
        named = {**job, "label": "чай"}
        self.assertEqual(self.v.f.a.render(named, job["due"]), "Таймер чай закончился.")
        self.assertIn("Таймер на паузе", await self.say("Приостанови таймер"))

    async def test_fractional_time_answers_and_standalone(self):
        for phrase in ("Поставь таймер на три с половиной минуты", "Напомни через четверть часа проверить почту"):
            await self.say(phrase)
        for request, answer in (
            ("Поставь таймер", "Давай на три с половиной минуты"),
            ("Напомни забрать посылку", "Давай через четверть часа"),
            ("Таймер", "Две с половиной минуты"),
            ("Таймер на 20 минут, нет, на", "Тогда лучше на четверть часа"),
        ):
            await self.say(request)
            await self.say(answer)
        self.assertCountEqual(self.tasks(), [("timer", "таймер", 210), ("timer", "таймер", 210),
                                             ("timer", "таймер", 150), ("timer", "таймер", 900),
                                             ("reminder", "проверить почту", 900),
                                             ("reminder", "забрать посылку", 900)])
        self.assertFalse(self.v.model)

    async def test_new_timer_replaces_each_kind_of_reminder_prompt(self):
        for prompt in ("Напомни забрать посылку", "Напомни через час"):
            await self.say(prompt)
            await self.say("Лучше поставь таймер на две минуты")
            self.assertIsNone(self.pending())
        self.assertEqual(self.tasks(), [("timer", "таймер", 120)] * 2)
        self.assertFalse(self.v.model)

    async def test_uncertain_or_negative_time_cannot_reactivate_an_offer(self):
        for answer in ("Давай не надо", "Лучше не ставь таймер на две минуты",
                       "Давай на три с половиной минуты, нет, отбой", "Тогда лучше на три минуты?",
                       "Лучше поставь таймер на две минуты, нет, не надо"):
            with self.subTest(answer=answer):
                await self.say("Напомни забрать заказ")
                await self.say(answer)
                self.assertIsNone(self.pending())
                await self.say("Давай через четверть часа")
                self.assertFalse(self.tasks())
        await self.say("Поставь таймер")
        self.v.session.session_id += "x"
        await self.say("Давай на три с половиной минуты")
        self.assertFalse(self.tasks())

    async def test_incomplete_fraction_needs_units_not_a_clock(self):
        for phrase in ("Таймер на три", "Поставь таймер на семь с половиной", "Таймер на 3.5"):
            await self.say(phrase)
            self.assertFalse(self.tasks(), phrase)
            self.assertTrue(self.pending(), phrase)
            await self.say("Отмена")
        await self.say("Поставь таймер")
        await self.say("Давай на пять с половиной")
        self.assertFalse(self.tasks())
        self.assertTrue(self.pending())
        await self.say("На пять с половиной минут")
        self.assertEqual(self.tasks(), [("timer", "таймер", 330)])

    async def test_unambiguous_interval_and_word_order(self):
        for phrase, seconds in (
            ("На три минуты таймер установи, пожалуйста", 180),
            ("Засеки полторы минуты", 90),
            ("Засеки мне 1 минуту 20 секунд", 80),
            ("Таймер на час с четвертью", 4500),
        ):
            with self.subTest(phrase=phrase):
                before = {r["id"] for r in self.store.jobs("speaker")}
                now = time.time()
                await self.say(phrase)
                new = [r for r in self.store.jobs("speaker") if r["id"] not in before]
                self.assertEqual([(r["kind"], r["label"]) for r in new], [("timer", "таймер")])
                self.assertAlmostEqual(new[0]["due"] - now, seconds, delta=1)
        self.assertFalse(self.v.model)

    async def test_incomplete_or_reported_interval_does_nothing(self):
        for phrase in ("Она сказала засеки две минуты", "Как на две минуты таймер поставить?",
                       "Через пять минут не напомни про чай", "Не засекай пять минут",
                       "На две минуты таймер поставь, нет, не надо",
                       "Напомни через пять минут, нет, через", "Напомни через час, нет, передумал"):
            await self.say(phrase)
            self.assertEqual(self.tasks(), [], phrase)
            self.assertIsNone(self.pending(), phrase)

    async def test_corrected_reminder_and_leading_time(self):
        await self.say("Напомни мне через семь минут, нет, через двенадцать минут проверить плиту")
        await self.say("Через полчаса напомни мне про чай")
        self.assertCountEqual(self.tasks(), [("reminder", "проверить плиту", 720),
                                             ("reminder", "про чай", 1800)])
        self.assertFalse(self.v.model)

    async def test_withdrawal_clears_only_the_unfinished_request(self):
        await self.say("Таймер на полчаса")
        first = self.store.jobs("speaker")
        for request, denial, late in (
            ("Поставь таймер", "Да нет, передумала", "На три минуты"),
            ("Напомни забрать зонт", "Не надо, я уже забрал", "Через час"),
            ("Напомни через десять минут", "Нет, спасибо", "Проверить суп"),
            ("Создай заметку", "Я передумал", "Купить воду"),
        ):
            with self.subTest(request=request):
                await self.say(request)
                self.assertTrue(self.pending())
                await self.say(denial)
                self.assertIsNone(self.pending())
                await self.say(late)
                self.assertEqual(self.store.jobs("speaker"), first)
                self.assertFalse(self.notes())

    async def test_retraction_after_content_cannot_be_a_label(self):
        for phrase in ("Ничего не надо, я уже закончил", "Проверить суп, нет, не надо"):
            with self.subTest(phrase=phrase):
                await self.say("Напомни через полчаса")
                await self.say(phrase)
                self.assertIsNone(self.pending())
                self.assertFalse(self.tasks())

    async def test_bare_number_does_not_turn_into_an_alarm(self):
        await self.say("Таймер")
        await self.say("Пять")
        self.assertFalse(self.tasks())

    async def test_time_correction_keeps_prior_subject(self):
        await self.say("Напомни через десять минут выключить плиту, нет, через двадцать минут")
        self.assertEqual(self.tasks(), [("reminder", "выключить плиту", 1200)])

    async def test_timer_repair_replaces_unanswered_reminder(self):
        await self.say("Напомни через 7 минут")
        self.assertEqual(self.pending(), "schedule_label")
        await self.say("Таймер на 5 минут нет на")
        self.assertFalse(self.tasks())
        await self.say("На 2 минуты пожалуйста")
        self.assertEqual(self.tasks(), [("timer", "таймер", 120)])
        self.assertIsNone(self.pending())
        self.assertFalse(self.v.model)

    async def test_new_request_is_neither_a_label_nor_a_time(self):
        await self.say("Напомни вынести мусор")
        await self.say("Поставь таймер на четыре минуты")
        await self.say("Напомни через полчаса")
        await self.say("Запиши заметку: не надо покупать хлеб")
        self.assertEqual(self.tasks(), [("timer", "таймер", 240)])
        self.assertEqual(self.notes(), ["не надо покупать хлеб"])
        self.assertIsNone(self.pending())

    async def test_cross_dialog_and_late_answers_cannot_write(self):
        for phrase, late in (("Напомни про чай", "Через час"),
                             ("Напомни через час", "Вынести мусор"),
                             ("Создай заметку", "Завтра забрать ключи")):
            for changed in ("dialog", "age"):
                with self.subTest(phrase=phrase, changed=changed):
                    await self.say(phrase)
                    ctx = self.store.context("speaker")
                    self.assertEqual(ctx["dialog"], self.v.session.session_id)
                    if changed == "dialog":
                        self.v.session.session_id += "x"
                    else:
                        ctx["ts"] -= 61
                        self.store.set_context("speaker", **ctx)
                    await self.say(late)
                    self.assertIsNone(self.pending())
                    self.assertFalse(self.notes())
                    self.assertFalse(self.tasks())

    async def test_dictated_reminder_is_a_literal_note(self):
        expected = []
        for utterance, body in (
            ("Запомни: напомни мне завтра в 9 утра забрать ключи", "напомни мне завтра в 9 утра забрать ключи"),
            ("Запомни напомни нам после обеда взять зонт", "напомни нам после обеда взять зонт"),
            ("Пожалуйста, запомни, напомни через час про чай", "напомни через час про чай"),
            ("Запомни, пожалуйста, «Напомни позвонить Алёне!»", "Напомни позвонить Алёне!"),
            ("Запомни — напомни про ужин и напомни через час выключить телевизор",
             "напомни про ужин и напомни через час выключить телевизор"),
        ):
            with self.subTest(utterance=utterance):
                self.v.session.spoken.clear()
                await self.v.session._answer(f"ref-{len(expected)}", "req", 1, utterance)
                self.assertIn("заметк", self.v.f.said().lower())
                expected.append(body)
                self.assertEqual(self.notes(), expected)
                self.assertFalse(self.tasks())
                self.assertFalse(self.store.memories("speaker"))
                self.assertIsNone(self.pending())
                self.assertFalse(self.v.model)

    async def test_dictation_preserves_names_that_sound_like_wake_words(self):
        expected = []
        for lead, body in (
            ("Я хочу запомнить, ", "напомни мне оплатить Яндекс Плюс"),
            ("Ну запомни, ", "напомни мне, что Алиса дома"),
            ("Запомни: ", "напомни мне, что Алиса сегодня у бабушки"),
            ("Запомни: ", "напомни мне оплатить Яндекс Плюс завтра"),
            ("Алиса, запомни, пожалуйста, ", "Напомни, что «Яндекс» и Алиса будут на встрече."),
            ("Слушай, Алиса, запомни ", "напомни завтра, Алиса, включи телевизор"),
        ):
            with self.subTest(body=body):
                await self.v.session._answer(f"names-{len(expected)}", "req", 1, lead + body)
                expected.append(body)
                self.assertEqual(self.notes(), expected)
                self.assertFalse(self.store.memories("speaker"))
                self.assertFalse(self.tasks())
                self.assertFalse(self.v.model)

    async def test_dictation_deduplicates_delivery_not_same_words(self):
        body = "Напомни, пожалуйста, в 18:30 взять «Ёлку» у Алёны!"
        utterance = "Запомни: " + body
        for ref in ("a", "a", "b"):
            await self.v.session._answer(ref, "req", 1, utterance)
        self.assertEqual(self.notes(), [body, body])
        self.v.session.session_id = "another-session"
        await self.v.session._answer("a", "req", 1, utterance)
        self.assertEqual(self.notes(), [body] * 3)
        self.assertFalse(self.store.memories("speaker"))
        self.assertFalse(self.tasks())
        self.assertFalse(self.v.model)

    async def test_repeated_delivery_cannot_cancel_a_new_prompt(self):
        phrase = "Запомни: напомни мне завтра в 9 утра забрать ключи"
        await self.v.session._answer("a", "req", 1, phrase)
        await self.v.session._answer("b", "req2", 2, "Напомни купить чай")
        self.assertEqual(self.pending(), "schedule_time")
        await self.v.session._answer("a", "req", 1, phrase)
        self.assertEqual(self.pending(), "schedule_time")
        self.assertEqual(self.notes(), ["напомни мне завтра в 9 утра забрать ключи"])
        self.assertFalse(self.store.memories("speaker"))
        self.assertFalse(self.tasks())

    async def test_dictation_respects_other_dialogs_and_scenario_drafts(self):
        for dialog, pending in (("elsewhere", "schedule_time"),
                                (self.v.session.session_id, "scenario_draft")):
            ctx = dict(dialog=dialog, pending=pending, ts=time.time())
            self.store.set_context("speaker", **ctx)
            await self.v.session._answer(pending, "req", 1, "Запомни: напомни купить чай")
            self.assertEqual(self.store.context("speaker"), ctx)
        self.assertEqual(self.notes(), ["напомни купить чай"] * 2)
        self.assertFalse(self.store.memories("speaker"))
        self.assertFalse(self.tasks())

    async def test_remember_facts_remain_in_memory(self):
        expected = []
        for utterance, body in (
            ("Запомни ключи в синем ящике", "ключи в синем ящике"),
            ("Запомни, что я буду дома в девять", "я буду дома в девять"),
            ("Запомни факт: завтра выходной", "завтра выходной"),
            ("Запомни: напоминания лежат в папке", "напоминания лежат в папке"),
        ):
            with self.subTest(utterance=utterance):
                await self.say(utterance)
                expected.append(("fact", body))
                self.assertCountEqual([(m["kind"], m["title"]) for m in self.store.memories("speaker")], expected)
                self.assertFalse(self.notes())
                self.assertFalse(self.tasks())
                self.assertFalse(self.v.model)

    async def test_declined_dictation_does_not_save_or_schedule_anything(self):
        for phrase in ("Не запомни: напомни мне через час позвонить",
                       "Пожалуйста, не запоминай, напомни мне завтра купить хлеб",
                       "Не надо запоминать: напомни через минуту выключить свет"):
            await self.say(phrase)
            self.assertFalse(self.notes(), phrase)
            self.assertFalse(self.store.memories("speaker"), phrase)
            self.assertFalse(self.v.model, phrase)
            self.assertFalse(self.tasks(), phrase)
            self.assertIsNone(self.pending(), phrase)

    async def test_dictated_reminder_cannot_answer_or_leave_an_old_time_prompt(self):
        await self.say("Напомни купить чай")
        self.assertEqual(self.pending(), "schedule_time")
        await self.say("Запомни: напомни через час купить кофе")
        self.assertIsNone(self.pending())
        await self.say("Через пять минут")
        self.assertEqual(self.notes(), ["напомни через час купить кофе"])
        self.assertFalse(self.store.memories("speaker"))
        self.assertFalse(self.tasks())
        await self.say("Напомни мне через десять минут купить кофе")
        self.assertEqual(self.tasks(), [("reminder", "купить кофе", 600)])
        self.assertEqual(self.notes(), ["напомни через час купить кофе"])
        self.assertFalse(self.store.memories("speaker"))

    async def test_dictation_memory_and_list_are_distinct(self):
        await self.say("Создай заметку")
        await self.say("Завтра в восемь заехать на почту")
        await self.say("Запиши в заметки: поставь таймер на три минуты, нет, не надо")
        await self.say("Запомни: напомни завтра в девять про встречу")
        self.assertEqual(self.notes(), ["завтра в восемь заехать на почту",
                                        "поставь таймер на три минуты, нет, не надо",
                                        "напомни завтра в девять про встречу"])
        self.assertFalse(self.store.memories("speaker"))
        await self.say("Запомни факт: напомни завтра в девять про встречу")
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT kind, title FROM memory")],
                         [("fact", "напомни завтра в девять про встречу")])
        self.assertIn("пуст", await self.say("Что у меня в списке покупок?"))
        await self.say("Добавь груши в покупки")
        self.assertIn("груши", await self.say("Что у меня в списке покупок?"))
        self.assertIn("таймер", await self.say("Какие у меня заметки про таймер?"))
        self.assertFalse(self.tasks())
        self.assertFalse(self.v.model)


class SpokenTimeTests(unittest.TestCase):
    def test_fractional_duration_and_explicit_clock_are_distinct(self):
        now = datetime(2030, 1, 15, 10, 20, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
        self.assertEqual(when("таймер на три с половиной минуты", now)[0], now + 210)
        self.assertEqual(when("таймер на два с половиной часа", now)[0], now + 9000)
        self.assertEqual(when("таймер на 12:00", now)[0], now + 6000)
        self.assertEqual(when("будильник на три", now)[0], now + 60000)
        for phrase in ("таймер на три", "таймер на три с половиной", "таймер на минус четверть часа"):
            self.assertIsNone(when(phrase, now)[0], phrase)

    def test_clock_rollover_and_quarter(self):
        tz = ZoneInfo("Europe/Moscow")
        now = datetime(2030, 1, 15, 10, 20, tzinfo=tz)
        for phrase, day, hour in (("сегодня в половине седьмого вечера", 15, 18),
                                  ("завтра в половине первого ночи", 16, 0),
                                  ("в половине второго дня", 15, 13)):
            due, rec, extra = when(phrase + " забрать заказ", now.timestamp())
            self.assertEqual(datetime.fromtimestamp(due, tz), datetime(2030, 1, day, hour, 30, tzinfo=tz))
            self.assertEqual((rec, extra), ({}, "забрать заказ"))
        self.assertEqual(duration("два часа с четвертью"), 8100)
