"""Разбор свободной фразы сценария: порядок шагов, неизвестные, отрицания, неоднозначность."""
import unittest

from alice_server import scenario_parse as sp


class ScenarioParseTests(unittest.TestCase):
    def test_example_sentence_keeps_order(self):
        steps = sp.parse("выключи телевизор, поставь музыку на паузу и отправь пылесос на базу")
        self.assertEqual([s["status"] for s in steps], ["ok", "ok", "ok"])
        self.assertEqual([s["action"] for s in steps], ["tv_off", "music_off", "vacuum_dock"])

    def test_without_punctuation_still_splits(self):
        steps = sp.parse("выключи телевизор потом поставь музыку на паузу")
        self.assertEqual([s["action"] for s in steps], ["tv_off", "music_off"])

    def test_mop_wins_over_plain_vacuum(self):
        steps = sp.parse("помой всю квартиру")
        self.assertEqual(steps[0]["action"], "vacuum_mop_all")

    def test_room_step_is_marked_unknown_not_guessed(self):
        steps = sp.parse("убери кухню")
        self.assertEqual(steps[0]["status"], "unknown")
        self.assertIn("комнаты", steps[0]["note"])

    def test_negation_is_marked_and_not_a_step_to_save(self):
        steps = sp.parse("не выключай телевизор")
        self.assertEqual(steps[0]["status"], "negation")
        self.assertIsNone(steps[0]["action"])

    def test_pronoun_step_is_ambiguous(self):
        steps = sp.parse("потом сделай потише там")
        self.assertEqual(steps[0]["status"], "ambiguous")
        self.assertIsNone(steps[0]["action"])

    def test_unknown_phrase_is_marked(self):
        steps = sp.parse("сделай что-нибудь приятное")
        self.assertEqual(steps[0]["status"], "unknown")
        self.assertIsNone(steps[0]["action"])

    def test_empty_and_blank_give_no_steps(self):
        self.assertEqual(sp.parse(""), [])
        self.assertEqual(sp.parse("   "), [])

    def test_filler_is_stripped(self):
        steps = sp.parse("пожалуйста выключи телевизор")
        self.assertEqual(steps[0]["action"], "tv_off")

    def test_lotok_actions_recognised(self):
        steps = sp.parse("очисти лоток и разровняй наполнитель")
        self.assertEqual([s["action"] for s in steps], ["lotok_clean", "lotok_flatten"])

    def test_shared_verb_splits_into_ok_and_unknown(self):
        steps = sp.parse("выключи телевизор и музыку")
        self.assertEqual([s["status"] for s in steps], ["ok", "unknown"])
        self.assertEqual(steps[0]["action"], "tv_off")

    def test_tv_on_recognised(self):
        steps = sp.parse("включи телевизор")
        self.assertEqual(steps[0]["action"], "tv_on")

    def test_music_on_recognised(self):
        for phrase in ("включи музыку", "запусти волну", "вруби музыку", "музыку включи"):
            self.assertEqual(sp.classify(phrase)["action"], "music_on", phrase)

    def test_pause_phrases_still_map_to_music_off(self):
        for phrase in ("выключи музыку", "поставь музыку на паузу", "останови плейлист"):
            self.assertEqual(sp.classify(phrase)["action"], "music_off", phrase)

    def test_music_on_keeps_scenario_order(self):
        steps = sp.parse("включи телевизор и включи музыку")
        self.assertEqual([s["action"] for s in steps], ["tv_on", "music_on"])


if __name__ == "__main__":
    unittest.main()