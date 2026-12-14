"""Разбор голосовых фраз про заметки: естественные формы, пунктуация ASR, отрицания.

Тесты проверяют содержимое хранилища после чтения из него и отсутствие побочных
записей (дела, покупки, задания), а не только метку интента.
"""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server.assistant import Assistant
from alice_server.config import Config


class NotesParsingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:1", execute=AsyncMock()),
                                   lotok=None, music=SimpleNamespace(player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def notes(self):
        return [r["title"] for r in self.a.store.items("d", "note")]

    def side_effects(self):
        return (self.a.store.items("d", "todo"), self.a.store.items("d", "shopping"), self.a.store.jobs("d"))

    async def test_colon_form_keeps_whole_text_once(self):
        text = "перед выездом проверить заряд, давление и документы"
        reply = await self.a.handle("d", "запиши в заметки: " + text)
        self.assertEqual(self.notes(), [text])
        self.assertEqual(len(self.a.store.items("d", "note")), 1, "текст должен сохраниться ровно один раз")
        self.assertIn("Заметка", reply.text)
        todos, shop, jobs = self.side_effects()
        self.assertEqual((len(todos), len(shop), len(jobs)), (0, 0, 0))

    async def test_asr_without_punctuation_still_saves(self):
        await self.a.handle("d", "запиши в заметки перед выездом проверить заряд давление и документы")
        self.assertEqual(self.notes(), ["перед выездом проверить заряд давление и документы"])

    async def test_comma_after_target_is_not_part_of_text(self):
        await self.a.handle("d", "запиши в заметки, перед выездом проверить заряд, давление и документы")
        self.assertEqual(self.notes(), ["перед выездом проверить заряд, давление и документы"])

    async def test_bare_note_word_with_colon(self):
        await self.a.handle("d", "заметка: купить билеты")
        self.assertEqual(self.notes(), ["купить билеты"])

    async def test_note_word_with_colon_after_verb(self):
        await self.a.handle("d", "запиши заметку: купить билеты")
        self.assertEqual(self.notes(), ["купить билеты"])

    async def test_old_aliases_keep_working(self):
        await self.a.handle("d", "запиши заметку купить билеты")
        await self.a.handle("d", "сохрани идею ночной выезд")
        await self.a.handle("d", "заметка список дел на выходные")
        self.assertEqual(self.notes(), ["купить билеты", "ночной выезд", "список дел на выходные"])

    async def test_note_with_reminder_suffix_still_schedules(self):
        reply = await self.a.handle("d", "запиши в заметки: проверить тормоза и напомни об этом через час")
        self.assertEqual(self.notes(), ["проверить тормоза"])
        jobs = self.a.store.jobs("d")
        self.assertEqual([(j["kind"], j["label"]) for j in jobs], [("reminder", "Заметка: проверить тормоза")])
        self.assertIn("Напомню", reply.text)

    async def test_truncated_phrase_is_saved_as_said(self):
        await self.a.handle("d", "запиши в заметки: перед выездом проверить заряд")
        self.assertEqual(self.notes(), ["перед выездом проверить заряд"])

    async def test_empty_payload_asks_and_writes_nothing(self):
        reply = await self.a.handle("d", "запиши в заметки:")
        self.assertTrue(reply.listen)
        self.assertEqual(self.notes(), [])
        todos, shop, jobs = self.side_effects()
        self.assertEqual((len(todos), len(shop), len(jobs)), (0, 0, 0))

    async def test_deictic_write_asks_instead_of_guessing(self):
        reply = await self.a.handle("d", "запиши это")
        self.assertTrue(reply.listen)
        self.assertEqual(self.notes(), [])
        reply = await self.a.handle("d", "запиши это в заметки")
        self.assertTrue(reply.listen)
        self.assertEqual(self.notes(), [])

    async def test_reminder_phrase_creates_no_note(self):
        reply = await self.a.handle("d", "напомни завтра проверить давление")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.a.store.jobs("d"), [], "без времени напоминание ждёт уточнения, задание не создаётся")
        self.assertTrue(reply.listen)
        follow = await self.a.handle("d", "через час")
        self.assertEqual(self.a.store.jobs("d")[0]["kind"], "reminder")
        self.assertEqual(self.notes(), [])
        self.assertIn("Напоминание", follow.text)

    async def test_shopping_phrase_creates_no_note_and_no_todo(self):
        await self.a.handle("d", "добавь молоко в покупки")
        self.assertEqual(self.notes(), [])
        self.assertEqual([r["title"] for r in self.a.store.items("d", "shopping")], ["молоко"])
        self.assertEqual(self.a.store.items("d", "todo"), [])

    async def test_find_writes_nothing(self):
        await self.a.handle("d", "запиши в заметки: документы в машине")
        reply = await self.a.handle("d", "найди заметку про документы")
        self.assertIsNotNone(reply)
        self.assertEqual(len(self.notes()), 1, "поиск не должен ничего записывать")
        todos, shop, jobs = self.side_effects()
        self.assertEqual((len(todos), len(shop), len(jobs)), (0, 0, 0))

    async def test_negation_does_not_write(self):
        await self.a.handle("d", "не записывай это")
        await self.a.handle("d", "не сохраняй заметку про документы")
        self.assertEqual(self.notes(), [])

    async def test_word_inside_quote_or_answer_does_not_write(self):
        await self.a.handle("d", "она попросила запиши молоко")
        await self.a.handle("d", "в ответе было слово запиши")
        await self.a.handle("d", "ты сказал запиши в заметки документы")
        self.assertEqual(self.notes(), [])

    async def test_todo_phrase_stays_a_todo_not_a_note(self):
        reply = await self.a.handle("d", "запиши дело позвонить маме")
        self.assertEqual([r["title"] for r in self.a.store.items("d", "todo")], ["позвонить маме"])
        self.assertEqual(self.notes(), [])
        self.assertIn("Добавила дело", reply.text)

    async def test_store_round_trip_keeps_title_verbatim(self):
        text = "перед выездом проверить заряд, давление и документы"
        await self.a.handle("d", "запиши в заметки: " + text)
        rows = self.a.store.items("d", "note")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], text)


if __name__ == "__main__":
    unittest.main()