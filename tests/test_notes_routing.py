"""Маршрутизация фраз про заметки: запись только при ясном намерении создать.

Проверяется содержимое хранилища и отсутствие побочных записей (дела, покупки,
задания), а не только текст ответа: отрицания, вопросы, цитаты, обрывки и
неполные команды удаления не должны создавать и удалять записи.
"""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server.assistant import Assistant
from alice_server.config import Config


class NotesRoutingTests(unittest.IsolatedAsyncioTestCase):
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
        return (len(self.a.store.items("d", "todo")),
                len(self.a.store.items("d", "shopping")),
                len(self.a.store.jobs("d")))

    def seed(self, title):
        self.a.store.add_item("d", "note", title)

    async def test_bare_negation_comment_writes_nothing(self):
        await self.a.handle("d", "заметки не нужны")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_incomplete_delete_command_neither_deletes_nor_creates(self):
        self.seed("ключи от машины")
        reply = await self.a.handle("d", "заметку удали")
        self.assertEqual(self.notes(), ["ключи от машины"], "неполная команда удаления не трогает запись")
        self.assertTrue(reply.listen, "нужно уточнить, какую заметку удалить")
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_negated_create_command_writes_nothing(self):
        await self.a.handle("d", "не записывай заметку")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_question_about_notes_writes_nothing(self):
        await self.a.handle("d", "а где мои заметки?")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_quote_of_create_command_writes_nothing(self):
        await self.a.handle("d", "он сказал: запиши заметку")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_fragments_without_punctuation_write_nothing(self):
        await self.a.handle("d", "не забыть ключи")
        await self.a.handle("d", "заметка")
        await self.a.handle("d", "запиши")
        self.assertEqual(self.notes(), [], "обрывки без намерения записи ничего не сохраняют")
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_explicit_dictation_keeps_whole_text_once(self):
        await self.a.handle("d", "запиши в заметки: не забыть ключи")
        self.assertEqual(self.notes(), ["не забыть ключи"])
        self.assertEqual(len(self.a.store.items("d", "note")), 1)
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_previous_forms_still_save(self):
        await self.a.handle("d", "заметка: купить билеты")
        await self.a.handle("d", "запиши заметку проверить тормоза")
        await self.a.handle("d", "заметка список дел на выходные")
        self.assertEqual(self.notes(), ["купить билеты", "проверить тормоза", "список дел на выходные"])

    async def test_reminder_phrase_creates_one_reminder_and_no_note(self):
        reply = await self.a.handle("d", "напомни завтра проверить давление")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.a.store.jobs("d"), [])
        self.assertTrue(reply.listen)
        follow = await self.a.handle("d", "через час")
        jobs = self.a.store.jobs("d")
        self.assertEqual([j["kind"] for j in jobs], ["reminder"])
        self.assertIn("проверить давление", jobs[0]["label"])
        self.assertEqual(self.notes(), [])
        self.assertIn("Напомин", follow.text)

    async def test_exact_delete_rule_still_works(self):
        self.seed("ключи от машины")
        reply = await self.a.handle("d", "удали заметку ключи от машины")
        self.assertEqual(self.notes(), [])
        self.assertIn("удалена", reply.text.lower())

    async def test_conversation_fallback_writes_nothing(self):
        await self.a.handle("d", "как дела дома")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.side_effects(), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()