"""Раунд 18: разговорные заметки — цель, исправление, отмена.

Диалоговые последовательности задания идут через настоящий вход handle() на
синтетической SQLite: без устройств, сети и живых записей.
"""
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alice_server.assistant import Assistant
from alice_server.config import Config


class NoteDialogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False  # лексический поиск, без сети
        self.svc = SimpleNamespace(cfg=cfg, connections={},
                                   dialog=SimpleNamespace(reset=lambda d: None, stream=None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086",
                                                          execute=AsyncMock()),
                                   emby=SimpleNamespace(), lotok=SimpleNamespace(),
                                   music=SimpleNamespace(enabled=False, sessions={},
                                                         player_states={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    async def say(self, text, device="s", dialog=None):
        reply = await self.a.handle(device, text, dialog=dialog)
        return reply.text if reply is not None else None

    def rows(self, device="s"):
        return [dict(r) for r in self.a.store.db.execute(
            "SELECT id, kind, title, body, status FROM memory WHERE device=?", (device,))]

    def active(self, device="s"):
        return [r for r in self.rows(device) if r["status"] == "active"]

    def notes(self, device="s"):
        return self.a.store.items(device, "note")


class TaskSequenceTests(NoteDialogTests):
    """Полная последовательность задания: цель, исправление, стражи, отмена."""

    async def test_full_sequence(self):
        text = await self.say("запомни, что корм в шкафу", dialog="d1")
        self.assertIn("Запомнила: корм в шкафу", text)
        self.assertEqual([(r["kind"], r["title"]) for r in self.active()],
                         [("fact", "корм в шкафу")])

        text = await self.say("нет, в нижнем ящике", dialog="d1")
        self.assertIn("Исправила", text)
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(self.active()[0]["title"], "в нижнем ящике")
        self.assertIn("корм в шкафу", self.active()[0]["body"])

        self.assertIsNone(await self.say("не записывай", dialog="d1"))
        self.assertEqual(len(self.rows()), 2)  # устаревшая + активная, новых нет

        text = await self.say("а где корм?", dialog="d1")
        self.assertIn("Нашла", text)
        self.assertEqual(len(self.rows()), 2)

        await self.say("напомни завтра купить корм", dialog="d1")
        self.assertEqual(len(self.rows()), 2)  # напоминание — не заметка
        self.assertEqual(self.notes(), [])

        text = await self.say("забудь это", dialog="d1")
        self.assertIn("Что именно забыть", text)
        self.assertEqual(len(self.active()), 1)  # ничего не удалено
        self.assertEqual(len(self.rows()), 2)


class SaveTests(NoteDialogTests):
    async def test_comma_phrase_saves_full_fact(self):
        text = await self.say("запомни, что корм в шкафу", dialog="d1")
        self.assertIn("Запомнила: корм в шкафу", text)
        self.assertEqual(self.active()[0]["title"], "корм в шкафу")
        self.assertEqual(self.active()[0]["kind"], "fact")

    async def test_save_paraphrases(self):
        cases = ["запомни что корм в шкафу",
                 "запиши в память, что корм в шкафу",
                 "запомни, что корм лежит в шкафу",
                 "мы решили, что корм в шкафу",
                 "запомни факт: корм в шкафу"]
        for i, phrase in enumerate(cases):
            with self.subTest(phrase=phrase):
                text = await self.say(phrase, device=f"s{i}", dialog=f"d{i}")
                self.assertTrue(text)
                self.assertEqual(len(self.active(f"s{i}")), 1)


class CorrectionTests(NoteDialogTests):
    async def test_correction_same_dialog(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        text = await self.say("нет, в нижнем ящике", dialog="d1")
        self.assertIn("Исправила", text)
        self.assertIn("корм в шкафу", text)
        self.assertIn("в нижнем ящике", text)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        superseded = [r for r in rows if r["status"] == "superseded"]
        self.assertEqual(superseded[0]["title"], "корм в шкафу")
        self.assertEqual(self.active()[0]["title"], "в нижнем ящике")
        ctx = self.a.store.context("s")
        self.assertEqual(ctx["pending"], "memory_fresh")
        self.assertEqual(ctx["id"], self.active()[0]["id"])

    async def test_correction_paraphrases(self):
        cases = ["наоборот, в нижнем ящике", "лучше в верхнем ящике",
                 "точнее, в нижнем ящике", "извини, в нижнем ящике",
                 "вернее в ящике"]
        for i, phrase in enumerate(cases):
            with self.subTest(phrase=phrase):
                await self.say("запомни, что корм в шкафу", device=f"s{i}", dialog=f"d{i}")
                text = await self.say(phrase, device=f"s{i}", dialog=f"d{i}")
                self.assertIn("Исправила", text)
                self.assertEqual(len(self.active(f"s{i}")), 1)

    async def test_repeated_correction(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        await self.say("нет, в нижнем ящике", dialog="d1")
        await self.say("наоборот, в верхнем ящике", dialog="d1")
        self.assertEqual(self.active()[0]["title"], "в верхнем ящике")
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(len(self.rows()), 3)

    async def test_second_save_becomes_the_fresh_one(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        await self.say("запомни, что ключи в ящике", dialog="d1")
        text = await self.say("нет, в полке", dialog="d1")
        self.assertIn("Исправила", text)
        self.assertIn("ключи в ящике", text)
        # Первой записи не трогаем: исправляется только самая свежая.
        self.assertEqual({r["title"] for r in self.active()}, {"корм в шкафу", "в полке"})

    async def test_correction_foreign_dialog(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        text = await self.say("нет, в нижнем ящике", dialog="d2")
        self.assertIn("другого разговора", text)
        self.assertEqual(self.active()[0]["title"], "корм в шкафу")  # исходная целая

    async def test_correction_expired(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        jid = self.active()[0]["id"]
        self.a.store.set_context("s", pending="memory_fresh", id=jid, dialog="d1",
                                 ts=time.time() - 400)
        text = await self.say("нет, в нижнем ящике", dialog="d1")
        self.assertIn("устарела", text)
        self.assertEqual(self.active()[0]["title"], "корм в шкафу")
        self.assertEqual(self.a.store.context("s"), {})

    async def test_decline_after_save_is_not_a_correction(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        self.assertIsNone(await self.say("нет, не надо", dialog="d1"))
        self.assertIsNone(await self.say("нет, спасибо", dialog="d1"))
        self.assertEqual(self.active()[0]["title"], "корм в шкафу")
        self.assertEqual(len(self.rows()), 1)

    async def test_vague_delete_asks_instead(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        text = await self.say("удали из памяти это", dialog="d1")
        self.assertIn("Что именно удалить", text)
        self.assertEqual(len(self.active()), 1)

    async def test_correction_without_fresh_record_is_not_hijacked(self):
        self.assertIsNone(await self.say("нет, в нижнем ящике", dialog="d9"))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.a.store.context("s"), {})

    async def test_non_correction_keeps_fresh_context(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        self.assertIsNone(await self.say("не записывай", dialog="d1"))
        text = await self.say("нет, в нижнем ящике", dialog="d1")
        self.assertIn("Исправила", text)


class GuardTests(NoteDialogTests):
    async def test_where_without_record(self):
        text = await self.say("а где корм?", dialog="d1")
        self.assertIn("ничего не записано", text)
        self.assertEqual(self.rows(), [])

    async def test_reminder_is_not_a_note(self):
        text = await self.say("напомни завтра купить корм", dialog="d1")
        self.assertIsNotNone(text)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.notes(), [])

    async def test_forget_pronoun_deletes_nothing(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        await self.say("запомни, что ключи в ящике", dialog="d1")
        text = await self.say("забудь это", dialog="d1")
        self.assertIn("Что именно забыть", text)
        self.assertEqual(len(self.active()), 2)

    async def test_forget_explicit_object_still_works(self):
        await self.say("запомни, что корм в шкафу", dialog="d1")
        text = await self.say("забудь корм", dialog="d1")
        self.assertIn("Забыла", text)
        self.assertEqual(self.rows(), [])

    async def test_zero_false_records_over_guard_phrases(self):
        for phrase in ("не записывай", "а где корм?", "напомни завтра купить корм",
                       "забудь это", "нет, в нижнем ящике"):
            await self.say(phrase, dialog="d1")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.notes(), [])


if __name__ == "__main__":
    unittest.main()