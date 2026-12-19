import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

from alice_server.assistant_calendar import today_events


class CalendarTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_recurring_and_all_day_events(self):
        ics="""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//kolonka-test//RU
BEGIN:VEVENT
UID:daily-test
DTSTART;TZID=Europe/Moscow:20261201T100000
DURATION:PT1H
RRULE:FREQ=DAILY
SUMMARY:Рабочая встреча
END:VEVENT
BEGIN:VEVENT
UID:all-day-test
DTSTART;VALUE=DATE:20261208
SUMMARY:День рождения
END:VEVENT
END:VCALENDAR
""".replace("\n","\r\n")
        client=AsyncMock()
        client.get.return_value=httpx.Response(200,content=ics.encode(),request=httpx.Request("GET","https://calendar.example/test.ics"))
        client.__aenter__.return_value=client
        with patch("alice_server.assistant_calendar.httpx.AsyncClient",return_value=client):
            result=await today_events("https://calendar.example/test.ics","Europe/Moscow",datetime(2026,12,8,tzinfo=ZoneInfo("Europe/Moscow")))
        self.assertIn("Рабочая встреча",result)
        self.assertIn("День рождения",result)
        self.assertIn("10:00",result)

    async def test_one_fetch_local_dates_and_correct_order_over_weekend(self):
        url = "https://calendar.example/test.ics"
        ics = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:daily-test
DTSTART:20261211T210000Z
DURATION:PT1H
RRULE:FREQ=DAILY
SUMMARY:Вечер по UTC
END:VEVENT
BEGIN:VEVENT
UID:lunch-test
DTSTART;TZID=Europe/Moscow:20261212T143000
DURATION:PT1H
SUMMARY:Обед
END:VEVENT
END:VCALENDAR
"""
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, content=ics.encode(), request=httpx.Request("GET", url))
        client.__aenter__.return_value = client
        with patch("alice_server.assistant_calendar.httpx.AsyncClient", return_value=client):
            result = await today_events(url, "Europe/Moscow", datetime(2026, 12, 10, tzinfo=ZoneInfo("Europe/Moscow")),
                                        offset_days=2, span_days=2, label="выходные", spoken=True)
        client.get.assert_awaited_once_with(url)
        self.assertIn("Календарь на выходные", result)
        self.assertEqual(result.count("Вечер по UTC"), 2)
        self.assertLess(result.index("двенадцатое декабря, в полночь"), result.index("Обед"))
        self.assertLess(result.index("Обед"), result.index("тринадцатое декабря"))
