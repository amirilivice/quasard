"""Short replies about the last timer, alarm or reminder. No device actions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import re
from zoneinfo import ZoneInfo

from .assistant_time import interval_from, interval_words, normal, say_due, say_duration, when
from .voice_repairs import corrected_interval

_READ = re.compile(r"(?:а )?сколько(?: еще| там| времени)?(?: еще)? осталось")
_WHEN = re.compile(r"(?:а )?(?:когда|во сколько) (?:он |она |оно )?"
                   r"(прозвенит|сработает|закончится|это|напомнишь|разбудишь)")
_ALARM_TIME = re.compile(r"(?:а )?на сколько (?:стоит|поставлен) будильник")
_SHIFT = re.compile(r"(?:(?:перенеси|сдвинь|передвинь|давай)(?: его| ее| это)? )?"
                    r"на (.+) (позже|попозже|позднее|раньше|пораньше)")
_ADJUST = re.compile(r"(еще|добавь(?: еще)?|плюс|прибавь|продли|увеличь|минус|убавь|сократи|уменьши)"
                     r"(?: на)? (.+)")
_CORRECT = re.compile(r"^(?:(?:ой|нет|тогда|лучше|поправка|вернее|точнее|давай|перенеси|сдвинь|"
                       r"я имел в виду|я имела в виду|исправь)(?: его| ее)? )+")
_UNIT = re.compile(r"\b(час(?:а|ов)?|минут[уыа]?|секунд[уыа]?|мин|сек)\b")
_DATE = re.compile(r"\b(?:сегодня|завтра|послезавтра)\b")
_MAX = 366 * 86400


def single_unit(source):
    """Only inherit a unit explicitly heard once in the preceding request."""
    units = _UNIT.findall(interval_words(normal(source)))
    return units[0] if len(units) == 1 else ""


def _seconds(body, unit=""):
    if not body or re.search(r"\b(?:минус|или|либо|не)\b|[-−]|\bи$", body):
        return None
    if unit and not _UNIT.search(body):
        body = corrected_interval(body, unit) or body
    seconds, rest = interval_from("через " + body)
    return seconds if seconds and not rest.strip() else None


@dataclass(frozen=True)
class Change:
    kind: str
    seconds: float = 0
    unit: str = ""


def _clock(body, due, now, zone):
    # A new clock reading keeps the date of the original request, even across midnight.
    if not re.match(r"(?:сегодня |завтра |послезавтра )?(?:в |на |к |без |пол|четверть )", body):
        return None
    if re.search(r"\b(?:через|минус|или|либо|не)\b", body):
        return None
    parsed, rec, rest = when(body, now, zone)
    if not parsed or rest or rec:
        return None
    if _DATE.search(body):
        return parsed
    tz = ZoneInfo(zone)
    clock = datetime.fromtimestamp(parsed, tz)
    original = datetime.fromtimestamp(due, tz)
    return original.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0).timestamp()


def parse_change(raw, job, unit, now, zone):
    t = normal(raw).removesuffix(" пожалуйста")
    t = " ".join(re.sub(r"(?<!\d),|,(?!\d)", " ", t).split())
    if inverted := re.fullmatch(r"(?:давай )?(раньше|позже|попозже|пораньше) на (.+)", t):
        t = f"на {inverted[2]} {inverted[1]}"
    if _READ.fullmatch(t):
        return Change("read")
    if question := _WHEN.fullmatch(t):
        required = {"разбудишь": "alarm", "напомнишь": "reminder"}.get(question[1])
        return Change("due") if required is None or required == job["kind"] else None
    if job["kind"] == "alarm" and _ALARM_TIME.fullmatch(t):
        return Change("due")
    adjust = _ADJUST.fullmatch(t)
    shift = _SHIFT.fullmatch(t)
    if "?" in raw and ((adjust and _seconds(adjust[2])) or shift):
        return Change("question")
    if re.search(r'[?«»"“”]|[.]{2}|…', raw):
        return None
    if shift:
        seconds = _seconds(shift[1])
        if seconds:
            return Change("shift", -seconds if "раньше" in shift[2] else seconds)
    if adjust:
        # Do not appropriate a follow-up about a note, shopping or another domain.
        if seconds := _seconds(adjust[2]):
            less = adjust[1] in ("минус", "убавь", "сократи", "уменьши")
            return Change("shift", -seconds if less else seconds)
        if _UNIT.search(adjust[2]) and re.search(r"\b(?:не|нет|передумала?)\b", adjust[2]):
            return Change("withdrawn")
    if contrast := re.fullmatch(r"(?:нет )?не ((?:в|на|через) .+?) а ((?:в|на|через) .+)", t):
        old, body = contrast.groups()
        if old.startswith("в ") and job["kind"] != "timer":
            matches = _clock(old, job["due"], now, zone) == job["due"]
        else:
            previous = _seconds(old.split(" ", 1)[1], unit)
            # Compare the stated interval, independent of how long the timer has run.
            scheduled = job["remaining"] or job["due"] - job["created"]
            matches = previous and job["status"] == "active" and abs(scheduled - previous) < 0.25
        if not matches:
            return Change("mismatch")
    elif lead := _CORRECT.match(t):
        body = t[lead.end():]
    else:
        return None
    relative = body.startswith("через ") or (body.startswith("на ") and (job["kind"] == "timer" or unit))
    if relative:
        duration = body.split(" ", 1)[1]
        seconds = _seconds(duration, unit)
        if seconds:
            return Change("reset", seconds, single_unit(duration) or (unit if corrected_interval(duration, unit) else ""))
    if body.startswith("на ") and _seconds(body[3:]):
        return Change("unclear")
    if job["kind"] != "timer" and (stamp := _clock(body, job["due"], now, zone)):
        return Change("clock", stamp - now)
    if re.fullmatch(r"(?:через|на|в)(?: [\w :]+)?", body) and (re.search(r"\d|\b(?:минут\w*|час\w*|секунд\w*)\b", body)
            or corrected_interval(body.partition(" ")[2], "минут")):
        return Change("unclear")
    return None


def fingerprint(job):
    return hashlib.sha256(repr(tuple(job[k] for k in (
        "id", "kind", "status", "label", "due", "remaining", "recurrence", "payload"))).encode()).hexdigest()


def remember(store, device, job_id, dialog, now, unit="", events=()):
    job = store.job(job_id, device)
    if not job or job["kind"] not in ("timer", "reminder", "alarm") or job["recurrence"] != "{}" or (
            job["status"] != "active" and not (job["kind"] == "timer" and job["status"] == "paused")):
        store.set_context(device, job_id=job_id)
        return
    store.set_context(device, job_id=job_id, dialog=dialog, ts=now, schedule_focus=fingerprint(job),
                      schedule_unit=unit, corrections=list(events)[-8:])


def reply(store, device, raw, dialog, event, now, zone, ttl):
    ctx = store.context(device)
    if not ctx.get("schedule_focus"):
        return None
    job = store.job(ctx["job_id"], device)
    if (ctx.get("dialog") != dialog or not 0 <= now - ctx["ts"] < ttl or not job
            or fingerprint(job) != ctx["schedule_focus"] or job["status"] == "active" and job["due"] <= now):
        store.set_context(device)
        return None
    change = parse_change(raw, job, ctx["schedule_unit"], now, zone)
    legacy = re.match(r"^(?:еще|добавь еще|продли на|сократи на)\b", normal(raw))
    if not change or (not dialog and not (legacy and change.kind == "shift")):
        # Keep the existing selection for explicit management and bare resume only.
        if not re.fullmatch(r"продолжи|возобнови", normal(raw)) and not re.match(
                r"^(?:продолжи|приостанови|отмени|сократи|продли|увеличь|поставь на паузу) "
                r"(?:таймер|будильник|напоминание)\b", normal(raw)):
            store.set_context(device)
        return None
    if change.kind == "mismatch":
        return "Предыдущее время не совпало. Повтори команду целиком."
    if change.kind == "withdrawn":
        store.set_context(device)
        return "Хорошо, время не меняю."
    if change.kind == "unclear":
        return "Время не меняла. Уточни, например «лучше через десять минут»."
    paused = job["status"] == "paused"
    remaining = job["remaining"] if paused else job["due"] - now
    if change.kind == "due" and not paused:
        title = {"timer": "Таймер", "alarm": "Будильник", "reminder": "Напоминание"}[job["kind"]]
        if job["kind"] == "reminder" or (job["kind"] == "timer" and job["label"] != "таймер"):
            title += " «" + job["label"] + "»"
        tz = ZoneInfo(zone)
        due = datetime.fromtimestamp(job["due"], tz)
        days = (due.date() - datetime.fromtimestamp(now, tz).date()).days
        stamp = say_due(job["due"], zone)
        if due.second:
            stamp += " " + say_duration(due.second)
        elif not due.minute:
            stamp = stamp.removesuffix(" ноль минут")
        if days in (0, 1, 2):
            day = ("сегодня", "завтра", "послезавтра")[days]
            return f"{title} сработает {day} {stamp.split(', ', 1)[-1]}."
        return f"{title}. Дата и время — {stamp}."
    key = hashlib.sha256(f"{event}\0{normal(raw)}".encode()).hexdigest() if event else None
    events = ctx["corrections"]
    if change.kind in ("shift", "reset", "clock") and key not in events:
        remaining = remaining + change.seconds if change.kind == "shift" else change.seconds
        if not 0 < remaining <= _MAX:
            return "Время не меняла. Назови другой срок, который ещё не прошёл."
        if not store.retime(job, now + remaining, remaining):
            store.set_context(device)
            return "Задание уже изменилось. Время оставила как есть."
        unit = ctx["schedule_unit"] if change.kind == "shift" else change.unit
        remember(store, device, job["id"], dialog, now, unit, events + ([key] if key else []))
    prefix = "Время не меняла. " if change.kind == "question" else ""
    if job["kind"] == "timer":
        title = "Таймер" + (" " + job["label"] if job["label"] != "таймер" else "")
        return prefix + title + (" на паузе." if paused else ".") + " Осталось " + say_duration(remaining) + "."
    title = "Будильник" if job["kind"] == "alarm" else "Напоминание «" + job["label"] + "»"
    if change.kind in ("read", "question"):
        return prefix + title + ". Осталось " + say_duration(remaining) + "."
    return title + " " + say_due(now + remaining, zone) + "."
