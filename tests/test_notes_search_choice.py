"""Голосовой поиск заметок с чтением выбранного (ночной раунд 8).

Сценарий только на чтение: «найди заметку про X» → «вторую»/«прочитай её».
Выбор принимается только из последнего результата того же устройства и в течение
короткого срока жизни; при истечении, неверном номере, отмене или другой команде
заметка не читается. Проверки — содержимое хранилища, отсутствие событий и вызовов
устройств, фиктивные часы для истечения; текст ответа не единственное свидетельство.
handle() может вернуть None (фраза не обработана) — text_of скрывает это от проверок.
Раунд 9: выбор привязан к диалогу (dialog=) — другая сессия того же устройства
не может прочесть результат чужого поиска.
"""
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alice_server.assistant import Assistant
from alice_server.config import Config


class NotesSearchChoiceTests(unittest.IsolatedAsyncioTestCase):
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

    def seed(self, title, value=""):
        self.a.store.add_item("d", "note", title, value)

    def side_effects(self):
        return (len(self.a.store.items("d", "todo")),
                len(self.a.store.items("d", "shopping")),
                len(self.a.store.jobs("d")))

    async def text_of(self, device, phrase):
        reply = await self.a.handle(device, phrase)
        return reply.text if reply is not None else ""

    async def test_single_match_names_note_and_offers_read(self):
        self.seed("фильтр для воды")
        reply = await self.a.handle("d", "найди заметку про фильтр")
        self.assertIsNotNone(reply)
        self.assertIn("фильтр для воды", reply.text)
        self.assertIn("прочитать", reply.text.lower())
        self.assertTrue(reply.listen)

    async def test_single_match_reads_on_pronoun(self):
        self.seed("фильтр для воды")
        await self.a.handle("d", "найди заметку про фильтр")
        reply = await self.a.handle("d", "прочитай её")
        self.assertIsNotNone(reply)
        self.assertIn("Прочитала", reply.text)
        self.assertIn("фильтр для воды", reply.text)

    async def test_multiple_match_lists_max_three_in_stable_order(self):
        for title in ("фильтр для воды", "фильтр для лотка", "фильтр в гостиную", "фильтр на кухню"):
            self.seed(title)
        self.seed("мыло")
        reply = await self.a.handle("d", "найди заметку про фильтр")
        self.assertIn("фильтр для воды", reply.text)
        self.assertIn("фильтр для лотка", reply.text)
        self.assertIn("фильтр в гостиную", reply.text)
        self.assertNotIn("фильтр на кухню", reply.text)
        self.assertIn("4", reply.text)
        self.assertTrue(reply.listen)

    async def test_second_of_many_is_read(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр")
        reply = await self.a.handle("d", "вторую")
        self.assertIn("Прочитала", reply.text)
        self.assertIn("фильтр для лотка", reply.text)
        self.assertNotIn("фильтр для воды", reply.text)

    async def test_body_search_and_yo_case(self):
        self.seed("Покупки", value="нужен фильтр для воды")
        reply = await self.a.handle("d", "найди заметку про фильтр")
        self.assertIn("Покупки", reply.text)
        reply = await self.a.handle("d", "да")
        self.assertIn("Прочитала", reply.text)
        self.seed("Ёлка в гостиной")
        reply = await self.a.handle("d", "найди заметку ЕЛКА")
        self.assertIn("Ёлка в гостиной", reply.text)

    async def test_wrong_number_asks_name_and_reads_nothing(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр")
        reply = await self.text_of("d", "пятую")
        self.assertNotIn("фильтр для", reply)
        reply = await self.text_of("d", "прочитай её")
        self.assertNotIn("фильтр для", reply)

    async def test_cancel_resets_selection(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр")
        reply = await self.a.handle("d", "отмена")
        self.assertIn("Отменила", reply.text)
        reply = await self.text_of("d", "вторую")
        self.assertNotIn("фильтр для лотка", reply)

    async def test_selection_expires(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр")
        stamp = time.time()
        with patch("time.time", return_value=stamp + 61):
            reply = await self.a.handle("d", "вторую")
        self.assertIsNotNone(reply)
        self.assertNotIn("фильтр для лотка", reply.text)

    async def test_other_device_gets_no_binding(self):
        self.seed("фильтр для воды")
        await self.a.handle("d", "найди заметку про фильтр")
        reply = await self.text_of("e", "прочитай первую")
        self.assertNotIn("фильтр для воды", reply)

    async def test_other_command_resets_selection(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр")
        await self.a.handle("d", "мои заметки")
        reply = await self.text_of("d", "вторую")
        self.assertNotIn("Прочитала", reply)

    async def test_no_match_clears_previous_binding(self):
        self.seed("фильтр для воды")
        reply = await self.a.handle("d", "найди заметку про фильтр")
        self.assertIn("фильтр для воды", reply.text)
        reply = await self.a.handle("d", "найди заметку про несуществующее")
        self.assertIn("нет", reply.text.lower())
        reply = await self.text_of("d", "прочитай первую")
        self.assertNotIn("Прочитала", reply)
        self.assertNotIn("фильтр для воды", reply)

    async def test_bare_read_without_search_reads_nothing(self):
        self.seed("фильтр для воды")
        reply = await self.text_of("d", "прочитай первую")
        self.assertNotIn("Прочитала", reply)

    async def test_flow_is_read_only(self):
        self.seed("фильтр для воды")
        self.seed("мыло")
        await self.a.handle("d", "найди заметку про фильтр")
        await self.a.handle("d", "да")
        self.assertEqual(len(self.a.store.items("d", "note")), 2)
        self.assertEqual(self.side_effects(), (0, 0, 0))
        self.assertEqual(self.a.store.events("d"), [])
        self.assertEqual(self.svc.vacuum.execute.await_count, 0)

    async def test_selection_not_inherited_by_other_dialog(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр", dialog="s1")
        reply = await self.a.handle("d", "вторую", dialog="s2")
        text = reply.text if reply is not None else ""
        self.assertNotIn("Прочитала", text)
        self.assertNotIn("фильтр для лотка", text)
        self.assertIn("Повтори", text)

    async def test_selection_works_inside_same_dialog(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр", dialog="s1")
        reply = await self.a.handle("d", "вторую", dialog="s1")
        self.assertIsNotNone(reply)
        self.assertIn("Прочитала", reply.text)
        self.assertIn("фильтр для лотка", reply.text)

    async def test_dialog_mismatch_asks_repeat_and_reads_nothing(self):
        self.seed("фильтр для воды")
        self.seed("фильтр для лотка")
        await self.a.handle("d", "найди заметку про фильтр", dialog="s1")
        reply = await self.a.handle("d", "да", dialog=None)
        text = reply.text if reply is not None else ""
        self.assertNotIn("Прочитала", text)
        self.assertNotIn("фильтр для лотка", text)
        self.assertIn("Повтори", text)

    async def test_panel_channel_keeps_own_binding(self):
        self.a.store.add_item("acc:user", "note", "фильтр для воды")
        self.a.store.add_item("acc:user", "note", "фильтр для лотка")
        await self.a.handle("acc:user", "найди заметку про фильтр")
        reply = await self.a.handle("acc:user", "вторую")
        self.assertIsNotNone(reply)
        self.assertIn("Прочитала", reply.text)
        self.assertIn("фильтр для лотка", reply.text)


if __name__ == "__main__":
    unittest.main()