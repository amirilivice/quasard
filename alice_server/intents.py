"""Локальные команды, которые выполняем без LLM (быстро и надёжно)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .protocol import client_action

_NUMS = {
    "ноль": 0, "один": 1, "одна": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5,
    "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "максимум": 10, "минимум": 1,
    "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15,
    "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19, "сто": 100,
}
_TENS = {
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90,
}


@dataclass
class IntentResult:
    text: str = ""  # что сказать (пусто — молча)
    directives: list[dict] = field(default_factory=list)
    reset_dialog: bool = False


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е")).split())


def _level(words: list[str]) -> int | None:
    for index, word in enumerate(words):
        if word.isdecimal():
            return int(word)
        if word in _NUMS:
            return _NUMS[word]
        if word in _TENS:
            next_word = words[index + 1] if index + 1 < len(words) else ""
            units = _NUMS.get(next_word, 0)
            return _TENS[word] + (units if units < 10 else 0)
    return None


_OPTIONAL_WORDS = {"алиса", "пожалуйста"}
_STOP_WORDS = {
    "стоп", "stop", "хватит", "замолчи", "молчи", "отмена", "тихо", "помолчи", "отстань", "отбой", "выключись",
}
_STOP_EXTRA = _OPTIONAL_WORDS | {"уже", "все"}
_MUSIC_STOP = re.compile(
    r"(?:стоп|выключи|убери|останови|вырубай|выруби) (?:музыку|музыка)|(?:музыку|музыка) стоп"
)


def _is_stop_phrase(words: list[str]) -> bool:
    """Короткая команда со стоп-словом, допускающая обращение и уточнение."""
    if len(words) > 4:
        return False
    rest = [word for word in words if word not in _OPTIONAL_WORDS]
    return bool(rest and rest[0] in _STOP_WORDS and all(
        word in _STOP_WORDS or word in _STOP_EXTRA for word in rest[1:]
    ))


def match(text: str) -> IntentResult | None:
    t = _norm(text)
    t = re.sub(r"^(алиса|слушай алиса)\s+", "", t)
    words = t.split()
    if not words:
        return None

    if _is_stop_phrase(words):
        return IntentResult()

    address = r"(?:алиса )?(?:пожалуйста )?"
    absolute = r"(?:(?:поставь|сделай|установи|выставь|можно) )?(?:уровень )?громкость\b"
    to_level = r"(?:убавь|прибавь|уменьши|увеличь) (?:громкость|звук) до\b"
    if re.match(rf"{address}(?:{absolute}|{to_level})", t):
        level = _level(words)
        if level is not None and 0 <= level <= 100:
            percent = level
            if level <= 10 and "%" not in text and not re.search(r"\bпроцент(?:а|ов)?\b", t):
                percent = level * 10
            return IntentResult(directives=[client_action("sound_set_level", {
                "new_level": round(percent / 10),
                "new_percent_level": percent,
            })])

    elif re.search(r"\bгромкость\b", t):
        # Сохраняем шкалу 0–10 для остальных формулировок громкости.
        level = _level(words)
        if level is not None and 0 <= level <= 10:
            return IntentResult(directives=[client_action("sound_set_level", {
                "new_level": level,
                "new_percent_level": level * 10,
            })])

    target = r"(?:музыку|музыка|звук|песню|трек|громкость)"
    degree = r"(?:чуть(?: чуть)?|немного)"
    prefix = rf"{address}(?:(?:сделай|сделать|можно) )?(?:{target} )?(?:{degree} )?"
    suffix = rf"(?: {degree})?(?: {target})?(?: {degree})?(?: пожалуйста)?"
    if re.fullmatch(rf"{prefix}(?:погромче|громче|прибавь|увеличь громкость|увеличь звук|еще громче){suffix}", t):
        return IntentResult(directives=[client_action("sound_louder")])
    if re.fullmatch(rf"{prefix}(?:потише|тише|убавь|уменьши громкость|уменьши звук|еще тише){suffix}", t):
        return IntentResult(directives=[client_action("sound_quiter")])  # именно quiter — так у Яндекса

    if re.search(r"\b(включи|запусти)\b.*\b(блютуз|bluetooth)\b", t):
        return IntentResult("Включаю блютуз.", [client_action("start_bluetooth")])
    if re.search(r"\b(выключи|отключи)\b.*\b(блютуз|bluetooth)\b", t):
        return IntentResult("Выключаю блютуз.", [client_action("stop_bluetooth")])

    if re.fullmatch(r"(давай )?(начнем сначала|новый (диалог|разговор)|забудь (все|наш разговор)|сбрось (диалог|контекст))", t):
        return IntentResult("Хорошо, начнём заново.", reset_dialog=True)
    return None


# ------------------------------------------------------------------ музыка

_PLAY = r"(включи|включай|поставь|запусти|сыграй|играй|давай послушаем|хочу послушать)"
_WAVE = r"(музыку|музычку|что нибудь|что-нибудь|мою волну|волну|мою музыку|любимое|радио)"


def match_music(text: str) -> tuple[str, str] | None:
    """Музыкальная команда -> (действие, запрос).

    Действия: wave, search, next, prev, pause, resume, what, like, dislike."""
    t = re.sub(r"^(алиса|слушай алиса)\s+", "", _norm(text))
    if not t:
        return None
    if _MUSIC_STOP.fullmatch(" ".join(word for word in t.split() if word not in _OPTIONAL_WORDS)):
        return "pause", ""
    # «мне нравится», «эта песня мне не нравится»… — короткая фраза-оценка, а не вопрос («что тебе нравится?»)
    words = t.split()
    is_rating = len(words) <= 6 and words[0] not in ("что", "кто", "почему", "как", "какая", "какой", "какие") \
        and "тебе" not in words and not text.strip().endswith("?")
    if re.fullmatch(r"(поставь )?дизлайк|дизлайкни|убери (эту песню|этот трек)|не надо такое", t) or \
            (is_rating and re.search(r"\bне (нравится|понравилось|нравятся)\b", t)):
        return "dislike", ""
    if re.fullmatch(r"(поставь )?лайк|лайкни|добавь в (любимые|избранное|понравившиеся|мне нравится)|"
                    r"(классная|крутая|отличная) (песня|музыка|песенка)", t) or \
            (is_rating and re.search(r"\b(нравится|понравилось|нравятся)\b", t)):
        return "like", ""
    if re.fullmatch(r"(дальше|следующий( трек)?|следующую( песню)?|следующая( песня)?|переключи( трек| песню)?|"
                    r"другую( песню)?|пропусти|включи следующ\w+( трек| песню)?|некст)( пожалуйста)?", t):
        return "next", ""
    if re.fullmatch(r"(назад|предыдущ\w+( трек| песн\w+)?|верни( предыдущ\w+)?( трек| песню)?|включи предыдущ\w+( трек| песню)?)"
                    r"( пожалуйста)?", t):
        return "prev", ""
    if re.fullmatch(r"(пауза|на паузу|поставь на паузу|останови( музыку)?|выключи музыку)( пожалуйста)?", t):
        return "pause", ""
    if re.fullmatch(r"(продолжи|продолжай|играй дальше|сними с паузы|возобнови)( музыку)?( пожалуйста)?", t):
        return "resume", ""
    if re.fullmatch(r"(что|кто) (сейчас |это )?(играет|поет|за песня|за трек)|как называется (эта )?(песня|трек)", t):
        return "what", ""
    m = re.fullmatch(_PLAY + r"( пожалуйста)?( " + _WAVE + r")?( пожалуйста)?", t)
    if m:
        return "wave", ""
    # без глагола — частый ответ в продолжении диалога: «Музыку», «Мою волну давай»
    if re.fullmatch(r"(давай |ну )?(музыку|музычку|мою волну|волну|музыка)( давай| включи| пожалуйста)?", t):
        return "wave", ""
    m = re.fullmatch(_PLAY + r"( пожалуйста)?( песню| песни| трек| альбом| группу| исполнителя| плейлист)? (.+)", t)
    if m:
        query = re.sub(r"\s+пожалуйста$", "", m.group(4)).strip()
        if query and not re.fullmatch(r"(свет|блютуз|bluetooth|телевизор|будильник|таймер)\b.*", query):
            return "search", query
    return None
