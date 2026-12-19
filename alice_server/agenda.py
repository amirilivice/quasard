"""Просмотр расписания в часовом поясе станции без изменения очереди."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .assistant_store import next_due
from .assistant_time import MONTHS
from .intents import _day_words, _number, _plural

_WEEK = "понедельник вторник среду четверг пятницу субботу воскресенье".split()
_DAYS = "понедельник вторник среда четверг пятница суббота воскресенье".split()
_NEAR = ("сегодня", "завтра", "послезавтра")
_PERIOD = re.compile(
    r"\b(?:сегодня|завтра|послезавтра|" + "|".join(_WEEK) +
    r"|выходны[ех]|(?:ближайшие )?(?:семь|7) дней|(?:эту |этой |следующую |следующей )?недел[юе])\b"
)
_REQUEST = re.compile(
    r"(?:какие|какое|какая|что|покажи|прочитай|расскажи|назови|скажи|планы|расписание|дела|события|напоминания)"
    r"(?: (?:у|меня|тебя|мне|там|за|есть|еще|планы|план|планов|запланировано|напоминания|напоминаний|"
    r"дело|дела|события|событие|расписание|программа|настроено|на|во?|вообще|по|плану|список|мое|мои|наши|нас))*"
)


@dataclass(frozen=True)
class Period:
    offset: int
    days: int
    label: str


TOMORROW = Period(1, 1, "завтра")
WEEK = Period(0, 7, "ближайшие семь дней")


def request(text: str, now: datetime, *, followup=False) -> Period | None:
    text = " ".join(re.sub(r"[,:;—–]", " ", text).split()).removeprefix("а ")
    matches = list(_PERIOD.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    rest = " ".join((text[:match.start()] + text[match.end():]).split())
    if not (followup and rest in ("", "в", "во", "на")):
        if text == "что у меня сегодня" or not _REQUEST.fullmatch(rest):
            return None
        if not rest.startswith(("что", "каки", "како", "кака")) and not re.search(
                r"\b(?:планы|расписание|дела|события|напоминания)\b", rest):
            return None
    when = match[0]
    if when in _NEAR:
        return Period(_NEAR.index(when), 1, when)
    if when in _WEEK:
        return Period((_WEEK.index(when) - now.weekday()) % 7, 1, when)
    if when.startswith("выходн"):
        return Period(max(0, 5 - now.weekday()), 1 if now.weekday() == 6 else 2, "выходные")
    if when.startswith("следующ"):
        return Period(7 - now.weekday(), 7, "следующую неделю")
    if when.startswith("эт"):
        return Period(0, 7 - now.weekday(), "остаток недели")
    return WEEK


def project(jobs, plans, now: datetime, period: Period, tz: str) -> list[dict]:
    zone = ZoneInfo(tz)
    start = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=period.offset)
    lower = max(start.timestamp(), now.timestamp())
    upper = (start + timedelta(days=period.days)).timestamp()
    entries = set()
    for job in jobs:
        if job["kind"] not in ("alarm", "reminder", "action") or job["status"] != "active":
            continue
        due = job["due"]
        try:
            rec = json.loads(job["recurrence"])
        except (TypeError, ValueError):
            rec = {}
        while due < upper:
            if due >= lower:
                entries.add((due, job["label"], job["kind"]))
            try:
                if not isinstance(rec, dict) or not rec:
                    break
                due = next_due(due, rec, max(due, lower - 0.001), tz)
            except (TypeError, ValueError):
                break
    for plan in plans:
        due = plan.get("due")
        if plan["status"] == "planned" and due and lower <= due < upper:
            entries.add((due, plan["label"], "plan"))
    days = []
    for i in range(period.days):
        day = start + timedelta(days=i)
        days.append({"date": day.date().isoformat(), "weekday": _DAYS[day.weekday()],
                     "short": ("пн", "вт", "ср", "чт", "пт", "сб", "вс")[day.weekday()],
                     "label": f"{day.day} {MONTHS[day.month - 1]}", "events": []})
    for due, label, kind in sorted(entries):
        local = datetime.fromtimestamp(due, zone)
        days[(local.date() - start.date()).days]["events"].append(
            {"time": local.strftime("%H:%M"), "label": label, "kind": kind})
    return days


def _clock(stamp):
    hour, minute = map(int, stamp.split(":"))
    if not hour and not minute:
        return "в полночь"
    result = "в " + ("час" if hour == 1 else _number(hour) + " " + _plural(hour, "час", "часа", "часов"))
    if minute:
        minutes = _number(minute, True).replace("одна", "одну")
        result += " " + minutes + " " + _plural(minute, "минуту", "минуты", "минут")
    return result


def spoken(days, limit):
    groups = []
    left = limit
    for day in days:
        events = day["events"][:left]
        if not events:
            continue
        prefix = ""
        if len(days) > 1:
            date = datetime.fromisoformat(day["date"])
            prefix = f"{day['weekday']}, {_day_words(date.day)} {MONTHS[date.month - 1]}. "
        groups.append(prefix + "; ".join(f"{e['label']}, {_clock(e['time'])}" for e in events))
        left -= len(events)
    extra = sum(len(d["events"]) for d in days) - limit
    if extra > 0:
        groups.append("И ещё " + (f"{_number(extra)} {_plural(extra, 'событие', 'события', 'событий')}"
                                  if extra < 100 else "больше девяноста девяти событий"))
    return ". ".join(groups)
