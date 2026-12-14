"""Чтение личного календаря по явно добавленной пользователем ICS-ссылке."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import httpx


async def today_events(url, tz, now=None, offset_days=0):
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
        start = (now or datetime.now(ZoneInfo(tz))).replace(hour=0, minute=0, second=0, microsecond=0)
        start += timedelta(days=offset_days)
        events = recurring_ical_events.of(Calendar.from_ical(response.content)).between(start, start + timedelta(days=1))
        titles = []
        for event in sorted(events, key=lambda e: str(e.get("DTSTART"))):
            when = event.decoded("DTSTART")
            stamp = when.astimezone(ZoneInfo(tz)).strftime("%H:%M") if isinstance(when, datetime) else "весь день"
            titles.append(stamp + ": " + str(event.get("SUMMARY", "Событие")))
        label = "завтра" if offset_days else "сегодня"
        return ("Календарь на " + label + ": " + "; ".join(titles[:8]) if titles
                else "В календаре на " + label + " событий нет.")
    except Exception:
        return "Личный календарь сейчас прочитать не удалось."
