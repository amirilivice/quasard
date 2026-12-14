"""Synthetic final transcripts through the voice session and a temporary SQLite database."""
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests import test_voice_intent as voice
from tests.test_spoken_everyday import no_plan


class ShoppingDialogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = voice.VoiceIntentTests()
        self.fx.addCleanup = self.addCleanup
        self.fx.addAsyncCleanup = self.addAsyncCleanup
        await self.fx.asyncSetUp()
        self.s = self.fx.session
        self.db = self.fx.f.a.store
        self.s.svc.dialog._tokens = no_plan
        self.s.svc.dialog._primary_retry_at = 0
        self.s.svc.recognizer = SimpleNamespace(transcribe=AsyncMock())
        self.s.svc.emby.tv.power_off = AsyncMock()
        self.s.svc.emby.tv.power_on = AsyncMock()
        self.s.send_json = AsyncMock()
        self.seq = 0

    async def asyncTearDown(self):
        self.s._music_command.assert_not_awaited()
        self.s.svc.emby.tv.power_off.assert_not_awaited()
        self.s.svc.emby.tv.power_on.assert_not_awaited()
        self.s.svc.vacuum.execute.assert_not_awaited()
        self.s.svc.lotok.clean.assert_not_awaited()
        self.assertFalse(self.fx.f.control_writes())
        self.assertFalse(self.fx.played)

    async def say(self, text):
        self.seq += 1
        self.s.spoken.clear()
        self.s.svc.recognizer.transcribe.return_value = text
        req = SimpleNamespace(ref=f"r{self.seq}", request_id=f"q{self.seq}", sequence_number=self.seq,
            stream_id=1, partial_no=0, wake_ack=False, spotter_validation=False,
            detector=SimpleNamespace(speech_started=bool(text), has_speech=lambda: bool(text),
                                     speech_only=lambda pcm: pcm, duration_ms=5000),
            decoder=SimpleNamespace(pcm=bytes(160000)))
        await self.s._process_voice(req, "vad" if text else "client_no_speech")
        if not text:
            self.assertFalse(self.s.send_json.await_args.args[0]["directive"]["payload"]["voice_response"]["should_listen"])
        return self.fx.f.said()

    def rows(self):
        return self.db.items("speaker", "shopping", True)

    def titles(self):
        return [r["title"] for r in self.db.items("speaker", "shopping")]

    async def test_listen_add_follow_up_and_correct(self):
        self.assertIn("Что добавить", await self.say("Добавь в покупки"))
        await self.say("Сыр и кофе")
        await self.say("И ещё молоко, пожалуйста")
        before = self.rows()
        self.assertEqual(self.titles(), ["сыр", "кофе", "молоко"])
        await self.say("Нет, не молоко, а кефир")
        self.assertEqual(self.titles(), ["сыр", "кофе", "кефир"])
        self.assertEqual([x["id"] for x in before], [x["id"] for x in self.rows()])
        await self.say("А ещё добавь яйца и масло")
        await self.say("И ещё сыр")
        self.assertEqual(self.titles(), ["сыр", "кофе", "кефир", "яйца", "масло"])
        self.assertFalse(self.fx.model)

    async def test_inline_repairs_and_decimal_quantities(self):
        for phrase in ("Молоко, ой, не молоко, а кефир", "Молоко, нет, лучше кефир",
                       "Не молоко а кефир", "Молоко, хотя лучше кефир", "Молоко, а нет лучше кефир"):
            with self.subTest(phrase=phrase):
                await self.say("Добавь в покупки " + phrase)
                self.assertEqual(self.titles(), ["кефир"])
                self.db.change_item("speaker", self.rows()[-1]["id"], delete=True)
        await self.say("Добавь в покупки молоко 3,2 процента, две бутылки воды по 1,5 литра и соль")
        await self.say("Добавь в покупки сахар а ещё яблоки и ещё груши")
        self.assertEqual(self.titles(), ["молоко 3,2 процента", "две бутылки воды по 1,5 литра",
                                         "соль", "сахар", "яблоки", "груши"])

    async def test_count_membership_and_questions_do_not_mutate_items(self):
        await self.say("Добавь в покупки хлеб и молоко")
        before = self.rows()
        for question, answer in (
            ("Что у нас осталось купить?", "хлеб"), ("А молоко там есть?", "есть в списке"),
            ("Ты добавила молоко в покупки?", "есть в списке"), ("Хлеб уже в списке?", "есть в списке"),
            ("Чай есть в покупках?", "нет в списке"), ("Сколько всего в списке покупок?", "два пункта"),
            ("Нужно купить йогурт?", "нет в списке"), ("Я купил хлеб?", "есть в списке"),
            ("Убери хлеб из покупок?", "не меняла"), ("Замени покупку хлеб на молоко?", "не меняла"),
            ("Очисти список покупок?", "не меняла"), ("Очисти список покупок, Алиса?", "не меняла"),
        ):
            with self.subTest(phrase=question):
                self.assertIn(answer, await self.say(question))
                self.assertEqual(self.rows(), before)
        self.assertFalse(self.fx.model)

    async def test_completion_and_removal_are_scoped(self):
        await self.say("Добавь в покупки хлеб, молоко, кофе, сыр, яйца и масло")
        self.db.add_item("other", "shopping", "хлеб")
        self.db.add_item("speaker", "todo", "яйца")
        await self.say("Хлеб я уже купил")
        await self.say("А кофе мы уже купили")
        await self.say("Убери из покупок молоко")
        await self.say("Вычеркни сыр из списка покупок")
        self.assertEqual(self.titles(), ["яйца", "масло"])
        self.assertIn("яйца", await self.say("Что ещё осталось?"))
        await self.say("Я купила яйца и масло")
        self.assertEqual(self.titles(), [])
        self.assertEqual(len(self.rows()), 6)
        self.assertIn("уже отмечено", await self.say("Я уже купила масло?"))
        self.assertEqual(len(self.db.items("other", "shopping")), 1)
        self.assertEqual(len(self.db.items("speaker", "todo")), 1)
        self.assertFalse(self.fx.model)

    async def test_exact_target_duplicate_and_missing_product(self):
        await self.say("Добавь в покупки молоко, черный хлеб, белый хлеб и кефир")
        for text in ("Вычеркни хлеб", "Я купил молоко и сыр", "Убери молоко и сахар из покупок",
                     "Замени молоко на кефир", "Не хлеб а сыр", "Молоко не надо",
                     "Я не купил молоко", "Добавь в покупки чай или кофе", "Не вычеркивай молоко"):
            with self.subTest(text=text):
                await self.say("Список покупок")
                before = self.rows()
                await self.say(text)
                self.assertEqual(self.rows(), before)
        self.db.add_item("speaker", "shopping", "кефир")
        before = self.rows()
        await self.say("Купил кефир")
        self.assertEqual(before, self.rows())

    async def test_replacement_and_last_item(self):
        await self.say("Добавь в покупки хлеб")
        await self.say("Нет, лучше батон")
        await self.say("И ещё молоко")
        await self.say("А вместо молока добавь кефир")
        self.assertEqual(self.titles(), ["батон", "кефир"])
        await self.say("В списке покупок замени батон на хлеб")
        await self.say("А кефир замени на йогурт")
        await self.say("Замени покупку один на багет")
        self.assertEqual(self.titles(), ["багет", "йогурт"])
        await self.say("Добавь в покупки чай и кофе")
        before = self.rows()
        await self.say("Нет лучше сок")
        self.assertEqual(before, self.rows())

    async def test_clear_requires_specific_fresh_confirmation(self):
        await self.say("Добавь в покупки молоко и хлеб")
        await self.say("Купил хлеб")
        self.db.add_item("other", "shopping", "хлеб")
        self.db.add_item("speaker", "note", "молоко")
        for text in ("Да", "Да, очисти?", "Нет", "Не очищай", "Отмена", "", "Который час?"):
            with self.subTest(text=text):
                before = self.rows()
                self.assertIn("подтверждения", await self.say("Очисти список покупок"))
                await self.say(text)
                await self.say("Да, очисти")
                self.assertEqual(before, self.rows())
        await self.say("Очисти список покупок")
        await self.say("Да, очисти")
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.db.items("other", "shopping")), 1)
        self.assertEqual(len(self.db.items("speaker", "note")), 1)

    async def test_stale_context_is_not_an_authorization(self):
        for command, answer in (("Добавь в покупки", "Яйца"), ("Список покупок", "И ещё чай"),
                                ("Очисти список покупок", "Да, очисти"), ("Список покупок", "Вычеркни хлеб")):
            for reason in ("silence", "other topic", "dialog", "delay", "edit", "future"):
                with self.subTest(command=command, reason=reason):
                    await self.say("Добавь в покупки хлеб")
                    await self.say(command)
                    if reason == "dialog":
                        self.s.session_id += "x"
                    elif reason == "silence":
                        await self.say("")
                    elif reason == "other topic":
                        await self.say("Который час?")
                    elif reason == "edit":
                        self.db.add_item("speaker", "shopping", "другой товар")
                    else:
                        ctx = self.db.context("speaker")
                        ctx["ts"] += -61 if reason == "delay" else 61
                        self.db.set_context("speaker", **ctx)
                    before = self.rows()
                    await self.say(answer)
                    self.assertEqual(before, self.rows())

    async def test_do_not_take_over_other_topics(self):
        for text in ("И ещё пять минут", "И ещё добавь пять минут", "И ещё раз", "А ещё что",
                     "И ещё молоко?", "И ещё добавь чай?", "И ещё добавь дело позвонить",
                     "И еще добавь в заметки корм", "Добавь дело внести хлеб в покупки",
                     "Запиши в заметки хлеб в покупки", "Запиши заметку убери хлеб из покупок",
                     "Напомни через пять минут добавить хлеб в покупки"):
            with self.subTest(text=text):
                await self.say("Добавь в покупки хлеб")
                before = self.rows()
                await self.say(text)
                self.assertEqual(before, self.rows())
        self.assertEqual([r["title"] for r in self.db.items("speaker", "note")],
                         ["корм", "хлеб в покупки", "убери хлеб из покупок"])
        self.assertIn("внести хлеб в покупки", [r["title"] for r in self.db.items("speaker", "todo")])
        self.assertEqual(self.db.jobs("speaker")[0]["label"], "добавить хлеб в покупки")

    async def test_uncertain_speech_cannot_add_a_command(self):
        for phrase in ("Добавь в покупки молоко и включи телевизор", "Добавь в покупки сок если кончится",
                       "Добавь в покупки кофе, а чай не надо", "Добавь в покупки чай и запусти пылесос",
                       "Добавь в покупки сахар, нет, я передумал", "Добавь в покупки молоко, ой, не хлеб, а чай"):
            with self.subTest(phrase=phrase):
                await self.say(phrase)
                self.assertEqual(self.rows(), [])

    async def test_product_questions_are_never_reinterpreted_as_commands(self):
        for text in ("Нужно купить включи телевизор?", "Хочу купить поставь таймер на пять минут?",
                     "Надо купить выключи телевизор?", "Нужно купить запиши заметку хлеб?"):
            with self.subTest(text=text):
                await self.say(text)
                self.assertEqual(self.db.jobs("speaker"), [])
                self.assertEqual(self.db.items("speaker"), [])
        self.assertFalse(self.fx.model)

    async def test_notes_and_shopping_have_separate_targets(self):
        await self.say("Добавь в покупки сыр")
        for text in ("Вместо сыра добавь хлеб в заметки", "Не сыр а хлеб в заметки"):
            await self.say("Список покупок")
            await self.say(text)
            self.assertEqual(self.titles(), ["сыр"])
        await self.say("Добавь в заметки чай в покупки")
        self.assertEqual(self.db.items("speaker", "note")[0]["title"], "чай в покупки")
        await self.say("Покажи список покупок")
        await self.say("А добавь ещё пару булочек")
        await self.say("Поменяй сыр на хлеб")
        self.assertEqual(self.titles(), ["хлеб", "пару булочек"])
        await self.say("Вычеркни хлеб из списка")
        self.assertEqual(self.titles(), ["пару булочек"])

    async def test_atomic_completion_and_stale_list(self):
        await self.say("Добавь в покупки чай и сыр")
        original = self.rows()
        self.db.add_item("speaker", "shopping", "хлеб")
        before = self.rows()
        self.assertIsNone(self.db.update_shopping("speaker", original, complete=[original[0]["id"]]))
        self.assertEqual(before, self.rows())
        self.db.db.execute("""CREATE TEMP TRIGGER fail_second BEFORE UPDATE ON items
            WHEN OLD.title='сыр' BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.update_shopping("speaker", before, complete=[r["id"] for r in original])
        self.assertEqual(before, self.rows())

    async def test_panel_explicit_commands_do_not_inherit_voice_follow_up(self):
        await self.say("Добавь в покупки чай")
        a = self.fx.f.a
        await a.handle("speaker", "И еще сыр")
        self.assertEqual(self.titles(), ["чай"])
        await a.handle("speaker", "добавь сыр в покупки")
        await a.handle("speaker", "очисти список покупок?")
        self.assertEqual(self.titles(), ["чай", "сыр"])
        await a.handle("speaker", "очисти список покупок")
        self.assertEqual(self.rows(), [])
