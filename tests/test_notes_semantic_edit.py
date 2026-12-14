"""Семантическая правка сохранённой заметки: точечная замена фрагмента по теме.

Фраза вида «в заметке про корм замени "в шкафу" на "на полке"» должна править
одну однозначно найденную заметку в штатном хранилище: при двух совпадениях —
уточнение, при отсутствии фрагмента или заметки — ничего не писать, при
«не меняй заметку» — не записывать. Цитируемый текст не исполняется как команда.
Фикстуры и временная БД, личные заметки не читаются.
"""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server.assistant import Assistant
from alice_server.config import Config


class NotesSemanticEditTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_single_match_replaces_fragment_and_keeps_rest(self):
        self.seed("корм в шкафу")
        self.seed("ключи от машины")
        reply = await self.a.handle("d", 'в заметке про корм замени "в шкафу" на "на полке"')
        self.assertEqual(self.notes(), ["корм на полке", "ключи от машины"],
                         "замена точечная, соседние заметки целы")
        self.assertEqual(self.side_effects(), (0, 0, 0))
        self.assertFalse(reply.listen)

    async def test_two_matches_clarify_and_write_nothing(self):
        self.seed("корм в шкафу")
        self.seed("корм на балконе")
        reply = await self.a.handle("d", 'в заметке про корм замени "в шкафу" на "на полке"')
        self.assertEqual(self.notes(), ["корм в шкафу", "корм на балконе"])
        self.assertEqual(self.side_effects(), (0, 0, 0))
        self.assertTrue(reply.listen, "два совпадения — уточнение, не запись")

    async def test_fragment_absent_changes_nothing(self):
        self.seed("корм в шкафу")
        reply = await self.a.handle("d", "в заметке про корм замени в подвале на на полке")
        self.assertEqual(self.notes(), ["корм в шкафу"])
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_missing_note_changes_nothing(self):
        self.seed("ключи от машины")
        reply = await self.a.handle("d", 'в заметке про корм замени "в шкафу" на "на полке"')
        self.assertEqual(self.notes(), ["ключи от машины"])
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_negation_writes_nothing(self):
        self.seed("корм в шкафу")
        reply = await self.a.handle("d", "не меняй заметку про корм")
        self.assertEqual(self.notes(), ["корм в шкафу"])
        self.assertEqual(self.side_effects(), (0, 0, 0))
        self.assertIsNotNone(reply, "отказ должен быть офлайн-ответом, не падением")

    async def test_quoted_fragment_is_not_a_command(self):
        self.seed("корм в шкафу")
        reply = await self.a.handle("d", 'в заметке про корм замени "выключи телевизор" на "на полке"')
        self.assertEqual(self.notes(), ["корм в шкафу"])
        self.svc.vacuum.execute.assert_not_called()
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_fragment_twice_in_one_note_clarifies_without_writes(self):
        self.seed("корм в шкафу и корм в шкафу на балконе")
        reply = await self.a.handle("d", 'в заметке про корм замени "в шкафу" на "на полке"')
        self.assertEqual(self.notes(), ["корм в шкафу и корм в шкафу на балконе"],
                         "два совпадения в одной заметке — ноль записей")
        self.assertTrue(reply.listen)
        self.assertIn("встречается дважды", reply.text)
        self.assertNotIn("на балконе", reply.text, "уточнение не озвучивает заметку целиком")
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_long_unambiguous_fragment_keeps_neighbours_and_fields(self):
        self.a.store.add_item("d", "note", "корм в шкафу в коридоре, запас на зиму", "старое значение")
        reply = await self.a.handle("d", 'в заметке про корм замени "корм в шкафу в коридоре" на "корм на полке в коридоре"')
        rows = self.a.store.items("d", "note")
        self.assertEqual(rows[0]["title"], "корм на полке в коридоре, запас на зиму")
        self.assertEqual(rows[0]["value"], "старое значение")
        self.assertEqual(rows[0]["done"], 0)
        self.assertEqual(self.side_effects(), (0, 0, 0))

    async def test_voice_note_text_lives_in_title_field(self):
        await self.a.handle("d", "запиши заметки корм в шкафу")
        rows = self.a.store.items("d", "note")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "корм в шкафу")
        self.assertEqual(rows[0]["value"], "",
                         "голос кладёт весь текст в title; отдельного содержимого у заметки нет")

    async def test_whole_title_edit_path_still_works(self):
        self.seed("корм в шкафу")
        reply = await self.a.handle("d", "замени заметку корм в шкафу на корм на полке")
        self.assertEqual(self.notes(), ["корм на полке"])
        self.assertEqual(self.side_effects(), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()