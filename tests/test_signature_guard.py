"""Страж сигнатур: вызовы собственных методов в uniproxy.py должны совпадать с объявлением.

Регрессия 09.12: в _wake_reply пропал позиционный аргумент _speak_sentences, тесты этого не
заметили (тело подменялось моком), и станция озвучила «произошла ошибка».
"""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "alice_server" / "uniproxy.py"


def _find_problems(tree) -> list[str]:
    problems = []
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if not methods:
            continue
        for node in ast.walk(cls):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "self"):
                continue
            fn = methods.get(func.attr)
            if fn is None:
                continue
            args = fn.args
            names = [p.arg for p in list(args.posonlyargs) + list(args.args)]
            defaults = [None] * (len(names) - len(args.defaults)) + list(args.defaults)
            if args.vararg or args.kwarg or any(isinstance(a, ast.Starred) for a in node.args):
                continue
            own = names[1:] if names and names[0] == "self" else names
            given = set(own[: len(node.args)]) | {k.arg for k in node.keywords if k.arg}
            missing = [p for p in own if p not in given and defaults[names.index(p)] is None]
            unknown = [k.arg for k in node.keywords if k.arg and k.arg not in names]
            if missing or unknown:
                problems.append(f"self.{func.attr}() строка {node.lineno}: нет аргумента {missing or unknown}")
    return problems


class CallSiteSignatureTests(unittest.TestCase):
    def test_self_calls_match_their_signatures(self):
        problems = _find_problems(ast.parse(SOURCE.read_text(encoding="utf-8")))
        self.assertEqual(problems, [], "рассогласование аргументов:\n" + "\n".join(problems))

    def test_guard_catches_a_dropped_argument(self):
        tree = ast.parse(
            "class S:\n"
            "    def call(self, a, b, c, d, e, f=False):\n"
            "        self.call(a, b, c, d)\n"
        )
        self.assertTrue(_find_problems(tree))

    def test_guard_catches_an_unknown_keyword(self):
        tree = ast.parse(
            "class S:\n"
            "    def call(self, a):\n"
            "        self.call(a, listen_on_question=False)\n"
        )
        self.assertTrue(_find_problems(tree))


if __name__ == "__main__":
    unittest.main()