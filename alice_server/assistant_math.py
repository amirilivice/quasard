"""Ограниченный числовой разбор: без eval, исполнения Python и угадывания LLM."""
from __future__ import annotations

import ast
import math
import operator
import re

from .emby_commands import spoken_numbers
from .intents import _plural

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod}
UNITS = {
    "мм": ("length", .001), "миллиметр": ("length", .001), "см": ("length", .01), "сантиметр": ("length", .01),
    "м": ("length", 1), "метр": ("length", 1), "км": ("length", 1000), "километр": ("length", 1000),
    "дюйм": ("length", .0254), "фут": ("length", .3048), "миля": ("length", 1609.344),
    "г": ("mass", 1), "грамм": ("mass", 1), "кг": ("mass", 1000), "килограмм": ("mass", 1000), "тонн": ("mass", 1e6),
    "мл": ("volume", 1), "миллилитр": ("volume", 1), "л": ("volume", 1000), "литр": ("volume", 1000),
    "секунд": ("time", 1), "минут": ("time", 60), "час": ("time", 3600), "суток": ("time", 86400),
}


def unit(s):
    if s in UNITS:
        return UNITS[s]
    return next((v for k, v in sorted(UNITS.items(), key=lambda p: -len(p[0])) if len(k) > 2 and s.startswith(k)), None)


def show(value):
    if not math.isfinite(value) or abs(value) > 1e15:
        raise ValueError("number out of range")
    return (f"{value:.8f}".rstrip("0").rstrip(".") if value != 0 else "0").replace(".", ",")


def numeric(node):
    if isinstance(node, ast.Constant) and type(node.value) in (float, int):
        if abs(node.value) > 1e12:
            raise ValueError("large number")
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return (-1 if isinstance(node.op, ast.USub) else 1) * numeric(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        left, right = numeric(node.left), numeric(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 12 or abs(left) > 1e6):
            raise ValueError("large exponent")
        value = OPS[type(node.op)](left, right)
        if not isinstance(value, (int, float)) or abs(value) > 1e15:
            raise ValueError("large result")
        return value
    raise ValueError("unsupported expression")


def _calculate(text):
    for form, number in (("двухсот", "двести"), ("трехсот", "триста"), ("четырехсот", "четыреста"), ("пятисот", "пятьсот"), ("ста", "сто"), ("десяти", "десять"), ("двадцати", "двадцать"), ("пяти", "пять")):
        text = re.sub(r"\b" + form + r"\b", number, text)
    t = spoken_numbers(text).replace(",", ".")
    percent = re.fullmatch(r"(?:сколько (?:будет|составляет) |посчитай |вычисли )?(\d+(?:\.\d+)?) процент\w* от (\d+(?:\.\d+)?)", t)
    if percent:
        return show(float(percent[1]) * float(percent[2]) / 100) + "."
    discount = re.fullmatch(r"(?:сколько будет |посчитай )?(\d+(?:\.\d+)?) (плюс|минус) (\d+(?:\.\d+)?) процент\w*", t)
    if discount:
        return show(float(discount[1]) * (1 + (1 if discount[2] == "плюс" else -1) * float(discount[3]) / 100)) + "."
    conversion = re.fullmatch(r"(?:переведи |сколько (?:будет )?)?(\d+(?:\.\d+)?) ([а-яa-z]+) в ([а-яa-z]+)", t)
    if conversion:
        a, b = unit(conversion[2]), unit(conversion[3])
        if a and b:
            if a[0] != b[0]:
                return "Эти единицы измеряют разные величины."
            value = float(conversion[1]) * a[1] / b[1]
            forms = {("length",1):("метр","метра","метров"), ("length",1000):("километр","километра","километров"), ("length",.01):("сантиметр","сантиметра","сантиметров"), ("mass",1):("грамм","грамма","граммов"), ("mass",1000):("килограмм","килограмма","килограммов"), ("volume",1000):("литр","литра","литров"), ("time",60):("минута","минуты","минут"), ("time",3600):("час","часа","часов")}.get(b)
            label = _plural(abs(int(value)),*forms) if forms and value.is_integer() else forms[1] if forms else conversion[3]
            return show(value) + " " + label + "."
        # Не перехватываем «включи ...» и вопросы географии.
    explicit = re.match(r"(?:посчитай|вычисли|сколько будет|чему равно)\s+", t)
    expression = t[explicit.end():] if explicit else t
    for words, symbol in (("умножить на|умножь на|умножить|помножить на", "*"), ("разделить на|поделить на|раздели на|делить на", "/"), ("в степени", "**"), ("плюс", "+"), ("минус", "-")):
        expression = re.sub(r"\b(?:" + words + r")\b", symbol, expression)
    if not re.fullmatch(r"[\d.\s()+*/%\-]+", expression) or not re.search(r"[+*/%\-]", expression):
        return None
    if len(expression) > 250:
        return "Слишком длинное выражение."
    try:
        tree = ast.parse(expression.strip(), mode="eval")
        if len(list(ast.walk(tree))) > 80:
            raise ValueError("complex expression")
        return show(numeric(tree.body)) + "."
    except ZeroDivisionError:
        return "На ноль делить нельзя."
    except (ValueError, SyntaxError, OverflowError):
        return "Не удалось безопасно посчитать это выражение. Уточни числа и действие."


def calculate(text):
    try:
        return _calculate(text)
    except (ValueError, OverflowError):
        return "Число слишком большое для этого вычисления."
