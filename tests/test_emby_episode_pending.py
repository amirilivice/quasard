"""«Хочу посмотреть <сериал>» без номера: уточнение сезона и серии в том же диалоге.

Одно короткое уточнение при однозначном локальном сериале; ответ с номерами в том же
свежем диалоге отправляет ровно одну команду; каталог недоступен, несколько совпадений,
устаревший диалог или новая команда не запускают ничего. Синтетика и моки, ноль устройств.
"""
import contextlib
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import alice_server.assistant_store as store_mod
from alice_server.assistant import Assistant
from alice_server.config import Config
from alice_server.emby_commands import match as emby_match


@contextlib.contextmanager
def aged_clock(seconds):
    """Управляемые часы: время store читается как base + seconds, без реального ожидания."""
    base = time.time()
    real = store_mod.time
    store_mod.time = SimpleNamespace(time=lambda: base + seconds)
    try:
        yield
    finally:
        store_mod.time = real


class EpisodeChoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        cfg.memory.enabled = False
        self.series = [{"Id": "s1", "Name": "Клиника", "Type": "Series"}]
        self.svc = SimpleNamespace(
            cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
            emby=SimpleNamespace(exact_playback_titles=AsyncMock(return_value=self.series),
                                 execute=AsyncMock(return_value="Включила серию."),
                                 last_series=None),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:1", execute=AsyncMock()),
            lotok=None, music=SimpleNamespace(player_states={}, sessions={}))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    def ctx(self):
        return self.a.store.context("d")

    async def test_pair_end_to_end_sends_one_command(self):
        first = await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        self.assertIsNotNone(first)
        self.assertTrue(first.listen, "уточнение должно держать микрофон открытым")
        self.assertIn("сезон и серия", first.text)
        self.svc.emby.execute.assert_not_called()
        self.assertEqual(self.ctx().get("pending"), "emby_episode")
        second = await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_called_once()
        cmd = self.svc.emby.execute.await_args[0][0]
        self.assertEqual((cmd.action, cmd.season, cmd.episode, cmd.title),
                         ("episode", 11, 9, "Клиника"))
        self.assertIsNone(self.ctx().get("pending"), "контекст уточнения закрыт после запуска")
        self.assertIsNotNone(second)

    async def test_new_command_breaks_context_without_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        await self.a.handle("d", "какие таймеры у меня", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_stale_dialog_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        reply = await self.a._episode_choice_reply(
            "d", "одиннадцатый сезон, девятая серия",
            "11 сезон, 9 серия", self.ctx(), "dlg2")
        self.svc.emby.execute.assert_not_called()
        self.assertTrue(reply.listen)
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_unparseable_answer_clears_and_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        reply = await self.a._episode_choice_reply(
            "d", "включи музыку", "включи музыку", self.ctx(), "dlg1")
        self.assertIsNone(reply, "новая команда идёт обычным маршрутом")
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_ambiguous_catalog_does_not_ask(self):
        self.svc.emby.exact_playback_titles = AsyncMock(
            return_value=[{"Id": "a", "Name": "Клиника", "Type": "Series"},
                          {"Id": "b", "Name": "Клиника ( RU)", "Type": "Series"}])
        reply = await self.a._episode_choice_trigger("d", "хочу посмотреть Клинику", "dlg1")
        self.assertIsNone(reply)
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_catalog_down_does_not_ask(self):
        self.svc.emby.exact_playback_titles = AsyncMock(side_effect=OSError("down"))
        reply = await self.a._episode_choice_trigger("d", "хочу посмотреть Клинику", "dlg1")
        self.assertIsNone(reply)
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_movie_title_does_not_ask(self):
        self.svc.emby.exact_playback_titles = AsyncMock(
            return_value=[{"Id": "m", "Name": "Клиника", "Type": "Movie"}])
        reply = await self.a._episode_choice_trigger("d", "хочу посмотреть Клинику", "dlg1")
        self.assertIsNone(reply)
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_negative_phrases_never_reach_launch(self):
        for phrase in ("где посмотреть Клинику", "не хочу смотреть Клинику", "что-нибудь смешное"):
            self.assertIsNone(emby_match(phrase), phrase)
            self.assertIsNone(await self.a._episode_choice_trigger("d", phrase, "dlg1"), phrase)
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")


    async def test_answer_within_ttl_same_dialog_one_call(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        with aged_clock(599):
            await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_called_once()

    async def test_answer_at_ttl_boundary_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        with aged_clock(600):
            await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()

    async def test_answer_after_ttl_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        with aged_clock(700):
            await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()

    async def test_answer_from_other_dialog_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        reply = await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg2")
        self.svc.emby.execute.assert_not_called()
        self.assertTrue(reply is None or reply.listen)

    async def test_answer_from_other_station_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        self.assertEqual(self.a.store.context("d2"), {}, "контекст не утекает на другую станцию")
        await self.a.handle("d2", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()

    async def test_cancel_then_answer_does_not_launch(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        cancel = await self.a.handle("d", "отмена", dialog="dlg1")
        self.assertIsNotNone(cancel, "отмена при уточнении получает ответ, а не тишину")
        await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()

    async def test_repeat_answer_sends_once(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        await self.a.handle("d", "одиннадцатый сезон, девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_called_once()

    async def test_negation_does_not_pickup_stale_intent(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        await self.a.handle("d", "не включай Клинику", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")

    async def test_new_full_command_does_not_pickup_stale_intent(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        await self.a.handle("d", "поставь таймер на 5 минут", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")
        self.assertEqual(len(self.a.store.jobs("d")), 1)

    async def test_incomplete_answer_does_not_pickup_stale_intent(self):
        await self.a.handle("d", "хочу посмотреть Клинику", dialog="dlg1")
        await self.a.handle("d", "девятая серия", dialog="dlg1")
        self.svc.emby.execute.assert_not_called()
        self.assertNotEqual(self.ctx().get("pending"), "emby_episode")


if __name__ == "__main__":
    unittest.main()