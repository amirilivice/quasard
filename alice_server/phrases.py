"""Общая обработка фразы активации перед голосовой командой."""
from __future__ import annotations

import os
import re

# Пользовательские wake-слова (мини-колонка, env WAKE_WORDS сервиса kolonka-wake).
# Без env — штатный набор «говно»-форм из конфига сервиса (включая латинскую o).
def _mini_wake_words() -> list[str]:
    env = os.environ.get("WAKE_WORDS", "")
    words = [w.strip().lower() for w in env.split(",") if w.strip()] if env else []
    return words or ["говно", "гавно", "говна", "говне", "гoвно"]

_WAKE = re.compile(
    r"^\s*(?:(?:слушай|эй)[\s,]+)?(?:алиса|алис|олиса|малиса|яндекс)"
    r"(?=$|[^\w])[\s,.!?;:—-]*", re.I,
)


def _mini_wake_pattern() -> re.Pattern:
    alt = "|".join(re.escape(w) for w in sorted(_mini_wake_words(), key=len, reverse=True))
    return re.compile(r"^\s*(?:(?:эй|ну|слушай|да)[\s,]+)?(?<![\w])(?:" + alt + r")\b[\s,.!?;:—-]+", re.I)


# Повторно сказанное wake-word в середине фразы: снимаем только если после него
# ещё есть речь, поэтому названия вроде «фильм Алиса» не страдают.
_WAKE_MID = re.compile(
    r"(?<![\w])(?:алиса|алис|олиса|малиса|яндекс)"
    r"(?=$|[^\w])[\s,.!?;:—-]*(?=\s*\S)", re.I,
)


# Уточняющие «что» и «факт» сохраняют обычную семантику памяти.
# Захватываем исходную речь до normal(), иначе потеряем имена, «ё» и знаки.
DICTATED_REMINDER = re.compile(
    r"(?:(?:пожалуйста|можешь|можно|могла бы ты|будь добра)[, ]+)*"
    r"запомни(?:ть)?[\s:;,.\-—–]+(?:пожалуйста[\s:;,.\-—–]+)?"
    r'(?P<body>(?:[«„“"]\s*)?напомни\b.*)', re.I | re.S)


def _numbered_reply(text: str) -> bool:
    # Используем тот же словарь порядковых числительных, что и при выборе.
    from .emby_commands import spoken_numbers
    option = r"(?:(?:номер|вариант) )?\d+(?: вариант| фильм| дорожку| песню| трек)?"
    return bool(re.fullmatch(
        rf"(?:(?:давай )?не {option} а |(?:включи|поставь|запусти|выбери|давай) )?{option}(?: пожалуйста)?",
        spoken_numbers(normal(text))))


def strip_wake_word(text: str) -> str:
    text = _mini_wake_pattern().sub("", text, count=1)
    question = "?" in text
    for _ in range(2):
        rest = _WAKE.sub("", text, count=1)
        if rest == text:
            break
        text = rest
    text = text.strip()
    # В надиктованном тексте Алиса и Яндекс могут быть именем или названием.
    cleaned = _WAKE_MID.sub("", text).strip()
    lost_question = question and "?" not in cleaned and bool(cleaned)
    if cleaned != text or lost_question:
        from .voice_intent import request_body
        if cleaned != text:
            request = request_body(text)
            if DICTATED_REMINDER.fullmatch(request) or re.match(
                    r"(?:запиши|сохрани|создай) (?:в )?заметк\w*\b", request, re.I):
                return text
        # «Не второй, Алиса? А первый» остаётся вопросом и после удаления обращения.
        if lost_question:
            from .media_choices import selection_request
            from .voice_repairs import media_reply
            body = request_body(cleaned)
            if _numbered_reply(body) or selection_request(body) or media_reply(body):
                return cleaned + "?"
    return cleaned


def normal(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е")).split())


_LATIN_TO_RUSSIAN = str.maketrans(dict(zip("abcdefghijklmnopqrstuvwxyz",
    ("а", "б", "к", "д", "е", "ф", "г", "х", "и", "дж", "к", "л", "м", "н", "о", "п", "к", "р", "с", "т", "у", "в", "в", "кс", "й", "з"))))
_SPOKEN_LATIN = {"red head sound": "Рэд Хэд Саунд", "redheadsound": "Рэд Хэд Саунд",
                 "winmedia": "Вин Медиа", "tvshows": "Ти Ви Шоус", "english": "английский",
                 "russian": "русский"}
_SPOKEN_NUMBERS = ("ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять")


def spoken_list_label(text: str) -> str:
    """Keep Latin titles intelligible in the Russian voice used for lists."""
    def say(match):
        value = match[0].lower()
        return _SPOKEN_LATIN.get(value, value.translate(_LATIN_TO_RUSSIAN))
    return re.sub(r"\bred head sound\b|[a-z]+", say, text, flags=re.IGNORECASE)


def tts_list_parts(text: str) -> list[str]:
    """Read compact semicolon lists as separate phrases; preserve the display text."""
    if not re.search(r";\s+\S", text):
        return [text]
    parts = re.split(r";\s+", text)
    lead = re.match(r"^(.+?[?!])\s+(\d{1,3}[:)]\s+.+)$", parts[0])
    if lead:
        parts[:1] = [lead[1], lead[2]]
    else:
        heading, separator, first_item = parts[0].partition(": ")
        if separator and heading and not heading[-1].isdigit():
            parts[:1] = [heading, first_item]
    def number(match):
        index = int(match[1])
        return "Номер " + (_SPOKEN_NUMBERS[index] if index < len(_SPOKEN_NUMBERS) else str(index)) + ". "
    sentences = []
    for part in parts:
        part = part.strip()
        if part:
            phrase = spoken_list_label(re.sub(r"^(\d{1,3})[:)]\s+", number, part).replace(": ", ". "))
            sentences.append(phrase if phrase.endswith(("?", "!", ".")) else phrase + ".")
    return sentences
