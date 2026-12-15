"""Synthetic voice and authenticated panel requests. No real command transports."""
import time
import unittest
from unittest.mock import patch

from tests import test_assistant_panel as panel
from tests import test_schedule_followup as voice


class TimerControls(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fx = self.fx = voice.ScheduleFollowupTests()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        self.s = fx.s
        self.store = fx.store
        self.say = fx.say
        self.now = time.time()
        self.clock = patch("time.time", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.alarm = self.store.add_job("speaker", "alarm", "Чай", self.now + 120)
        self.other = self.store.add_job("kitchen", "timer", "чай", self.now + 45)
        self.protected = self.protected_jobs()
        # IDs deliberately differ from the announced order.
        self.eggs = self.store.add_job("speaker", "timer", "яйца", self.now + 600)
        self.tea = self.store.add_job("speaker", "timer", "чай", self.now + 300)

    def protected_jobs(self):
        return self.store.job(self.alarm, "speaker"), self.store.job(self.other, "kitchen")

    def job(self, jid):
        return self.store.job(jid, "speaker")

    async def asyncTearDown(self):
        self.assertEqual(self.protected_jobs(), self.protected)
        await self.fx.asyncTearDown()

    async def test_bare_continue_answers_resume_confirmation(self):
        await self.say("поставь все таймеры на паузу")
        confirm = await self.say("продолжу все таймеры")
        self.assertIn("Возобновить все таймеры на паузе?", confirm)
        await self.say("продолжи")
        self.assertEqual(self.job(self.eggs)["status"], "active")
        self.assertEqual(self.job(self.tea)["status"], "active")

    async def test_list_order_count_and_short_command(self):
        before = self.fx.jobs()
        self.assertIn("два таймера", await self.say("Сколько у меня таймеров?"))
        answer = await self.say("Покажи таймеры")
        self.assertLess(answer.index("чай"), answer.index("яйца"))
        self.assertIn("пять минут", answer)
        self.assertIn("десять минут", answer)
        self.assertEqual(before, self.fx.jobs())
        await self.say("Отмени только второй")
        self.assertEqual(self.job(self.eggs)["status"], "cancelled")
        self.assertEqual(self.job(self.tea)["status"], "active")

    async def test_repeat_and_select_named_timer(self):
        answer = await self.say("Продли таймер на полторы минуты")
        self.assertIn("Какой таймер", answer)
        self.assertEqual(answer, await self.say("Повтори варианты"))
        await self.say("Таймер чай")
        self.assertEqual(self.job(self.tea)["due"], self.now + 390)
        self.assertEqual(self.job(self.eggs)["due"], self.now + 600)
        await self.say("Добавь ещё минуту")
        self.assertEqual(self.job(self.tea)["due"], self.now + 450)

    async def test_order_and_duration_independent_of_label(self):
        await self.say("Отмени таймер на десять минут")
        self.assertEqual(self.job(self.eggs)["status"], "cancelled")
        await self.say("Отмени второй таймер")
        self.assertEqual(self.job(self.tea)["status"], "active")

    async def test_named_read_selects_followup_without_changing_deadline(self):
        before = self.fx.jobs()
        self.assertIn("десять минут", await self.say("Сколько ещё осталось до конца таймера яйца?"))
        self.assertIn("сработает", await self.say("Когда закончится таймер чай?"))
        self.assertEqual(before, self.fx.jobs())
        await self.say("Ещё две минуты")
        self.assertEqual(self.job(self.tea)["due"], self.now + 420)
        self.assertEqual(self.job(self.eggs)["due"], self.now + 600)

    async def test_paused_timer_changes_remaining_and_stays_paused(self):
        await self.say("Поставь второй таймер на паузу")
        await self.say("Добавь к таймеру яйца ещё минуту")
        await self.say("Убери полминуты с таймера яйца")
        job = self.job(self.eggs)
        self.assertEqual((job["remaining"], job["status"]), (630, "paused"))
        self.assertIn("на паузе", await self.say("Сколько осталось на таймере яйца?"))
        await self.say("Продолжи таймер яйца")
        self.assertEqual(self.job(self.eggs)["due"], self.now + 630)
        self.assertEqual(self.job(self.eggs)["status"], "active")

    async def test_unknown_name_does_not_target_the_only_or_last_timer(self):
        await self.say("Отмени таймер яйца")
        before = self.fx.jobs()
        for text in ("Отмени таймер кофе", "Отмени таймер чайник", "Продли таймер вода на минуту",
                     "Поставь на паузу таймер кофе", "Отмени таймер на десять минут"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertEqual(self.fx.jobs(), before)
        await self.say("Таймер кофе на минуту")
        before = self.fx.jobs()
        await self.say("Отмени таймер суп")
        self.assertEqual(self.fx.jobs(), before)

    async def test_duplicate_names_require_a_unique_number(self):
        other = self.store.add_job("speaker", "timer", "чай", self.now + 360)
        before = self.fx.jobs()
        self.assertIn("Какой таймер", await self.say("Отмени таймер чай"))
        self.assertEqual(self.fx.jobs(), before)
        await self.say("Второй")
        self.assertEqual(self.job(other)["status"], "cancelled")
        self.assertEqual(self.job(self.tea)["status"], "active")

    async def test_question_invalid_and_combined_answers_disarm_cancellation(self):
        before = self.fx.jobs()
        for text in ("Второй?", "Второй…", "Первый первый", "Первый или второй", "Номер три",
                     "Не первый, а второй", "Нет", "Стоп", "Отбой", "Сколько сейчас времени?"):
            with self.subTest(text=text):
                await self.say("Отмени таймер")
                await self.say(text)
                await self.say("Первый")
                self.assertEqual(self.fx.jobs(), before)

    async def test_qualified_or_retracted_commands_do_not_cancel_all(self):
        before = self.fx.jobs()
        for text in ("Отмени таймер чай?", "Отмени таймер чай, хотя нет", "Отмени все таймеры кроме чая",
                     "Удали все таймеры?", "Останови таймер яйца, не сейчас", "Отмени чай и яйца",
                     "Сократи таймер чай на пять минут", "Продли таймер чай на две или три минуты"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertEqual(self.fx.jobs(), before)
        await self.say("Отмени все таймеры")
        self.assertEqual(self.store.jobs("speaker", ("timer",)), [])

    async def test_same_delivery_only_once_distinct_event_twice(self):
        command = "Продли таймер чай на минуту"
        for ref, delta in (("msg1", 60), ("msg1", 60), ("msg2", 120), ("msg1", 120)):
            await self.say(command, ref)
            self.assertEqual(self.job(self.tea)["due"], self.now + 300 + delta)

    async def test_redelivered_initial_question_cannot_cancel_remaining_timer(self):
        await self.say("Отмени таймер", "question")
        await self.say("Первый", "answer")
        await self.say("Отмени таймер", "question")
        await self.say("Первый", "answer")
        self.assertEqual(self.job(self.tea)["status"], "cancelled")
        self.assertEqual(self.job(self.eggs)["status"], "active")

    async def test_silence_switch_and_deadline(self):
        for boundary in ("silence", "session", "timeout", "topic", "panel"):
            self.s.session_id = "original"
            before = self.fx.jobs()
            await self.say("Отмени таймер")
            if boundary == "silence":
                await self.fx.silence()
            elif boundary == "session":
                self.s.session_id = "another"
            elif boundary == "timeout":
                with patch("time.time", return_value=self.now + 59):
                    await self.say("Повтори варианты")
                with patch("time.time", return_value=self.now + 60):
                    await self.say("Первый")
            elif boundary == "panel":
                await self.s.svc.assistant.handle("speaker", "Первый")
            else:
                await self.say("Сколько сейчас времени?")
            await self.say("Первый")
            self.assertEqual(self.fx.jobs(), before, boundary)

    async def test_bare_transport_in_timer_choice_refuses(self):
        await self.say("Отмени таймер")
        before = self.fx.jobs()
        answer = await self.say("пауза")
        self.assertIn("Таймеры не меняла", answer)
        self.assertEqual(self.fx.jobs(), before)

    async def test_concurrent_edit_never_redirects_a_pending_number(self):
        for mutation in ({"label": "кофе"}, {"due": self.now + 400}, {"status": "cancelled"}):
            await self.say("Отмени таймер")
            self.store.update_job(self.tea, "speaker", **mutation)
            before = self.fx.jobs()
            await self.say("Первый")
            self.assertEqual(self.fx.jobs(), before)

    async def test_write_guard_rechecks_whole_snapshot(self):
        observed = self.store.jobs("speaker", ("timer", "pomodoro"))
        self.store.add_job("speaker", "timer", "суп", self.now + 90)
        before = self.fx.jobs()
        self.assertFalse(self.store.change_timers("speaker", observed, observed, status="cancelled"))
        self.assertEqual(self.fx.jobs(), before)

    async def test_list_then_ordinal_reads_and_focuses_one_job(self):
        before = self.fx.jobs()
        await self.say("Покажи таймеры")
        answer = await self.say("Второй")
        self.assertIn("яйца", answer)
        self.assertIn("десять минут", answer)
        self.assertEqual(self.fx.jobs(), before)
        await self.say("Ещё минуту")
        self.assertEqual(self.job(self.eggs)["due"], self.now + 660)
        self.assertEqual(self.job(self.tea)["due"], self.now + 300)

    async def test_explicit_ordinal_must_not_silently_override_a_name(self):
        self.store.update_job(self.eggs, "speaker", label="первый")
        before = self.fx.jobs()
        self.assertIn("Какой таймер", await self.say("Отмени таймер первый"))
        self.assertEqual(self.fx.jobs(), before)
        await self.say("Номер два")
        self.assertEqual(self.job(self.eggs)["status"], "cancelled")
        self.assertEqual(self.job(self.tea)["status"], "active")

    async def test_question_survives_politeness_and_wake_word(self):
        before = self.fx.jobs()
        await self.say("Отмени таймер чай, пожалуйста?")
        self.assertEqual(self.fx.jobs(), before)
        await self.say("Отмени таймер")
        await self.say("Яйца, Алиса?")
        self.assertEqual(self.fx.jobs(), before)
        await self.say("Отмени таймер чай, пожалуйста")
        self.assertEqual(self.job(self.tea)["status"], "cancelled")

    async def test_timer_named_like_other_domain_does_not_intercept_a_command(self):
        self.store.update_job(self.eggs, "speaker", label="заметку")
        before = self.fx.jobs()
        await self.say("Покажи таймеры")
        await self.say("Сколько осталось на таймере заметку?")
        self.assertEqual(self.fx.jobs(), before)
        await self.say("Покажи таймеры")
        await self.say("Отмени заметку")
        self.assertEqual(self.fx.jobs(), before)

    async def test_timer_turn_replaces_movie_selection_even_without_results(self):
        for text in ("Сколько у меня таймеров?", "Покажи таймеры", "Сколько осталось на таймере"):
            if text == "Сколько осталось на таймере":
                await self.say("Отмени все таймеры")
            choices = [{"Id": str(i), "Name": "Город", "Type": "Movie"} for i in (1, 2)]
            self.store.set_context("speaker", dialog=self.s.session_id, pending="media_choice",
                                   choices=choices, media_command={"action": "play", "kind": "Movie"})
            before = self.fx.jobs()
            await self.say(text)
            self.assertNotEqual(self.store.context("speaker").get("pending"), "media_choice")
            await self.say("Не второй, а первый")
            self.assertEqual(self.fx.jobs(), before)
            self.assertFalse(self.fx.fx.played)

    async def test_missing_target_does_not_leave_an_older_timer_selected(self):
        await self.say("Сколько осталось на таймере чай?")
        before = self.fx.jobs()
        await self.say("Отмени таймер кофе")
        await self.say("Ещё минуту")
        self.assertEqual(self.fx.jobs(), before)

    async def test_dictation_remains_text(self):
        before = self.fx.jobs()
        await self.say("Запиши заметку поставь таймер чай на паузу")
        self.assertEqual(self.store.items("speaker", "note")[0]["title"], "поставь таймер чай на паузу")
        self.assertEqual(self.fx.jobs(), before)


class TimerPanel(unittest.IsolatedAsyncioTestCase):
    async def test_panel_uses_exact_names_and_a_fresh_list(self):
        fx = panel.PanelTests()
        fx.addCleanup, fx.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await fx.asyncSetUp()
        self.addAsyncCleanup(fx.a.close)
        await fx.pair()
        async def ask(text):
            response = await fx.client.post("/assistant/ask", json={"text": text})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json()["spoken"])
            return response.json()["answer"]

        await ask("Таймер чай на пять минут")
        await ask("Отмени таймер чайник")
        self.assertEqual(len(fx.a.store.jobs(fx.device())), 1)
        await ask("Таймер яйца на десять минут")
        self.assertIn("Какой таймер", await ask("Отмени таймер"))
        await ask("Второй")
        self.assertEqual([j["label"] for j in fx.a.store.jobs(fx.device())], ["чай"])

