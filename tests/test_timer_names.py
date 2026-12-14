"""Timer naming, prohibitions, ambiguity and local acoustic verification."""
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np

from alice_server import timer_speech
from alice_server.asr import Recognizer
from alice_server.config import AsrCfg
from tests import test_schedule_followup as voice


class TimerNames(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.ScheduleFollowupTests()
        self.fx.addCleanup, self.fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.store, self.say = self.fx.store, self.fx.say
        self.now = time.time()
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        self.tea = self.store.add_job("speaker", "timer", "чай", self.now + 300)
        self.eggs = self.store.add_job("speaker", "timer", "яйца", self.now + 600)
        self.store.update_job(self.eggs, "speaker", status="paused", remaining=150)
        self.store.add_job("speaker", "alarm", "кофе", self.now + 30)
        self.store.add_job("other", "timer", "кофе", self.now + 10)
        self.before = self.fx.jobs()

    async def asyncTearDown(self):
        self.assertEqual(self.fx.jobs()[2:4], self.before[2:4])
        self.assertFalse(self.fx.fx.model)
        await self.fx.asyncTearDown()

    async def test_exact_name_then_new_name_and_duplicate_delivery(self):
        self.assertIn("кофе", await self.say("Переименуй таймер чай в кофе.", "same"))
        self.assertIn("уже обработала", await self.say("Переименуй таймер чай в кофе.", "same"))
        self.assertEqual(self.fx.jobs()[0], dict(self.before[0], label="кофе"))
        self.assertIn("пять минут", (await self.say("Сколько осталось на таймере кофе?")).lower())
        self.assertIn("нет", await self.say("Сколько осталось на таймере чай?"))

    async def test_paused_timer_retains_time_and_number(self):
        await self.say("Назови второй таймер завтрак")
        self.assertEqual(self.fx.jobs()[1], dict(self.before[1], label="завтрак"))
        self.assertIn("завтрак", await self.say("Как называется второй таймер?"))
        await self.say("Продолжи таймер завтрак")
        self.assertEqual(self.fx.jobs()[1]["due"], self.now + 150)

    async def test_compound_name_and_polite(self):
        await self.say("Пожалуйста, переименуй первый таймер в зеленый чай.")
        self.assertEqual(self.fx.jobs()[0], dict(self.before[0], label="зеленый чай"))
        self.assertIn("зеленый чай", await self.say("Назови имя первого таймера"))

    async def test_ambiguous_names_and_number_collision_never_create_pending_rename(self):
        for label in ("чай", "первый"):
            self.store.update_job(self.eggs, "speaker", label=label)
            before = self.fx.jobs()
            await self.say("Переименуй " + ("таймер чай" if label == "чай" else "первый таймер") + " в рис")
            self.assertEqual(before, self.fx.jobs())
            self.assertFalse(self.store.context("speaker").get("pending"))

    async def test_refuse_invalid_or_uncertain_names(self):
        for tail in ("в кофе?", "в кофе или сок", "в кофе и удали таймер", "в чай", "в яйца", "в первый",
                     "в 5", "в номер", "в на пять минут", "в кофе нет", "в стоп", "в кофе. Включи свет",
                     "в «кофе»", "в сок и чай", "в " + "а" * 49):
            with self.subTest(tail=tail):
                await self.say("Переименуй таймер чай " + tail)
                self.assertEqual(self.before, self.fx.jobs())
        for phrase in ("Переименуй таймер в обед", "Переименуй таймер рис в обед", "Переименуй все таймеры в обед"):
            await self.say(phrase)
            self.assertEqual(self.before, self.fx.jobs())

    async def test_timer_must_not_have_expired(self):
        self.store.update_job(self.tea, "speaker", due=self.now)
        await self.say("Переименуй таймер чай в суп")
        self.assertEqual(self.fx.jobs()[0]["label"], "чай")
        self.store.update_job(self.tea, "speaker", status="notifying")
        await self.say("Переименуй таймер чай в суп")
        self.assertEqual(self.fx.jobs()[0]["label"], "чай")

    async def test_rename_detects_other_timer_change(self):
        change = self.store.change_timers

        def race(*args, **kwargs):
            self.store.update_job(self.eggs, "speaker", label="кофе")
            return change(*args, **kwargs)

        with patch.object(self.store, "change_timers", side_effect=race):
            self.assertIn("изменился", await self.say("Переименуй таймер чай в кофе"))
        self.assertEqual(self.fx.jobs()[0], self.before[0])
        self.assertEqual(self.fx.jobs()[1]["label"], "кофе")

    async def test_do_not_mix_or_batch_name_writes(self):
        jobs = self.store.jobs("speaker", ("timer", "pomodoro"))
        with self.assertRaises(ValueError):
            self.store.change_timers("speaker", jobs, jobs, label="рис")
        with self.assertRaises(ValueError):
            self.store.change_timers("speaker", jobs, jobs[:1], status="cancelled", label="рис")
        self.assertEqual(self.fx.jobs(), self.before)

    async def test_read_only_case_endings(self):
        self.store.update_job(self.eggs, "speaker", label="паста")
        before = self.fx.jobs()
        self.assertIn("чай", await self.say("Сколько осталось на таймере для чая?"))
        self.assertIn("паста", await self.say("Сколько осталось на таймере для пасты?"))
        self.assertIn("чай", await self.say("Сколько осталось на таймере до чая?"))
        await self.say("Отмени таймер для чая")
        self.assertEqual(before, self.fx.jobs())

    async def test_refusal_with_read_only_tail(self):
        msg = await self.say("Не отменяй таймер чай, просто скажи, сколько осталось.")
        self.assertIn("пять минут", msg.lower())
        msg = await self.say("Не продлевай таймер чай, лучше покажи таймеры.")
        for name in ("чай", "яйца"):
            self.assertIn(name, msg)
        await self.say("Не отменяй таймер чай, просто скажи сколько осталось и отмени таймер яйца")
        self.assertEqual(self.before, self.fx.jobs())

    async def test_prohibitions_end_pending_choice(self):
        for phrase in ("Не надо отменять таймер чай", "Отменять таймер чай не надо", "Не отменять таймер яйца.",
                       "Не нужно останавливать все таймеры", "Не останавливай таймер яйца",
                       "Не переименовывай таймер чай в кофе", "Переименовывать таймер чай в кофе не надо",
                       "Не надо переименовывать таймер чай", "Не трогай таймер чай", "Не поменяй таймер чай"):
            with self.subTest(phrase=phrase):
                await self.say("Отмени таймер")
                self.assertEqual(self.store.context("speaker").get("pending"), "timer_choice")
                self.assertIn("не меняю", await self.say(phrase))
                self.assertFalse(self.store.context("speaker").get("pending"))
                self.assertEqual(self.before, self.fx.jobs())

    async def test_declined_action_plus_question_can_omit_timer_noun(self):
        self.assertIn("пять минут", (await self.say("Не отменяй чай, просто скажи, сколько осталось")).lower())
        self.assertIn("сработает", await self.say("Не трогай таймер чай, скажи, когда он сработает"))
        self.assertEqual(self.fx.jobs(), self.before)

    async def test_name_ending_is_chosen_only_by_exact_word(self):
        for chosen in ("работа", "работы"):
            msg = await self.say("Назови второй таймер работы")
            self.assertIn("работа", msg)
            self.assertIn("работы", msg)
            ts = self.store.context("speaker")["ts"]
            for answer in ("первый", "да", "повтори"):
                self.clock.return_value += 1
                self.assertIn("работа", await self.say(answer))
                self.assertEqual(ts, self.store.context("speaker")["ts"])
                self.assertEqual(self.before, self.fx.jobs())
            await self.say(chosen)
            self.assertEqual(self.fx.jobs()[1], dict(self.before[1], label=chosen))
            self.store.update_job(self.eggs, "speaker", label="яйца")

    async def test_spoken_name_rejected_after_race_timeout_or_dialog_switch(self):
        for case in ("changed", "expired", "dialog"):
            await self.say("Назови второй таймер зарядки")
            ctx = self.store.context("speaker")
            if case == "changed":
                self.store.update_job(self.tea, "speaker", label="суп")
            elif case == "expired":
                self.clock.return_value += 200
            else:
                self.store.set_context("speaker", **dict(ctx, dialog="elsewhere"))
            before = self.fx.jobs()
            self.assertIn("изменился", await self.say("зарядка"))
            self.assertEqual(self.fx.jobs(), before)
            self.assertFalse(self.store.context("speaker").get("pending"))

    async def test_name_prompt_can_be_cancelled_or_replaced(self):
        for answer in ("Нет", "Не надо", "прогулка?", "Стоп", "первый таймер", "Как называется второй таймер?"):
            await self.say("Назови второй таймер прогулки")
            await self.say(answer)
            self.assertEqual(self.before, self.fx.jobs())
            self.assertFalse(self.store.context("speaker").get("pending"))
        await self.say("Назови второй таймер прогулки")
        await self.say("Переименуй второй таймер в макароны")
        self.assertEqual(self.fx.jobs()[1], dict(self.before[1], label="макароны"))

    async def test_dictated_prohibition_is_data(self):
        await self.say("Запиши заметку не отменяй таймер чай просто скажи сколько осталось")
        self.assertIn("не отменяй таймер чай", self.store.items("speaker", "note")[0]["title"].lower())
        self.assertEqual(self.before, self.fx.jobs())


class LocalRetry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rec = Recognizer(AsrCfg(engine="google"))
        self.rec._transcribe_google = Mock(side_effect=AssertionError)
        self.rec._transcribe_openai = Mock(side_effect=AssertionError)
        self.rec._transcribe_local = Mock()
        self.store = Mock()
        self.store.jobs.return_value = [{"label": "чай"}, {"label": "яйца"}]
        self.store.context.return_value = {}
        self.pcm = np.full(32000, .0003, np.float32)

    async def asyncTearDown(self):
        self.rec._transcribe_google.assert_not_called()
        self.rec._transcribe_openai.assert_not_called()

    async def hear(self, phrase):
        return await timer_speech.refine(self.rec, self.pcm, phrase, self.store, "speaker")

    async def test_two_acoustic_votes_and_equal_prefix(self):
        raw = "Добавь минуту к таймеру Yeti."
        full = "Добавь минуту к таймеру яйца."
        self.rec._transcribe_local.side_effect = [full, "Добавь минуту к таймеру я.", full]
        self.assertEqual(await self.hear(raw), full)
        self.assertEqual(self.rec._transcribe_local.call_count, 3)
        np.testing.assert_array_equal(self.pcm, np.full(32000, .0003, np.float32))
        self.store.jobs.assert_called_with("speaker", ("timer", "pomodoro"))

    async def test_veto_conflicts_uncertainty_and_incorrect_time(self):
        raw = "Добавь минуту к таймеру Yeti."
        full = "Добавь минуту к таймеру яйца."
        for bad in ("Отмени таймер яйца", "Не добавляй минуту к таймеру яйца", "Добавь минуту к таймеру чай",
                    "Добавь две минуты к таймеру яйца", full + "?", "", raw):
            self.rec._transcribe_local.side_effect = [full, full, bad]
            self.assertEqual(await self.hear(raw), raw)
        self.store.jobs.return_value.append({"label": "яйца"})
        self.rec._transcribe_local.side_effect = [full] * 3
        self.assertEqual(await self.hear(raw), raw)

    async def test_existing_foreign_or_unusual_names_never_rewritten(self):
        self.store.jobs.return_value.extend([{"label": "Yeti"}, {"label": "яса"}])
        for raw in ("Добавь минуту к таймеру Yeti.", "Приостанови таймер яса", "Отмени таймер хлеб",
                    "Не отменяй таймер хлеб", "Запиши заметку приостанови таймер хлеб",
                    "Включи песню нет меня таймер чай", "Приостанови таймер хлеб?", "Приостанови все таймеры",
                    "Добавь минуту к таймеру второй", "Приостанови таймер «яйца»"):
            self.assertEqual(await self.hear(raw), raw)
        self.store.context.return_value = {"pending": "note_text"}
        self.assertEqual(await self.hear("Приостанови таймер хлеб"), "Приостанови таймер хлеб")
        self.rec._transcribe_local.assert_not_called()

    async def test_negative_recovery_requires_same_target_and_prohibition(self):
        raw = "Нет меня таймер чай."
        for bad in ("Отмени таймер чай.", "Не отменяй таймер яйца.", "Не отменяй таймер чай и удали таймер."):
            self.rec._transcribe_local.return_value = bad
            self.assertEqual(await self.hear(raw), raw)
        self.rec._transcribe_local.return_value = "Не отменять таймер чай."
        self.assertEqual(await self.hear(raw), "Не отменять таймер чай.")
        self.store.jobs.assert_not_called()

    async def test_new_label_requires_two_decodes_and_identical_ordinal(self):
        for raw in ("Назови второй таймер зарядка", "Назови второй таймер работа"):
            for alternative in (raw, raw[:-1].replace("второй", "первый"), "Назови второй таймер каша"):
                self.rec._transcribe_local.side_effect = [raw[:-1], alternative]
                self.assertEqual(await self.hear(raw), raw)

    async def test_retry_failure_and_changed_snapshot(self):
        raw = "Приостанови таймер яса."
        self.rec._transcribe_local.side_effect = OSError("offline")
        self.assertEqual(await self.hear(raw), raw)
        self.rec._transcribe_local.side_effect = ["Приостанови таймер яйца."] * 3
        self.store.jobs.side_effect = [self.store.jobs.return_value, [{"label": "яйца"}]]
        self.assertEqual(await self.hear(raw), raw)
