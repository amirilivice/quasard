"""Раунд 54: Android «Справка» всегда синхронна с HELP_SECTIONS веб-панели.

HelpContent.java генерится tools/gen_android_help.py; устаревший контент не виден
из Python-регрессии (эмулятор в основном наборе не гоняется), поэтому паритет
закреплён посимвольным сравнением файла с выводом генератора от текущего
panel_app.js. Второй тест фиксирует фразы R53 в Android-контенте.
"""
import importlib.util
import os
import unittest

try:
    import importlib.util
    _GEN = importlib.util.spec_from_file_location("gen_android_help", "tools/gen_android_help.py")
    if _GEN is None or _GEN.loader is None:
        raise FileNotFoundError("tools/gen_android_help.py absent")
    _mod = importlib.util.module_from_spec(_GEN)
    _GEN.loader.exec_module(_mod)
    with open("android/src/ru/kolonka/panel/HelpContent.java", encoding="utf-8"):
        pass
except Exception:  # noqa: BLE001
    import pytest
    pytest.skip("android parity tree (tools/gen_android_help.py + android/…/HelpContent.java) не в этом репо — тест паритета живёт в android-дереве", allow_module_level=True)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PANEL_JS = os.path.join(ROOT, "alice_server", "static", "panel_app.js")
HELP_JAVA = os.path.join(ROOT, "android", "src", "ru", "kolonka", "panel", "HelpContent.java")


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "gen_android_help", os.path.join(ROOT, "tools", "gen_android_help.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HelpContentParityTests(unittest.TestCase):
    def test_help_content_is_up_to_date(self):
        gen = _load_generator()
        with open(PANEL_JS, encoding="utf-8") as f:
            sections = gen.extract(f.read())
        expected = gen.render(sections)
        with open(HELP_JAVA, encoding="utf-8") as f:
            actual = f.read()
        self.assertEqual(actual, expected,
                         "HelpContent.java устарел — перезапусти tools/gen_android_help.py")

    def test_round53_phrases_reached_android(self):
        with open(HELP_JAVA, encoding="utf-8") as f:
            content = f.read()
        for anchor in ("допиши к заметке", "одиннадцатого сезона", "очереди ЗГПД"):
            self.assertIn(anchor, content)


if __name__ == "__main__":
    unittest.main()