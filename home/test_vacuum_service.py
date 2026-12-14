import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from vacuum_service import CleanRequest, Controller, room_name


class VacuumTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        properties = SimpleNamespace(
            maps=SimpleNamespace(refresh=AsyncMock(), current_map=0),
            rooms=SimpleNamespace(
                refresh=AsyncMock(), clean_segments=AsyncMock(),
                rooms=[SimpleNamespace(raw_name=name, segment_id=segment) for name, segment in (
                    ("Кабинет", 1), ("кухню", 2), ("Коридор1", 3),
                    ("спальню", 4), ("гостиную", 5), ("прихожую", 6),
                )],
            ),
            status=SimpleNamespace(
                refresh=AsyncMock(), set_cleaning_mode=AsyncMock(),
                current_cleaning_mode_name="vacuum",
            ),
        )
        controller = Controller()
        controller.device = SimpleNamespace(v1_properties=properties)
        return controller, properties

    async def test_room_ids_come_from_device_map(self):
        controller, properties = self.controller()
        for room, segment in (("кабинет", 1), ("кухня", 2), ("коридор", 3),
                              ("спальня", 4), ("гостиная", 5), ("прихожая", 6)):
            result = await controller.clean(CleanRequest(room=room, mode="vacuum"))
            self.assertEqual(result["segment_id"], segment)
            properties.rooms.clean_segments.assert_awaited_with([segment])

    async def test_wet_mode_is_explicit(self):
        controller, properties = self.controller()
        properties.status.current_cleaning_mode_name = "mop"
        await controller.clean(CleanRequest(room="кухня", mode="mop"))
        properties.status.set_cleaning_mode.assert_awaited_once_with("mop")
        properties.rooms.clean_segments.assert_awaited_once_with([2])

    async def test_unconfirmed_mode_does_not_start_cleaning(self):
        controller, properties = self.controller()
        with self.assertRaises(ValueError):
            await controller.clean(CleanRequest(room="кухня", mode="mop"))
        properties.rooms.clean_segments.assert_not_called()

    async def test_missing_room_does_not_change_mode_or_clean(self):
        controller, properties = self.controller()
        properties.rooms.rooms = []
        with self.assertRaises(ValueError):
            await controller.clean(CleanRequest(room="коридор", mode="vacuum"))
        properties.status.set_cleaning_mode.assert_not_called()
        properties.rooms.clean_segments.assert_not_called()

    async def test_ambiguous_names_do_not_start_cleaning(self):
        controller, properties = self.controller()
        properties.rooms.rooms += [SimpleNamespace(raw_name="Коридор2", segment_id=9)]
        with self.assertRaises(ValueError):
            await controller.clean(CleanRequest(room="коридор", mode="vacuum"))
        properties.rooms.clean_segments.assert_not_called()


if __name__ == "__main__":
    unittest.main()
