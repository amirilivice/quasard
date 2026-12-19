"""Раунд 50/51: надёжное голосовое дополнение заметок.

«К заметке про корм допиши: ...» привязывается к ID единственной заметки и
свежему диалогу; «и ещё добавь: ...» продолжает то же дополнение. Дедупликация
— только повтор доставки того же подтверждённого идентификатора события на той
же станции и в том же диалоге; два намеренных одинаковых события с разными
идентификаторами (или без них) добавляются оба. Только синтетическая SQLite и
моки сервисов — живые записи и устройства не трогаются.
"""
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from alice_server.assistant import Assistant
from alice_server.config import Config
from alice_server.uniproxy import UniproxySession


class NoteAppendTests(unittest.IsolatedAsyncioTestCase):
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

    async def say(self, text, device="s", dialog=None, event=None):
        if event is None:
            return await self.a.handle(device, text, dialog=dialog)
        return await self.a.handle(device, text, dialog=dialog, event=event)

    def notes(self, device="s"):
        return self.a.store.items(device, "note")

    def seed_note(self, title="корм в шкафу", device="s"):
        return self.a.store.add_item(device, "note", title)

    async def test_task_scenario_both_phrases(self):
        """Обе фразы задания: дополнение и продолжение в том же свежем диалоге."""
        self.seed_note()
        r = await self.say("К заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        self.assertIsNotNone(r)
        note = self.notes()[0]
        self.assertTrue(note["title"].startswith("корм в шкафу"))
        self.assertIn("купить еще два пауча", note["title"])
        self.assertEqual(len(self.notes()), 1)  # новая заметка не создана
        r = await self.say("И ещё добавь: проверить остаток", dialog="d1", event="ev-2")
        self.assertIsNotNone(r)
        note = self.notes()[0]
        self.assertIn("проверить остаток", note["title"])
        self.assertEqual(len(self.notes()), 1)

    async def test_word_order_variants(self):
        self.seed_note()
        r = await self.say("добавь к заметке про корм: купить корм", dialog="d1", event="ev-1")
        self.assertIsNotNone(r)
        r = await self.say("допиши к заметке про корм: ещё один упаковку", dialog="d1", event="ev-2")
        self.assertIsNotNone(r)
        title = self.notes()[0]["title"]
        self.assertIn("купить корм", title)
        self.assertIn("еще один упаковку", title)
        self.assertEqual(len(self.notes()), 1)

    async def test_two_separate_events_same_text_both_append(self):
        """Два отдельных события в одном диалоге без идентификаторов: обе записи."""
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1")
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1")
        self.assertEqual(self.notes()[0]["title"].count("пауча"), 2)

    async def test_two_events_different_ids_both_append(self):
        """Разные идентификаторы — разные события, текст не тождествует событие."""
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        r = await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-2")
        self.assertNotIn("уже добавлено", r.text.lower())
        self.assertEqual(self.notes()[0]["title"].count("пауча"), 2)

    async def test_same_id_redelivery_single_record(self):
        """Повтор доставки того же подтверждённого ID — максимум одна запись."""
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-9")
        r = await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-9")
        self.assertIn("уже добавлено", r.text.lower())
        self.assertEqual(self.notes()[0]["title"].count("пауча"), 1)

    async def test_same_id_redelivery_after_cancel_no_write(self):
        """Повтор того же ID после отмены ничего не дописывает."""
        self.seed_note()
        await self.say("к заметке про корм допиши: купить паучей", dialog="d1", event="ev-7")
        r = await self.say("отмена", dialog="d1")
        self.assertIsNotNone(r)
        self.assertIn("отменила", r.text.lower())
        await self.say("к заметке про корм допиши: купить паучей", dialog="d1", event="ev-7")
        self.assertEqual(self.notes()[0]["title"].count("паучей"), 1)

    async def test_same_id_other_device_appends(self):
        """Тот же ID на другой станции — независимое событие, запись своя."""
        self.seed_note("корм в шкафу", device="s1")
        self.seed_note("корм в шкафу", device="s2")
        await self.say("к заметке про корм допиши: паучи", device="s1", dialog="d1", event="ev-5")
        await self.say("к заметке про корм допиши: паучи", device="s2", dialog="d1", event="ev-5")
        self.assertIn("паучи", self.notes("s1")[0]["title"])
        self.assertIn("паучи", self.notes("s2")[0]["title"])

    async def test_missing_target_is_not_created(self):
        self.seed_note()
        r = await self.say("к заметке про пыль допиши: купить наполнитель", dialog="d1", event="ev-1")
        self.assertIsNotNone(r)
        self.assertIn("не нашла", r.text.lower())
        self.assertEqual(len(self.notes()), 1)  # новая заметка не создана
        self.assertNotIn("наполнитель", self.notes()[0]["title"])

    async def test_multiple_notes_no_guessing(self):
        self.seed_note("корм для кота в шкафу")
        self.seed_note("корм для собаки на балконе")
        r = await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        self.assertIsNotNone(r)
        self.assertTrue(r.listen)
        joined = " ".join(n["title"] for n in self.notes())
        self.assertNotIn("пауча", joined)  # ничего не записано
        self.assertEqual(len(self.notes()), 2)

    async def test_followup_stale_context_writes_nothing(self):
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        self.a.store.set_context("s", pending="note_append", ids=[self.notes()[0]["id"]],
                                 dialog="d1", ts=time.time() - 70)
        await self.say("и ещё добавь: проверить остаток", dialog="d1", event="ev-2")
        self.assertNotIn("остаток", self.notes()[0]["title"])

    async def test_followup_other_dialog_writes_nothing(self):
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        await self.say("и ещё добавь: проверить остаток", dialog="d2", event="ev-2")
        self.assertNotIn("остаток", self.notes()[0]["title"])

    async def test_cancelled_context_writes_nothing(self):
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        r = await self.say("отмена", dialog="d1")
        self.assertIsNotNone(r)
        self.assertIn("отменила", r.text.lower())
        await self.say("и ещё добавь: проверить остаток", dialog="d1", event="ev-2")
        self.assertNotIn("остаток", self.notes()[0]["title"])

    async def test_deleted_note_followup_is_said_not_written(self):
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        self.a.store.change_item("s", self.notes()[0]["id"], delete=True)
        r = await self.say("и ещё добавь: проверить остаток", dialog="d1", event="ev-2")
        self.assertIsNotNone(r)
        self.assertIn("уже нет", r.text.lower())
        self.assertEqual(self.notes(), [])

    async def test_other_device_unaffected(self):
        self.seed_note("корм в шкафу", device="s1")
        await self.say("к заметке про корм допиши: купить ещё два пауча", device="s1", dialog="d1", event="ev-1")
        self.assertIn("пауча", self.notes("s1")[0]["title"])
        r = await self.say("к заметке про корм допиши: купить ещё два пауча", device="s2", dialog="d1", event="ev-1")
        self.assertIsNotNone(r)
        self.assertIn("не нашла", r.text.lower())
        self.assertEqual(self.notes("s2"), [])

    async def test_followup_without_context_writes_nothing(self):
        self.seed_note()
        await self.say("и ещё добавь: проверить остаток", dialog="d1")
        self.assertEqual(self.notes()[0]["title"], "корм в шкафу")

    async def test_timer_extension_not_hijacked(self):
        """«добавь ещё N» — порядок слов таймера, дополнение заметки его не перехватывает."""
        self.seed_note()
        await self.say("к заметке про корм допиши: купить ещё два пауча", dialog="d1", event="ev-1")
        await self.say("добавь ещё 5 минут", dialog="d1", event="ev-2")
        self.assertEqual(self.notes()[0]["title"].count("5 минут"), 0)

    async def test_existing_note_branches_untouched(self):
        r = await self.say("добавь молоко в покупки", dialog="d1")
        self.assertIn("добавила", r.text.lower())
        self.assertEqual([i["title"] for i in self.a.store.items("s", "shopping")], ["молоко"])
        self.seed_note("корм в шкафу")
        r = await self.say("в заметке про корм замени шкафу на полке", dialog="d1")
        self.assertIn("заменила", r.text.lower())
        self.assertEqual(self.notes()[0]["title"], "корм в полке")  # фрагмент «шкафу»→«полке», предлог цел
        r = await self.say("запиши заметку корм на полке и воду", dialog="d1")
        self.assertIn("сохранена", r.text.lower())


class DeliveryIdContractTests(unittest.IsolatedAsyncioTestCase):
    """Контракт post-ASR: uniproxy передаёт идентификатор доставки (messageId) в handle()."""

    async def _answer(self, ref, request_id, text):
        assistant = SimpleNamespace(
            notification=AsyncMock(return_value=None),
            handle=AsyncMock(return_value=SimpleNamespace(text="Хорошо", listen=False)),
            conversational=Mock(return_value=False))
        session = UniproxySession.__new__(UniproxySession)
        session.device_id = "s"
        session.session_id = "dlg"
        session.svc = SimpleNamespace(assistant=assistant)
        spoken = []

        async def speak(ref_, req_, seq_, it, directives, *args, **kw):
            spoken.extend([x async for x in it])

        session._speak_sentences = speak
        await session._answer(ref, request_id, 1, text)
        return assistant

    async def test_message_id_passed_as_event(self):
        assistant = await self._answer("msg-1", "req-1", "к заметке про корм допиши: паучей")
        kwargs = assistant.handle.await_args.kwargs
        self.assertEqual(kwargs["dialog"], "dlg")
        self.assertEqual(kwargs["event"], "msg-1")

    async def test_second_event_has_other_id(self):
        assistant = await self._answer("msg-2", "req-2", "к заметке про корм допиши: паучей")
        self.assertEqual(assistant.handle.await_args.kwargs["event"], "msg-2")

    async def test_request_id_fallback_when_no_message_id(self):
        assistant = await self._answer("", "req-9", "к заметке про корм допиши: паучей")
        self.assertEqual(assistant.handle.await_args.kwargs["event"], "req-9")


if __name__ == "__main__":
    unittest.main()