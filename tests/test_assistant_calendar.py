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
