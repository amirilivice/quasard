"""Генерирует HelpContent.java (контент экрана «Справка» Android) из HELP_SECTIONS веб-панели.

Запуск:  python3 tools/gen_android_help.py [panel_app.js] [HelpContent.java]
По умолчанию берёт панель из каталога репозитория и пишет в android/src/ru/kolonka/panel/.
Контент правится только в panel_app.js — этот файл пересоздаётся, не руками.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "alice_server", "static", "panel_app.js")
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
    ROOT, "android", "src", "ru", "kolonka", "panel", "HelpContent.java")


def extract(text):
    """Вырезает массив HELP_SECTIONS и переводит JS-литерал в JSON (ключи в кавычки, без висячих запятых)."""
    start = text.find("const HELP_SECTIONS = [")
    if start < 0:
        raise SystemExit("В panel_app.js нет HELP_SECTIONS")
    i = text.index("[", start)
    depth = 0
    end = -1
    for j in range(i, len(text)):
        c = text[j]
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                end = j + 1
                break
    if end < 0:
        raise SystemExit("HELP_SECTIONS: не найдена закрывающая скобка")
    body = text[i:end]

    out = []
    k = 0
    in_str = False
    while k < len(body):
        c = body[k]
        if in_str:
            if c == "\\":
                out.append(body[k:k + 2])
                k += 2
                continue
            if c == '"':
                in_str = False
            out.append(c)
            k += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            k += 1
            continue
        m = re.match(r"[A-Za-z_]\w*", body[k:])
        if m and body[k + m.end():k + m.end() + 1].lstrip().startswith(":"):
            out.append('"%s"' % m.group(0))
            k += m.end()
            continue
        if c == ",":
            rest = body[k + 1:].lstrip()
            if rest[:1] in ("]", "}"):
                k += 1
                continue
        out.append(c)
        k += 1
    return json.loads("".join(out))


def java_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render(sections):
    lines = [
        "package ru.kolonka.panel;",
        "",
        "/** Контент экрана «Справка». Сгенерировано из HELP_SECTIONS веб-панели;",
        " * править в panel_app.js и перезапустить tools/gen_android_help.py. */",
        "public final class HelpContent {",
        "",
        "    public static final class Item {",
        "        public final String q;",
        "        public final String a;",
        "",
        "        Item(String q, String a) {",
        "            this.q = q;",
        "            this.a = a;",
        "        }",
        "    }",
        "",
        "    public static final class Section {",
        "        public final String title;",
        "        public final Item[] items;",
        "",
        "        Section(String title, Item[] items) {",
        "            this.title = title;",
        "            this.items = items;",
        "        }",
        "    }",
        "",
        "    public static final Section[] SECTIONS = {",
    ]
    for s in sections:
        lines.append("        new Section(%s, new Item[]{" % java_str(s["title"]))
        for it in s["items"]:
            lines.append("            new Item(%s, %s)," % (java_str(it["q"]), java_str(it["a"])))
        lines.append("        }),")
    lines.append("    };")
    lines.append("")
    lines.append("    private HelpContent() {}")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main():
    with open(SRC, encoding="utf-8") as f:
        sections = extract(f.read())
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(render(sections))
    total = sum(len(s["items"]) for s in sections)
    print("Записано %s: разделов %d, фраз %d" % (OUT, len(sections), total))


if __name__ == "__main__":
    main()