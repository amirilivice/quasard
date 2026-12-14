"""Обслуживание дома: расходники лотка, счётчики и напоминания о них.

Лоток сам отдаёт заполненность контейнера, остаток дезодоранта, посещения и
последние уборки — здесь только читаем это, формулируем по-человечески и
напоминаем. Никаких действий без явной просьбы пользователя.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

import httpx

from .assistant_time import say_due
from .intents import _number

DEODORANT_WARN_DAYS = 5
WASTE_WARN_RATIO = 0.8
READ_TIMEOUT = 4.0


@dataclass
class Consumables:
    ok: bool = False
    error: str = ""
    state: str = ""
    waste_percent: int | None = None
    waste_uses: int | None = None
    waste_max: int | None = None
    waste_attention: bool = False
    deodorant_days: int | None = None
    visits_today: int | None = None
    cleanings_today: int | None = None
    cat_name: str = ""
    last_cleaning: float | None = None


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def parse(device: dict) -> Consumables:
    """Состояние лотка -> расходники. Неполные или битые поля не ломают отчёт."""
    if not isinstance(device, dict):
        return Consumables(error="лоток ответил некорректно")
    out = Consumables(ok=True, state=str(device.get("state") or ""))
    waste = device.get("waste_bin") if isinstance(device.get("waste_bin"), dict) else {}
    out.waste_percent = _int(waste.get("percent"))
    out.waste_uses = _int(waste.get("uses"))
    out.waste_max = _int(waste.get("max_uses"))
    out.waste_attention = bool(waste.get("needs_attention")) or (
        out.waste_uses is not None and out.waste_max and out.waste_uses / out.waste_max >= WASTE_WARN_RATIO)
    deodorant = device.get("deodorant") if isinstance(device.get("deodorant"), dict) else {}
    out.deodorant_days = _int(deodorant.get("days_left"))
    today = device.get("today") if isinstance(device.get("today"), dict) else {}
    out.visits_today = _int(today.get("visits"))
    out.cleanings_today = _int(today.get("cleanings"))
    visit = device.get("last_visit") if isinstance(device.get("last_visit"), dict) else {}
    out.cat_name = str(visit.get("cat_name") or "")
    stamp = (device.get("last_cleaning") or {}).get("ts") if isinstance(device.get("last_cleaning"), dict) else None
    if isinstance(stamp, (int, float)) and stamp > 0:
        out.last_cleaning = stamp / 1000 if stamp > 1e11 else stamp
    return out


async def read(lotok, timeout: float = READ_TIMEOUT) -> Consumables:
    """Один запрос к лотку; любая неисправность превращается в ok=False, а не в исключение."""
    try:
        return parse(await asyncio.wait_for(lotok._request("GET", "/device"), timeout))
    except asyncio.TimeoutError:
        return Consumables(error="лоток не ответил вовремя")
    except Exception as exc:  # noqa: BLE001 — сервис может лежать, отчёт всё равно нужен
        return Consumables(error=str(exc) or "лоток не ответил")


def waste_phrase(c: Consumables) -> str:
    if c.waste_attention:
        detail = (f"использован {c.waste_uses} раз из {c.waste_max}"
                  if c.waste_uses is not None and c.waste_max else
                  (f"заполнен на {c.waste_percent} процентов" if c.waste_percent is not None else ""))
        return "Контейнер лотка пора опорожнить" + (": " + detail if detail else "") + "."
    if c.waste_percent is not None:
        return f"Контейнер лотка заполнен на {c.waste_percent} процентов."
    return ""


def issues(c: Consumables) -> list[str]:
    """Что стоит озвучить непрошено: только то, что требует внимания."""
    if not c.ok:
        return []
    out = []
    waste = waste_phrase(c)
    if c.waste_attention and waste:
        out.append(waste)
    if c.deodorant_days is not None and c.deodorant_days <= DEODORANT_WARN_DAYS:
        out.append(f"Дезодорант в лотке заканчивается: хватит примерно на {_number(c.deodorant_days)} "
                   f"{_plural_days(c.deodorant_days)}. Стоит заказать новый.")
    return out


def kinds(c: Consumables) -> list[str]:
    """Короткие метки проблем — чтобы одно и то же не напоминали дважды."""
    if not c.ok:
        return []
    out = []
    if c.waste_attention:
        out.append("waste")
    if c.deodorant_days is not None and c.deodorant_days <= DEODORANT_WARN_DAYS:
        out.append("deodorant")
    return out


def short_line(c: Consumables) -> str:
    """Одна строка для отчёта о доме и для карточки «Сегодня»; пустая — если всё в порядке."""
    if not c.ok:
        return ""
    parts = []
    if c.waste_attention:
        parts.append(f"Контейнер лотка заполнен на {c.waste_percent or '?'} процентов — пора опорожнить.")
    if c.deodorant_days is not None and c.deodorant_days <= DEODORANT_WARN_DAYS:
        parts.append(f"Дезодоранта хватит примерно на {_number(c.deodorant_days)} "
                     f"{_plural_days(c.deodorant_days)}.")
    return " ".join(parts)


def report(c: Consumables, tz: str = "Europe/Moscow") -> str:
    """Подробный ответ на «что с расходниками»."""
    if not c.ok:
        return "Сейчас не удалось прочитать расходники лотка. Попробуй чуть позже."
    parts = []
    if c.waste_attention:
        used = (f"{_number(c.waste_uses)} из {_number(c.waste_max)} использований"
                if c.waste_uses is not None and c.waste_max is not None else "")
        parts.append("Контейнер лотка пора опорожнить" + (f": {used}." if used else "."))
    elif c.waste_percent is not None:
        parts.append(f"Контейнер лотка заполнен на {_number(c.waste_percent)} процентов, всё в порядке.")
    if c.deodorant_days is not None:
        if c.deodorant_days <= DEODORANT_WARN_DAYS:
            parts.append(f"Дезодоранта осталось примерно на {_number(c.deodorant_days)} "
                         f"{_plural_days(c.deodorant_days)} — стоит заказать новый.")
        else:
            parts.append(f"Дезодоранта хватит примерно на {_number(c.deodorant_days)} {_plural_days(c.deodorant_days)}.")
    if c.cleanings_today:
        parts.append(f"Сегодня лоток убирался {_number(c.cleanings_today)} {plural_times(c.cleanings_today)}.")
    if c.last_cleaning:
        parts.append("Последняя уборка — " + say_due(c.last_cleaning, tz) + ".")
    return " ".join(parts) or "Расходники лотка в порядке."


async def run_action(lotok, action_id: str, success: str, failure: str) -> str:
    """Запускает штатное действие лотка; результат проверяем по ответу устройства."""
    try:
        state = await lotok._request("GET", "/device")
        action = next((a for a in state.get("actions", []) if a.get("id") == action_id), None)
        if action is None:
            return failure
        if not action.get("enabled"):
            return action.get("reason") or failure
        serial = state.get("serial")
        if not serial:
            return failure
        result = await lotok._request("POST", f"/devices/{serial}/actions", {"action": action_id})
        record = result.get("action") if isinstance(result, dict) else None
        if isinstance(record, dict) and record.get("phase") == "failed":
            return record.get("message") or failure
        return success
    except RuntimeError as exc:
        return str(exc)
    except Exception:  # noqa: BLE001 — сеть и разбор ответа не должны ронять диалог
        return failure


async def handle_voice(assistant, t: str) -> object:
    """Голосовые команды обслуживания. Возвращает Reply или None (фраза не про нас)."""
    from .assistant import Reply

    if re.search(r"\bрасходник", t) or \
            re.fullmatch(r"(?:что|как)\s+(?:с\s+)?(?:контейнер\w*)(?:\s+в\s+порядке)?", t) or \
            re.fullmatch(r"лоток\s+в\s+порядке", t):
        return Reply(report(await read(assistant.svc.lotok), assistant.tz))

    if re.search(r"(?:опорожнил|опорожнила|спорожнил)\b.*\bконтейнер"
                 r"|(?:сброс|сбрасывай|обнул|обнов)\w*\s+сч[её]тчик|сч[её]тчик\s+контейнера", t) \
            or re.fullmatch(r"контейнер (?:опорожн[её]н|пустой)", t):
        text = await run_action(assistant.svc.lotok, "reset_counter",
                                "Счётчик контейнера обнулён. Спасибо, что опорожнил.",
                                "Не получилось обнулить счётчик. Проверь лоток в приложении.")
        return Reply(text)

    if re.search(r"\bразровн\w+", t) and re.search(r"\bнаполнител|\bлоток", t):
        text = await run_action(assistant.svc.lotok, "start_flatten",
                                "Разравниваю наполнитель.",
                                "Не получилось разровнять наполнитель. Проверь лоток в приложении.")
        return Reply(text)

    cleaned = re.search(r"\b(?:почистил\w*|чистил\w*|убирал\w*|очищ\w*л\w*)\b", t)
    if (re.search(r"\bлоток\b", t) and cleaned) or \
            (re.search(r"\bпоследн\w+\b", t) and re.search(r"\bуборк\w+\b", t) and re.search(r"\bлоток\b", t)):
        c = await read(assistant.svc.lotok)
        if not c.last_cleaning:
            return Reply("Не нашла время последней уборки лотка.")
        return Reply("Последняя уборка лотка — " + say_due(c.last_cleaning, assistant.tz) + ".")

    if re.search(r"\bсколько\b.*\b(?:ходил|заходил|бывал|посещени\w*)", t) and re.search(r"\bкот\w*|\bпитомец|\bлоток", t):
        c = await read(assistant.svc.lotok)
        if c.visits_today is None:
            return Reply("Счётчик посещений сегодня недоступен.")
        who = c.cat_name or "питомец"
        return Reply(f"Сегодня {who} был в лотке {_number(c.visits_today)} "
                     f"{plural_times(c.visits_today)}."
                     + (f" Уборок: {_number(c.cleanings_today)}." if c.cleanings_today else ""))
    return None


def _plural_days(n: int) -> str:
    return "дней" if 11 <= n % 100 <= 14 else {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(n % 10, "дней")


def plural_times(n: int) -> str:
    if 11 <= n % 100 <= 14:
        return "раз"
    return {1: "раз", 2: "раза", 3: "раза", 4: "раза"}.get(n % 10, "раз")