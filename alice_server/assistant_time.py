"""Русские интервалы и местное календарное время без участия языковой модели."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .emby_commands import spoken_numbers
from .intents import _number, _plural, _day_words

UNITS = r"(?:дн(?:ей|я|и)?|день|час\w*|минут\w*|мин|секунд\w*|сек)"
DURATION = re.compile(r"(?P<n>\d+(?:[.,]\d+)?)\s*(?P<u>" + UNITS + r")\b")
_HOUR_WORDS = {_number(i): i for i in range(24)}
_MINUTE_WORDS = {_number(i): i for i in range(10, 60)}
_ZERO_MINUTES = {_number(i): i for i in range(10)}
_CLOCK_SPOKEN = re.compile(r"\b(в|на) (" + "|".join(re.escape(w) for w in sorted(_HOUR_WORDS, key=len, reverse=True))
                           + ") (" + "|".join(re.escape(w) for w in sorted(_MINUTE_WORDS, key=len, reverse=True)) + r")\b")
_CLOCK_ZERO = re.compile(r"\b(в|на) (" + "|".join(re.escape(w) for w in sorted(_HOUR_WORDS, key=len, reverse=True))
                         + ") ноль (" + "|".join(_ZERO_MINUTES) + r")\b")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
WEEKDAYS = (r"понедельник(?:ам)?", r"вторник(?:ам)?", r"сред[ау]|средам", r"четверг(?:ам)?", r"пятниц[ау]|пятницам", r"суббот[ау]|субботам", r"воскресенье|воскресеньям")



def normal(text):
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[!?«»\";]", "", text)
    return " ".join(text.strip(" .,").split())


_HALF_PAST = {word: hour or 12 for hour, word in enumerate(
    "первого второго третьего четвертого пятого шестого седьмого восьмого девятого десятого одиннадцатого двенадцатого".split()
)}
_TO_HOUR = {word: i for i, word in enumerate(
    "нуля одной двух трех четырех пяти шести семи восьми девяти десяти "
    "одиннадцати двенадцати тринадцати четырнадцати пятнадцати шестнадцати "
    "семнадцати восемнадцати девятнадцати двадцати".split()
)}
_TO_HOUR["четверти"] = 15
_HOURS = {k: v for k, v in _HOUR_WORDS.items() if 1 <= v <= 12}
_HOURS["час"] = 1
_PAST = {**{_number(i, True): i for i in range(1, 31)}, "одну": 1}
_PAST_CLOCK = re.compile(
    r"\b(?:(?:в|на|к) )?(?:(?:половин[еу]|пол ?|четверть) ?|("
    + "|".join(_PAST) + r"|[1-9]|[12]\d|30) минут[уы]? )(" + "|".join(_HALF_PAST) + r")\b")
_BEFORE_CLOCK = re.compile(
    r"\b(?:(?:в|на|к) )?без (" + "|".join(_TO_HOUR) + r"|[1-9]|[12]\d|30)(?: минут[ы]?)? ("
    + "|".join(_HOURS) + r"|1[0-2]|[1-9])\b")
_DAY_PART = {"утром": "утра", "вечером": "вечера", "днем": "дня", "ночью": "ночи"}
_LEADING_PART = re.compile(r"\b(" + "|".join(_DAY_PART) + r") (?:в|на|к) (\d{1,2}(?::\d\d)?)\b")


def _clock_words(n):
    """Recognize the reference hour before looking for a duration or adding number words."""
    def past(m):
        minute = (int(m[1]) if m[1].isdigit() else _PAST[m[1]]) if m[1] else (
            15 if "четверть" in m[0] else 30)
        return f"в {_HALF_PAST[m[2]]}:{minute:02d}"

    def before(m):
        minutes = int(m[1]) if m[1].isdigit() else _TO_HOUR[m[1]]
        hour = int(m[2]) if m[2].isdigit() else _HOURS[m[2]]
        return f"в {(hour - 1) or 12}:{60 - minutes:02d}"

    n = re.sub(r"\bна (завтра|сегодня|послезавтра)\b", r"\1", n)
    n = _BEFORE_CLOCK.sub(before, n)
    n = _PAST_CLOCK.sub(past, n)
    n = re.sub(r"\bк (?=(?:\d|" + "|".join(_HOUR_WORDS) + r")\b)", "в ", n)
    n = _CLOCK_ZERO.sub(lambda m: f"{m[1]} {_HOUR_WORDS[m[2]]}:{_ZERO_MINUTES[m[3]]:02d}", n)
    return _CLOCK_SPOKEN.sub(lambda m: f"{m[1]} {_HOUR_WORDS[m[2]]}:{_MINUTE_WORDS[m[3]]:02d}", n)


_SMALL = r"(?:одну|одна|один|две|два|три|четыре|пять|шесть|семь|восемь|девять|[1-9])"
_RANGE = re.compile(r"\b" + _SMALL + r"(?: +| *[-–] *)" + _SMALL + r" " + UNITS + r"\b")
_INVERTED = re.compile(r"\b(минут|секунд|часа|часов) (через|на) "
                       r"(\d+|двадцать|тридцать|сорок|пятьдесят|шестьдесят|"
                       + "|".join(_HOUR_WORDS) + r"|две)(?: (" + _SMALL + r"))?\b")


def ambiguous_duration(text):
    return bool(_RANGE.search(normal(text)))


def interval_words(text):
    """Keep the original subject and punctuation around a spoken interval."""
    def invert(m):
        units, prep, tens, ones = m.groups()
        if ones and tens not in ("двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят"):
            return m[0]
        return f"{prep} {tens}{' ' + ones if ones else ''} {units}"

    n = re.sub(r"\b(минут|секунд)(?:оч)?к[уа]\b", r"\1у", text)
    n = re.sub(r"\b(минут|секунд)(?:(?:оч)?к[ие]|очек|ок)\b", r"\1", n)
    n = re.sub(r"\bпол ?часика\b", "полчаса", n)
    n = re.sub(r"\bчасик(?:а|ов)?\b", "час", n)
    n = re.sub(r"\b(?:пару|пара) (минут|секунд|часов|минуту|секунду|час)\b", r"2 \1", n)
    n = re.sub(r"\bтри четверти часа\b", "45 минут", n)
    n = re.sub(r"\bтреть часа\b", "20 минут", n)
    return _INVERTED.sub(invert, n)


def time_answer(text):
    """Conversational lead-ins only on an expected time or a complete new timer."""
    return re.sub(r"^(?:(?:ну|тогда|давай|лучше|пожалуй|пожалуйста)[, ]+)+", "", text)


def _duration_words(text):
    text = interval_words(normal(text))
    text = re.sub(r"\bполторы минут(?:ы)?\b", "90 секунд", text).replace("полтора часа", "90 минут")
    text = text.replace("полчаса", "30 минут").replace("полминуты", "30 секунд")
    text = re.sub(r"\b(час(?:а|ов)?) с четвертью\b", r"\1 15 минут", text)
    text = re.sub(r"\bчетверть часа\b", "15 минут", text)
    text = re.sub(r"\b(\d+|" + _SMALL + r") (минут[ыуа]?|секунд[ыуа]?|час(?:а|ов)?) с половиной\b",
                  r"\1 с половиной \2", text)
    text = re.sub(r"\b(минуту|секунду|час) с половиной\b", r"1.5 \1", text)
    return re.sub(r"\b(\d+) с половиной (?=(?:час(?:а|ов)?|минут[ыау]?|секунд[ыау]?)\b)",
                  r"\1.5 ", spoken_numbers(text))


def duration(text):
    if ambiguous_duration(text):
        return None
    n = _duration_words(text)
    if re.search(r"\bминус \d|[-−]\s*\d", n):
        return None
    n = re.sub(r"(?<!\w)(?:минуту|час|секунду|день)(?!\w)", lambda m: m[0] if re.search(r"\d\s*$", n[:m.start()]) else "1 " + m[0], n)
    matches = list(DURATION.finditer(n))
    if not matches:
        return None
    seconds = sum(float(m["n"].replace(",", ".")) * (86400 if m["u"].startswith(("дн", "ден")) else 3600 if m["u"].startswith("час") else 60 if m["u"].startswith("мин") else 1) for m in matches)
    return seconds if 0 < seconds <= 366 * 86400 else None


def interval_from(text):
    """Только непрерывный интервал после «через/на», не числа из названия задания."""
    if ambiguous_duration(text):
        return None, normal(text)
    n = _duration_words(text)
    pattern = r"\b(?:через|на)\s+((?:(?:\d+(?:[.,]\d+)?\s*)?" + UNITS + r"\b(?:\s+и\s+|\s+)?)+)"
    m = re.search(pattern, n)
    return (duration(m[1]), n[:m.start()] + " " + n[m.end():]) if m else (None, n)


def when(text, now=None, tz="Europe/Moscow"):
    """Возвращает due, recurrence, текст без времени. None требует уточнения."""
    now = datetime.now(ZoneInfo(tz)) if now is None else datetime.fromtimestamp(now, ZoneInfo(tz))
    text = _clock_words(normal(text))
    if _RANGE.search(text) or re.search(r"\bминус \d|[-−]\s*\d", _duration_words(text)):
        return None, {}, normal(text)
    sec, rest = interval_from(text)
    if sec:
        return now.timestamp() + sec, {}, normal(rest)
    n = _LEADING_PART.sub(lambda m: f"в {m[2]} {_DAY_PART[m[1]]}", spoken_numbers(text))
    n = n.replace("в полдень", "в 12:00").replace("в полночь", "в 0:00")
    if "таймер" in n and "через" not in n:
        n = _duration_words(n)
        # A partial duration ("на три", "на три с ...") is not a request for 03:00.
        # Keep clock expressions such as "на 08:15" and "на семь вечера".
        partial = re.search(r"\bна \d+\b(?!:\d{2}\b| (?:утра|вечера|дня|ночи)\b)", n)
        if partial and re.match(r"^(?:(?:поставь|запусти|включи|установи|заведи|создай) (?:мне )?)?таймер\b", n):
            return None, {}, normal(n[:partial.start()])
        parts = list(DURATION.finditer(n))
        if parts:
            seconds = duration(" ".join(p[0] for p in parts))
            if seconds:
                rest = DURATION.sub("", n)
                return now.timestamp() + seconds, {}, normal(rest)
    recurrence = {}
    if re.search(r"\b(?:по будням|каждый будний день)\b", n):
        recurrence = {"days": [0, 1, 2, 3, 4]}
    elif re.search(r"\b(?:по выходным|каждые выходные)\b", n):
        recurrence = {"days": [5, 6]}
    elif re.search(r"\b(?:каждый день|ежедневно)\b", n):
        recurrence = {"days": list(range(7))}
    for day, words in enumerate(WEEKDAYS):
        if re.search(r"\b(?:каждый|каждую|каждое|по) (?:" + words + r")\b", n):
            recurrence = {"days": [day]}
            n = re.sub(r"\b(?:каждый|каждую|каждое|по) (?:" + words + r")\b", "", n)
    n = re.sub(r"\b(?:по будням|каждый будний день|по выходным|каждые выходные|каждый день|ежедневно)\b", "", n)
    date_target = None
    explicit_date = False
    date_match = re.search(r"\b(\d{1,2}) (" + "|".join(MONTHS) + r")(?: (20\d{2})(?: года)?)?\b", n)
    numeric_date = re.search(r"\b(\d{1,2})[./](\d{1,2})(?:[./](20\d{2}))?\b", n)
    selected_date = date_match or numeric_date
    if selected_date:
        explicit_date = True
        month = MONTHS.index(date_match[2])+1 if date_match else int(numeric_date[2])
        try:
            date_target = now.replace(year=int(selected_date[3] or now.year), month=month, day=int(selected_date[1]))
            if date_target.date() < now.date() and not selected_date[3]:
                date_target = date_target.replace(year=now.year+1)
        except ValueError:
            return None, recurrence, normal(n)
        n = n[:selected_date.start()] + n[selected_date.end():]
    weekday = None
    for day, words in enumerate(WEEKDAYS):
        weekday_match = re.search(r"\b(?:в|на) (?:следующий |следующую |следующее )?(?:" + words + r")\b", n)
        if weekday_match:
            weekday = day
            offset = (day-now.weekday())%7
            if offset == 0 and "следующ" in weekday_match[0]:
                offset=7
            date_target=now+timedelta(days=offset)
            explicit_date=True
            n=n[:weekday_match.start()]+n[weekday_match.end():]
    m = re.search(r"\b(?:в|на)\s+(\d{1,2})(?::|\s+(?:час\w*\s+)?)?(\d{2})?\s*(утра|вечера|дня|ночи)?\b", n)
    if not m:
        return None, recurrence, normal(n)
    hour, minute = int(m[1]), int(m[2] or 0)
    if m[3] in ("вечера", "дня") and hour < 12:
        hour += 12
    if m[3] == "ночи" and 10 <= hour < 12:
        hour += 12
    if m[3] in ("ночи", "утра") and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None, recurrence, normal(n)
    offset = 2 if "послезавтра" in n else 1 if "завтра" in n else 0
    due = (date_target or now + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if "сегодня" in n and due <= now and not recurrence:
        return None, recurrence, normal(n)
    if explicit_date and due <= now:
        if weekday is not None:
            due += timedelta(days=7)
        else:
            return None, recurrence, normal(n)
    if due <= now and not offset:
        due += timedelta(days=1)
    if recurrence:
        while due.weekday() not in recurrence["days"]:
            due += timedelta(days=1)
    rest = n[:m.start()] + n[m.end():]
    rest = re.sub(r"\b(?:сегодня|завтра|послезавтра)\b", "", rest)
    return due.timestamp(), recurrence, normal(rest)


def say_duration(seconds, *, accusative=False):
    seconds = max(0, int(round(seconds)))
    if not seconds:
        return "меньше секунды"
    parts = []
    for divisor, forms, feminine in ((86400, ("день", "дня", "дней"), False), (3600, ("час", "часа", "часов"), False),
                                      (60, ("минута", "минуты", "минут"), True), (1, ("секунда", "секунды", "секунд"), True)):
        value, seconds = divmod(seconds, divisor)
        if value:
            number = _number(value, feminine) if value < 100 else str(value)
            unit = _plural(value, *forms)
            if accusative and feminine and unit == forms[0]:
                number = number.removesuffix("одна") + "одну"
                unit = unit.removesuffix("а") + "у"
            parts.append(f"{number} {unit}")
    return " ".join(parts)


def say_due(due, tz="Europe/Moscow"):
    d = datetime.fromtimestamp(due, ZoneInfo(tz))
    return f"{_day_words(d.day)} {MONTHS[d.month-1]}, в {_number(d.hour)} {_plural(d.hour, 'час', 'часа', 'часов')} {_number(d.minute, True)} {_plural(d.minute, 'минута', 'минуты', 'минут')}"
