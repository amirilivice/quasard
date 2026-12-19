"""Голосовые команды Roborock; управление выполняет локальная служба пылесоса."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

import httpx
from .phrases import strip_wake_word


ROOM_ALIASES = {
    "коридор": "коридор", "коридоре": "коридор",
    "кабинет": "кабинет", "кабинете": "кабинет",
    "прихожая": "прихожая", "прихожую": "прихожая", "прихожей": "прихожая",
    "кухня": "кухня", "кухню": "кухня", "кухне": "кухня",
    "спальня": "спальня", "спальню": "спальня", "спальне": "спальня",
    "гостиная": "гостиная", "гостиную": "гостиная", "гостиной": "гостиная",
}
ROOM_LABELS = {
    "коридор": "в коридор", "кабинет": "в кабинет", "прихожая": "в прихожую",
    "кухня": "на кухню", "спальня": "в спальню", "гостиная": "в гостиную", "все": "во все комнаты",
}


@dataclass(frozen=True)
class VacuumCommand:
    room: str | None
    mode: str
    action: str = "clean"
    reuse_last: bool = False  # Only an omitted destination can refer to an earlier room.


def match(text: str) -> VacuumCommand | None:
    normalized = " ".join(re.sub(r"[^\w\s]", " ", strip_wake_word(text).lower().replace("ё", "е")).split())
    normalized = re.sub(r"^алиса\s+", "", normalized)
    normalized = re.sub(r"^пожалуйста\s+", "", normalized)
    # «а теперь помой», «ну убери» — вводные слова перед командой пылесосу
    normalized = re.sub(r"^(?:(?:а|но|ну|теперь|еще|ещё|давай|потом)\s+)+(?=(?:помой|мой|вымой|помыть|убери|прибери|пропылесос\w*|отправь|пошли|запусти|останови|приостанови|верни))", "", normalized)
    if "лоток" in normalized or "лотка" in normalized:
        return None
    controls = {
        "pause": r"(?:останови|приостанови|поставь на паузу|выключи) (?:робот )?пылесос|(?:останови|приостанови|прекрати) уборку|(?:пылесос стоп|стоп пылесос)",
        "stop": r"(?:отмени|заверши) (?:уборку|задание пылесоса|задание пылесосу)",
        "resume": r"(?:продолжи|продолжай|возобнови) уборку|(?:продолжи|возобнови) работу пылесоса",
        "dock": r"(?:отправь|верни) (?:робот )?(?:пылесос|его) (?:на базу|на зарядку)|пылесос (?:на базу|домой)|(?:вернись|езжай) на базу",
    }
    for action, pattern in controls.items():
        if re.fullmatch(r"(?:" + pattern + r")(?: пожалуйста)?", normalized):
            return VacuumCommand(None, "vacuum", action)
    found = re.fullmatch(
        r"(?:отправь|пошли|запусти)\s+(?:робот\s+)?(?:пылесос(?:а)?|его)(?:\s+(.*))?", normalized
    )
    mop = False
    if found:
        rest = found.group(1) or ""
        mop = re.search(r"\b(?:мыть|помыть|вымыть)\b", rest) is not None
    else:
        if re.search(r"\b(?:песню|песни|трек|альбом|плейлист|лайк|субтитры|избранного|избранное|озвучку|звук)\b", normalized):
            return None
        found = re.fullmatch(
            r"(?:убери|уберись|убирай|прибери|приберись|пропылесось|пропылесоси|"
            r"пропылесосить|начни уборку|запусти уборку|сделай уборку)(?:\s+(.*))?", normalized
        )
        if not found:
            found = re.fullmatch(r"(?:помой|вымой|мой|помыть|вымыть)(?:\s+(.*))?", normalized)
            mop = True
        if not found:
            return None
        rest = found.group(1) or ""
    # An unrecognized room, negation, or interrupted sentence must never
    # silently select the previous destination (which can be the entire flat).
    omitted = all(word in {"мыть", "помыть", "вымыть", "пропылесосить", "убирать", "убраться",
                           "пол", "полы", "пожалуйста"} for word in rest.split()) or rest in ("там же", "там")
    rest = re.sub(r"\b(?:мыть|помыть|вымыть|пропылесосить|убирать|убраться|пожалуйста|в|на|комнату|пол|полы)\b", " ", rest)
    rest = " ".join(rest.split())
    room = ROOM_ALIASES.get(rest)
    if room is None:
        # Only a self-correction between two known rooms, never an enumeration.
        correction = re.fullmatch(
            r"(?:не (\w+) а |(\w+) (?:ой )?(?:нет |хотя )(?:лучше )?(?:не (\w+) а )?)(\w+)", rest)
        if correction:
            first, previous, rejected, replacement = correction.groups()
            old = ROOM_ALIASES.get(first or previous)
            if old and (not rejected or ROOM_ALIASES.get(rejected) == old):
                room = ROOM_ALIASES.get(replacement)
    if rest in ("везде", "все", "всю квартиру", "все комнаты", "во всей квартире", "во всех комнатах"):
        room = "все"
    if normalized in ("уберись", "уберись пожалуйста"):
        room = "все"
    return VacuumCommand(room=room, mode="mop" if mop else "vacuum",
                         reuse_last=room is None and omitted)


class Vacuum:
    def __init__(self) -> None:
        self.base_url = os.environ.get("VACUUM_SERVICE_URL", "http://127.0.0.1:9086").rstrip("/")
        self.last_ok = False  # успешна ли последняя команда: для запоминания комнаты/режима

    async def execute(self, command: VacuumCommand) -> str:
        self.last_ok = False
        if command.action == "clean" and command.room is None:
            return "Уточни комнату: коридор, кабинет, прихожая, кухня, спальня или гостиная."
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(self.base_url + "/" + command.action,
                    json={"room": command.room, "mode": command.mode} if command.action == "clean" else None)
            if response.is_error:
                detail = response.json().get("detail", "Пылесос не ответил.")
                return str(detail)
            result = response.json()
            if result.get("status") != "ok":
                return "Не получилось отправить пылесос."
        except (httpx.HTTPError, ValueError):
            return "Не удалось связаться с пылесосом. Попробуй ещё раз."
        self.last_ok = True
        if command.action != "clean":
            return {"pause": "Останавливаю пылесос.", "stop": "Отменяю уборку.",
                    "resume": "Продолжаю уборку.", "dock": "Отправляю пылесос на базу."}[command.action]
        task = "мыть пол" if command.mode == "mop" else "пылесосить"
        if command.room == "все":
            task = "влажную" if command.mode == "mop" else "сухую"
            return f"Начинаю {task} уборку всей квартиры."
        return f"Отправляю пылесос {ROOM_LABELS.get(command.room, 'в ' + command.room)} {task}."
