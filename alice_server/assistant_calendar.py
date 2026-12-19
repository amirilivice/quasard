"""Чтение личного календаря по явно добавленной пользователем ICS-ссылке."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import httpx

from .agenda import _clock
from .assistant_time import MONTHS
from .intents import _day_words


async def today_events(url, tz, now=None, offset_days=0, *, span_days=1, label=None, spoken=False):
    try:
        if not url.startswith("https://"):
            return "Ссылка календаря должна начинаться с HTTPS."
        from icalendar import Calendar
        import recurring_ical_events
        async with httpx.AsyncClient(timeout=8, follow_redirects=True) as c:
            response = await c.get(url)
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                return "Файл календаря слишком большой."
        zone = ZoneInfo(tz)
        start = (now or datetime.now(zone)).astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        start += timedelta(days=offset_days)
        end = start + timedelta(days=span_days)
        events = recurring_ical_events.of(Calendar.from_ical(response.content)).between(start, end)
        titles = []
        for event in events:
            when = event.decoded("DTSTART")
            if isinstance(when, datetime):
                local = when.astimezone(zone) if when.tzinfo else when.replace(tzinfo=zone)
                stamp = local.strftime("%H:%M")
                if spoken:
                    stamp = _clock(stamp)
            else:
                local = datetime.combine(when, datetime.min.time(), zone)
                stamp = "весь день"
            if local < start:
                local, stamp = start, "продолжается"
            if span_days > 1:
                stamp = f"{_day_words(local.day)} {MONTHS[local.month - 1]}, {stamp}"
            titles.append((local.timestamp(), stamp + ": " + str(event.get("SUMMARY", "Событие"))))
        if not label:
            label = {0: "сегодня", 1: "завтра", 2: "послезавтра"}.get(
                offset_days, f"{_day_words(start.day)} {MONTHS[start.month - 1]}")
        if not titles:
            return f"В календаре на {label} событий нет."
        tail = ". Есть и другие события." if len(titles) > 8 else ""
        return f"Календарь на {label}: " + "; ".join(title for _, title in sorted(titles)[:8]) + tail
    except Exception:
        return "Личный календарь сейчас прочитать не удалось."
