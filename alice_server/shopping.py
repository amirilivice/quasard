"""Shopping commands and short replies about an unchanged list in one voice session."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .assistant_time import normal
from .emby_commands import spoken_numbers
from .intents import _number, _plural

_IN = r"в (?:списке покупок|покупках)"
_TO = r"в (?:список покупок|покупки)"
_FROM = r"из (?:списка )?покупок"
_DONE = r"(?:купил[аи]?|взял[аи]?)"
_REMOVE = r"(?:вычеркни|убери|удали)"
_OTHER_TOPIC = re.compile(r"\b(?:заметк\w*|дело|дела|список дел|к заметке|таймер\w*|будильник\w*|"
                          r"напоминани\w*|секунд\w*|минут\w*|час(?:а|ов)?|музык\w*|фильм\w*|песн\w*|"
                          r"сценари\w*|пылесос\w*|телевизор\w*)\b")
# "Вместо" takes the genitive. Limit conversion to known unambiguous forms.
_GENITIVE = {"молока": "молоко", "хлеба": "хлеб", "батона": "батон", "чая": "чай",
             "кефира": "кефир", "сыра": "сыр", "масла": "масло", "сахара": "сахар",
             "яиц": "яйца", "творога": "творог", "риса": "рис", "сока": "сок"}
_FORBIDDEN = re.compile(
    r"\b(?:или|либо|если|ли|может|не|нет|ой|хотя|лучше|передумал[аи]?|отмена|отбой|а|но|тогда|потом|затем|"
    r"убери|вычеркни|добавь|запиши|удали|замени|исправь|напомни|запомни|поставь|включи|выключи|"
    r"очисти|запусти|останови|купил[аи]?|купить|скажи|покажи|прочитай|отмени|сделай|засеки|"
    r"давай|сейчас|завтра|через|пожалуйста|надо|нужно|когда|сколько|что|еще)\b|[?«»;]|\.{2}|…")
# A bare "и ещё ..." can just as easily continue a different conversation. Only
# infer groceries from a short familiar noun phrase. Explicit additions are open-ended.
_FOOD = re.compile(
    r"(?:(?:два|две|три|четыре|пять|десяток|пачку|бутылку|литр|\d+)(?: литра| пачки| бутылки)? )?"
    r"(?:(?:белый|черный|ржаной|цельнозерновой|красный|зеленый|сливочное|растительное|оливковое|"
    r"твердый|свежий|питьевую|минеральную|куриные|куриную|овсяное|безлактозное) )?"
    r"(?:хлеб[а]?|батон[а]?|молок[оа]|кефир[а]?|йогурт[аы]?|сыр[а]?|творог[а]?|сметан[уаы]|"
    r"масл[оа]|чай|чая|кофе|яйца|яиц|сок[а]?|вод[ауые]|соль|сахар[а]?|мук[ауи]|рис[а]?|"
    r"гречк[ауи]|макароны|овсянк[ауи]|картошк[ауи]|картофель|морков[ьи]|лук[а]?|капуст[ауы]|"
    r"огурцы|помидоры|яблок[аи]|груши|лимоны?|бананы|апельсины|мандарины|мяс[оа]|куриц[ауые]|"
    r"грудк[ауи]|колбас[ауые]|рыб[ауые]|печенье|шоколад|конфеты|мед|хлопья|сливки|чеснок|зелень|"
    r"перец|салат|пельмени|хлебцы|туалетную бумагу|мыло|шампунь|салфетки|корм(?: для кота| для кошки)?)")
_SPLIT = re.compile(r"(?<!\d),|,(?!\d)|\s+(?:(?:и|а) еще|и)\s+")
_REFUSE = "Список не меняла. Назови точные покупки."


@dataclass(frozen=True)
class Request:
    action: str
    item: str = ""
    replacement: str = ""
    implicit: bool = False


def _parse(t, active, asked=False):
    if re.match(r"(?:добавь|запиши|замени|исправь|удали|убери) (?:в |к )?"
                r"(?:заметк\w*|идею|дело|дела|список дел|списка дел|таймер|будильник|напоминание)\b", t):
        return None
    if t in ("список покупок", "что купить", "прочитай список покупок", "покажи покупки",
             "что в списке покупок", "что у меня в списке покупок") or re.fullmatch(
            r"(?:а )?что (?:у нас |у меня |нам |мне )?(?:еще )?(?:осталось|нужно|надо) (?:докупить|купить)", t):
        return Request("list")
    if re.fullmatch(rf"(?:а )?сколько (?:всего )?(?:(?:пунктов|позиций|товаров|продуктов) )?"
                    rf"(?:у нас |у меня )?{_IN}", t):
        return Request("count")
    if t == "очисти список покупок":
        return Request("clear")
    if m := (re.fullmatch(rf"(?:и |а )?еще (?:добавь |запиши )?{_TO} (.+)", t)
             or re.fullmatch(rf"(?:и |а )?еще (?:добавь |запиши )?(.+) {_TO}", t)
             or re.fullmatch(rf"(?:добавь|запиши) {_TO}(?:[: ,]+(.+))?", t)
             or re.fullmatch(rf"(?:добавь|запиши) (.+?) {_TO}", t)):
        return Request("add", m[1] or "")
    if m := (re.fullmatch(rf"{_REMOVE} (.+?) {_FROM}", t)
             or re.fullmatch(rf"{_REMOVE} {_FROM} (.+)", t)):
        return Request("finish", m[1])
    if m := (re.fullmatch(rf"(?:исправь|замени|поменяй) (?:покупку|{_IN}) (.+?) на (.+)", t)
             or re.fullmatch(rf"{_IN} (?:исправь|замени|поменяй) (.+?) на (.+)", t)
             or re.fullmatch(rf"(?:исправь|замени|поменяй) (.+?) на (.+) {_IN}", t)):
        return Request("rename", m[1], m[2])
    if m := re.fullmatch(r"(?:(?:я|мы) )?(?:уже )?купил[аи]? (.+)", t):
        return Request("bought", m[1])
    # Don't interpret a dictated note, a reminder or a new command by its tail.
    if re.match(r"(?:напомни|добавь (?:дело|в дела)|запиши|создай|сохрани|заметка|запомни|"
                r"поставь|включи|выключи|найди|расскажи|поищи|в заметки|к заметке)\b", t):
        return None
    t = t.removeprefix("а ")
    if re.match(r"(?:как|зачем|когда|где|почему|если|какие|кто)\b", t):
        return None
    if m := (re.fullmatch(rf"(.+?) (?:(?:у нас|у меня) )?(?:уже )?есть {_IN}", t)
             or re.fullmatch(rf"{_IN} (?:уже )?есть (.+)", t)
             or re.fullmatch(rf"есть(?: ли)? (.+?) {_IN}", t)
             or re.fullmatch(rf"(?:ты )?добавила (.+?) {_TO}", t)):
        return Request("contains", m[1])
    if m := re.fullmatch(r"(?:надо|нужно) ли (?:нам |мне )?купить (.+)", t):
        return Request("contains", m[1])
    if not active:
        return None
    if t in ("что осталось", "что еще осталось", "что осталось в списке", "что еще в списке"):
        return Request("list")
    if m := (re.fullmatch(r"(.+?) (?:уже )?(?:там |в списке )есть", t)
             or re.fullmatch(r"(.+?) (?:уже )?в списке", t)
             or re.fullmatch(r"(.+?) (?:надо|нужно) купить", t)):
        return Request("contains", m[1])
    if m := (re.fullmatch(rf"(.+?) (?:(?:я|мы) )?(?:уже )?{_DONE}", t)
             or re.fullmatch(rf"(?:я |мы )?(?:уже )?взял[аи]? (.+)", t)):
        return Request("bought", m[1])
    if m := re.fullmatch(r"добавь еще (.+)", t):
        return None if _OTHER_TOPIC.search(m[1]) else Request("add", m[1])
    if m := re.fullmatch(r"(?:и )?еще (добавь |запиши )?(.+)", t):
        if _OTHER_TOPIC.search(m[2]):
            return None
        return Request("add", m[2], implicit=not m[1])
    plain = " ".join(re.sub(r"(?<!\d),|,(?!\d)", " ", t).split())
    if m := re.fullmatch(r"(?:нет )?вместо (\w+) (?:добавь |возьми |лучше )?(.+)", plain):
        return Request("instead", m[1], m[2])
    if m := re.fullmatch(r"(?:нет )?(.+?) (?:пока )?не (?:надо|нужно)", plain):
        return Request("decline", m[1])
    if m := (re.fullmatch(r"(?:нет |ой )?не (.+?) а (.+)", plain)
             or re.fullmatch(r"(?:замени|поменяй) (.+?) на (.+)", plain)
             or re.fullmatch(r"(.+?) замени на (.+)", plain)):
        return Request("replace", m[1], m[2])
    if m := re.fullmatch(r"(?:нет лучше|ой лучше|нет давай лучше) (.+)", plain):
        return Request("last", replacement=m[1])
    if m := (re.fullmatch(r"(?:убери|вычеркни) (.+) из списка", t)
             or re.fullmatch(r"(?:вычеркни|убери из списка) (.+)", t)):
        return Request("finish", m[1])
    if asked and (parts := _parts(t)) and all(_FOOD.fullmatch(x) for x in parts):
        return Request("add", t, implicit=True)
    return None


def _parts(body):
    body = re.sub(r",\s+(?=(?:и|а еще) )", " ", body)
    parts = [s.strip() for s in _SPLIT.split(body)]
    if not all(s and len(s) <= 1000 and re.search(r"\w", s) and not _FORBIDDEN.search(s) for s in parts):
        return []
    return list(dict.fromkeys(parts))


def _addition(body):
    # Correct only a single unambiguous product before writing anything.
    phrase = " ".join(re.sub(r"(?<!\d),|,(?!\d)", " ", body).split())
    if m := re.fullmatch(r"(?:(.+?) (?:ой |нет )?)?не (.+?) а (.+)", phrase):
        if (m[1] and m[1] != m[2]) or len(_parts(m[2])) != 1:
            return []
        return _parts(m[3])
    if m := re.fullmatch(r"(.+?)[ ,]+(?:а[ ,]+)?(?:ой[ ,]+)?(?:нет|хотя)[ ,]+лучше[ ,]+(.+)", body):
        return _parts(m[2]) if len(_parts(m[1])) == 1 else []
    return _parts(body)


def _signature(rows):
    values = [(r["id"], r["title"], r["value"], r["done"], r["created"]) for r in rows]
    return hashlib.sha256(repr(values).encode()).hexdigest()


def respond(store, device, t, raw, dialog, now, prior):
    # Only an explicit answer about clearing can delete the entire voice list.
    # A generic "да" might answer another person in the room.
    if prior.get("shopping_prompt") == "clear":
        if re.fullmatch(r"да[, ]+очисти(?: список(?: покупок)?)?|подтверждаю очистку", t):
            if re.search(r'[?«»"“”]|\.{2}|…', raw):
                return "Список не меняла."
            all_rows = store.items(device, "shopping", True)
            if prior["shopping_focus"] != _signature(all_rows) or store.update_shopping(
                    device, all_rows, clear=True) is None:
                return "Покупки уже изменились. Список не очищала."
            return "Список покупок очищен."
        if t in ("нет", "нет, не надо", "не надо", "отмена", "да", "не очищай", "отбой"):
            return "Список не меняла."
        prior = {}
    req = _parse(t, bool(prior), prior.get("shopping_prompt") == "items")
    if not req:
        return None
    rows = store.items(device, "shopping")
    if prior and prior["shopping_focus"] != _signature(rows):
        req = _parse(t, False)
        if not req:
            return "Покупки уже изменились. Повтори команду целиком."
        prior = {}
    names = [normal(r["title"]) for r in rows]

    def remember(last=None, prompt=None):
        if dialog:
            store.set_context(device, item_kind="shopping", dialog=dialog, ts=now,
                              shopping_focus=_signature(rows), last_purchase=last, shopping_prompt=prompt)

    if req.action == "list":
        remember()
        return "Нужно купить: " + "; ".join(r["title"] for r in rows) + "." if rows else "Список покупок пуст."
    if req.action == "count":
        remember()
        n = len(rows)
        return f"В списке покупок {_number(n) if n < 100 else n} {_plural(n, 'пункт', 'пункта', 'пунктов')}."
    if req.action == "decline":
        if names.count(req.item) == 1:
            remember()
            return f"«{req.item}» пока в списке. Чтобы убрать, скажи «вычеркни {req.item}»."
        return "Список не меняла."
    if req.action == "contains" or (req.action == "bought" and "?" in raw):
        remember()
        if req.item in names:
            return f"«{req.item}» есть в списке покупок."
        if req.action == "bought" and any(r["done"] and normal(r["title"]) == req.item
                                           for r in store.items(device, "shopping", True)):
            return f"«{req.item}» уже отмечено как купленное."
        return f"«{req.item}» нет в списке покупок."
    if re.search(r'[«»"“”]|\.{2}|…', raw) or ("?" in raw and req.action != "add"):
        return "Список не меняла."
    last = None
    if req.action == "clear":
        rows = store.items(device, "shopping", True)
        if not rows:
            return "Список покупок пуст."
        if dialog:
            remember(prompt="clear")
            return "Удалить все покупки, включая отмеченные? Для подтверждения скажи «да, очисти»."
        change = dict(clear=True)
        answer = "Список покупок очищен."
    elif req.action == "add":
        if not req.item:
            if dialog:
                remember(prompt="items")
                return "Что добавить в покупки?"
            return "Назови покупки, например «добавь в покупки яблоки и хлеб»."
        if "?" in raw and not re.match(r"(?:добавь|запиши)\b", t):
            return "Список не меняла."
        parts = _addition(req.item)
        if not parts:
            return _REFUSE
        if req.implicit and not all(_FOOD.fullmatch(s) for s in parts):
            return None
        added = [name for name in parts if name not in names]
        if not added:
            remember()
            return "Это уже есть в покупках."
        change = dict(add=added)
        answer = "Добавила: " + ", ".join(added) + "."
    elif req.action in ("finish", "bought"):
        parts = [req.item] if req.item in names else _parts(req.item)
        if not parts or any(names.count(x) != 1 for x in parts) or _FORBIDDEN.search(req.item):
            return "Не нашла точного совпадения для всех покупок. Список не меняла."
        change = dict(complete=[rows[names.index(x)]["id"] for x in parts])
        answer = "Убрала из покупок: " + ", ".join(parts) + "."
    else:
        if req.action != "rename" and _OTHER_TOPIC.search(req.replacement):
            return _REFUSE
        if req.action == "last":
            targets = [r for r in rows if r["id"] == prior.get("last_purchase")]
            if not _FOOD.fullmatch(req.replacement):
                return _REFUSE
        else:
            allowed = {req.item}
            if req.action == "instead":
                allowed.add(_GENITIVE.get(req.item, req.item))
            targets = [r for r in rows if normal(r["title"]) in allowed]
            if req.action == "rename":
                number = spoken_numbers(req.item)
                if number.isdecimal() and len(number) < 9 and 0 < int(number) <= len(rows):
                    targets = [rows[int(number)-1]]
        if (len(targets) != 1 or req.replacement in names or _parts(req.replacement) != [req.replacement]
                or _FORBIDDEN.search(req.item)):
            return _REFUSE
        last = targets[0]["id"]
        change = dict(rename=(last, req.replacement))
        answer = "Заменила «" + targets[0]["title"] + "» на «" + req.replacement + "»."
    result = store.update_shopping(device, rows, **change)
    if result is None:
        return "Покупки уже изменились. Повтори команду целиком."
    rows = result
    if len(change.get("add", ())) == 1:
        last = rows[-1]["id"]
    if req.action != "clear":
        remember(last)
    return answer
