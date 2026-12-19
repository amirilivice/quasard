import unittest
from unittest.mock import AsyncMock

from alice_server import lotok, vacuum


class LotokTests(unittest.IsolatedAsyncioTestCase):
    async def test_litter_command_is_not_vacuum_command(self):
        for text in ("убери лоток", "эй говно убери лоток", "почисти лоток", "начни очистку лотка"):
            self.assertTrue(lotok.match(text))
            self.assertIsNone(vacuum.match(text))
        for text in ("убери кухню", "уберись", "что такое лоток"):
            self.assertFalse(lotok.match(text))

    async def test_busy_box_is_not_started_again(self):
        client = lotok.Lotok()
        client._request = AsyncMock(return_value={"state": "cleaning"})
        self.assertEqual(await client.clean(), "Лоток уже убирается.")
        client._request.assert_awaited_once_with("GET", "/device")

    async def test_device_interlock_is_respected(self):
        client = lotok.Lotok()
        client._request = AsyncMock(return_value={
            "state": "blocked",
            "actions": [{"id": "start_clean_up", "enabled": False, "reason": "Внутри животное"}],
        })
        self.assertEqual(await client.clean(), "Внутри животное")
        self.assertEqual(client._request.await_count, 1)

    async def test_ready_box_gets_one_real_clean_command(self):
        client = lotok.Lotok()
        client._request = AsyncMock(side_effect=[
            {"serial": "C10", "state": "ready", "actions": [{"id": "start_clean_up", "enabled": True}]},
            {"action": {"id": "job", "phase": "accepted", "confirmed": True}},
        ])
        self.assertEqual(await client.clean(), "Начинаю очистку лотка.")
        client._request.assert_any_await("POST", "/devices/C10/actions", {"action": "start_clean_up"})
        self.assertEqual(client._request.await_count, 2)

    async def test_unconfirmed_command_is_not_reported_as_started(self):
        client = lotok.Lotok()
        client._request = AsyncMock(side_effect=[
            {"serial": "C10", "state": "ready", "actions": [{"id": "start_clean_up", "enabled": True}]},
            {"action": {"id": "job", "phase": "completed", "confirmed": False}},
        ])
        self.assertIn("не подтвердил", await client.clean())

    async def test_missing_serial_is_spoken_failure_not_keyerror(self):
        client = lotok.Lotok()
        client._request = AsyncMock(return_value={
            "state": "ready", "actions": [{"id": "start_clean_up", "enabled": True}],
        })
        self.assertEqual(await client.clean(), "Не удалось связаться с лотком. Попробуй ещё раз.")

    async def test_unknown_room_label_falls_back_without_keyerror(self):
        client = vacuum.Vacuum()
        client._request = AsyncMock(return_value={"status": "ok"})
        reply = await client.execute(vacuum.VacuumCommand(room="балкон", mode="dry"))
        self.assertIn("балкон", reply)


