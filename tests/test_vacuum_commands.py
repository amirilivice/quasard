import unittest
from unittest.mock import AsyncMock, patch

from alice_server.vacuum import Vacuum, match


class VacuumCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_robot_controls_do_not_start_new_cleaning(self):
        for text, action in (("останови пылесос", "pause"), ("выключи пылесос", "pause"),
                             ("отмени уборку", "stop"), ("продолжи уборку", "resume"),
                             ("отправь пылесос на базу", "dock")):
            with self.subTest(text=text):
                command = match(text)
                self.assertEqual(command.action, action)
                self.assertIsNone(command.room)

    async def test_all_rooms_in_dry_and_wet_modes(self):
        examples = {
            "в коридор": "коридор", "в кабинет": "кабинет", "в прихожую": "прихожая",
            "на кухню": "кухня", "в спальню": "спальня", "в гостиную": "гостиная",
        }
        for spoken, room in examples.items():
            for mode, word in (("vacuum", ""), ("mop", "мыть ")):
                with self.subTest(room=room, mode=mode):
                    command = match(f"Отправь пылесос {word}{spoken}!")
                    self.assertEqual((command.room, command.mode), (room, mode))

    async def test_unknown_room_never_calls_hardware(self):
        client = Vacuum()
        with patch("alice_server.vacuum.httpx.AsyncClient") as http:
            answer = await client.execute(match("отправь пылесос в детскую"))
        http.assert_not_called()
        self.assertIn("Уточни комнату", answer)

    async def test_unrelated_commands_are_not_vacuum_actions(self):
        for text in ("включи песню пылесос", "что такое пылесос", "режим луны", "выключись",
                     "убери эту песню", "убери трек", "не убирай кухню"):
            self.assertIsNone(match(text))

    async def test_natural_commands(self):
        examples = (
            ("убери кухню", "кухня", "vacuum"),
            ("уберись в коридоре", "коридор", "vacuum"),
            ("пропылесось спальню", "спальня", "vacuum"),
            ("помой пол в прихожей", "прихожая", "mop"),
            ("вымой гостиную", "гостиная", "mop"),
            ("пожалуйста начни уборку в кабинете", "кабинет", "vacuum"),
        )
        for text, room, mode in examples:
            with self.subTest(text=text):
                command = match(text)
                self.assertEqual((command.room, command.mode), (room, mode))

    async def test_bare_cleanup_means_whole_home(self):
        for text in ("уберись", "уберись пожалуйста", "уберись везде"):
            self.assertEqual(match(text).room, "все")
            self.assertEqual(match(text).mode, "vacuum")
        self.assertIsNone(match("убери лоток"))


if __name__ == "__main__":
    unittest.main()
