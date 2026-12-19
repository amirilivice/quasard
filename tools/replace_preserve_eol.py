#!/usr/bin/env python3
"""Точная замена одного вхождения с сохранением стиля окончаний строк.

Безопасная правка существующих файлов репозитория: определяет доминирующий
стиль окончаний (CRLF/LF), заменяет ровно одно вхождение подстроки и пишет
файл обратно в том же стиле. Обычный read_text/write_text патч сносит CRLF
в LF и превращает точечную правку в whole-file дифф (случалось дважды).

Использование (из корня репо):
  python3 tools/replace_preserve_eol.py <файл> <старое> <новое>
old/new - однострочные точные строки без символов новой строки.
Exit: 0 успех (ровно одно вхождение), 2 неверное число аргументов,
3 вхождений не ровно одно (файл не тронут).
"""
import sys
from pathlib import Path


def detect_eol(text):
    crlf = text.count("\r\n")
    lf_only = text.count("\n") - crlf
    return "crlf" if crlf > lf_only else "lf"


def replace_in_text(text, old, new):
    style = detect_eol(text)
    norm = text.replace("\r\n", "\n")
    count = norm.count(old)
    if count != 1:
        raise ValueError("expected exactly 1 occurrence, found " + str(count))
    out = norm.replace(old, new)
    if style == "crlf":
        out = out.replace("\n", "\r\n")
    return out, count


def main(argv):
    if len(argv) != 4:
        print("usage: replace_preserve_eol.py <file> <old> <new>")
        return 2
    path = Path(argv[1])
    text = path.read_bytes().decode("utf-8")
    try:
        out, count = replace_in_text(text, argv[2], argv[3])
    except ValueError as e:
        print(str(path) + ": ABORT " + str(e))
        return 3
    path.write_bytes(out.encode("utf-8"))
    print(str(path) + ": replacements=" + str(count) + " eol=" + detect_eol(text))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
