import time
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx

from alice_server import webtools
from alice_server.webtools import _weather, _temperature, _percentage, spoken_place

_FORECAST = {
    "timezone": "Europe/Moscow",
    "current": {"weather_code": 71, "temperature_2m": -0.3, "apparent_temperature": -2, "wind_speed_10m": 1},
    "daily": {"time": ["2026-12-08", "2026-12-09"], "weather_code": [71, 3],
              "temperature_2m_min": [-5, -21], "temperature_2m_max": [1, 2],
              "precipitation_probability_max": [0, 21]},
    "hourly": {"time": ["2026-12-09T18:00", "2026-12-09T19:00"],
               "temperature_2m": [-3, 2], "precipitation_probability": [None, None]},
}


class WeatherSpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        webtools._GEO_CACHE.clear()

    def test_signed_temperatures_and_inflection(self):
        for value, expected in ((-21, "минус двадцать один градус"), (-2, "минус два градуса"),
                                (-0.3, "ноль градусов"), (0, "ноль градусов"),
                                (1, "плюс один градус"), (5, "плюс пять градусов")):
            self.assertEqual(_temperature(value), expected)
        self.assertEqual(_percentage(21), "вероятность осадков двадцать один процент")
        self.assertEqual(_percentage(100), "вероятность осадков сто процентов")
        self.assertEqual(_percentage(None), "вероятность осадков неизвестна")

    async def test_realistic_forecast_for_today_and_tomorrow_contains_no_digits(self):
        payload = {"timezone":"Europe/Moscow", "current":{"weather_code":71,"temperature_2m":-0.3,
                   "apparent_temperature":-2,"wind_speed_10m":1},
                   "daily":{"time":["2026-12-08","2026-12-09"],"weather_code":[71,3],
                   "temperature_2m_min":[-5,-21],"temperature_2m_max":[1,2],"precipitation_probability_max":[0,21]},
                   "hourly":{"time":["2026-12-09T18:00","2026-12-09T19:00"],
                   "temperature_2m":[-3,2],"precipitation_probability":[None,None]}}
        response = httpx.Response(200, json=payload, request=httpx.Request("GET", "https://api.open-meteo.com"))
        class FakeClient:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def get(self, *args, **kwargs): return response
        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None): return cls(2026,12,8,7,5,tzinfo=ZoneInfo("Europe/Moscow"))
        with patch("alice_server.webtools.httpx.AsyncClient", FakeClient), patch("alice_server.webtools.datetime", FakeDateTime):
            today = await _weather("какая погода")
            tomorrow = await _weather("погода завтра вечером")
        self.assertIn("ноль градусов", today)
        self.assertIn("ощущается как минус два градуса", today)
        self.assertIn("ветер один метр в секунду", today.lower())
        self.assertIn("семь часов пять минут", today)
        self.assertIn("девятое декабря вечером", tomorrow)
        self.assertIn("минимум минус три градуса, максимум плюс два градуса", tomorrow)
        self.assertIn("вероятность осадков неизвестна", tomorrow)
        self.assertFalse(any(c.isdigit() for c in today + tomorrow))

    async def _run_weather(self, text):
        asked = []
        forecast_params = {}

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get(self, url, **kwargs):
                request = httpx.Request("GET", url)
                params = kwargs.get("params") or {}
                if "geocoding-api" in url:
                    asked.append(params.get("name"))
                    results = [{"name": "Казань", "latitude": 55.796, "longitude": 49.108,
                                "population": 1200000}] if params.get("name") == "Казань" else []
                    return httpx.Response(200, json={"results": results}, request=request)
                forecast_params.update(params)
                return httpx.Response(200, json=_FORECAST, request=request)

        with patch("alice_server.webtools.httpx.AsyncClient", FakeClient):
            return await _weather(text), asked, forecast_params

    async def test_city_named_without_preposition_is_not_dropped(self):
        out, asked, params = await self._run_weather("погода Казань")
        self.assertIsNotNone(out, "прогноз не построился")
        self.assertIn("Казань", out)
        self.assertIn("Казань", asked)
        self.assertEqual(params.get("latitude"), 55.796, "прогноз должен запрошаться по координатам города")
        self.assertNotIn("Знамя", out)

    async def test_home_phrases_still_use_home_location(self):
        out, asked, params = await self._run_weather("какая погода у нас")
        self.assertIsNotNone(out, "прогноз не построился")
        self.assertIn("Знамя Октября", out)
        self.assertEqual(asked, [], "домашняя локация не должна ехать в геокодинг")
        self.assertNotEqual(params.get("latitude"), 55.796)

    async def test_dates_are_not_sent_to_geocoder(self):
        for phrase in ("в пятницу", "во вторник", "на выходных", "в среду", "на неделю"):
            query = "погода " + phrase
            self.assertEqual(spoken_place(query), "")
            self.assertEqual(spoken_place(query + " в Туле"), "в туле")
            with patch.object(webtools, "forecast_indices", return_value=[1]):
                out, asked, params = await self._run_weather(query)
            self.assertEqual(asked, [])
            self.assertIn("Знамя Октября", out)
            self.assertEqual(params.get("latitude"), 55.47574)

    async def test_home_marker_wins_over_named_city(self):
        out, asked, _ = await self._run_weather("у нас в Казани дождь")
        self.assertIn("Знамя Октября", out)
        self.assertEqual(asked, [])

    async def test_substring_of_a_word_is_not_a_city(self):
        # «сказано» и «указано» содержат «казан» — городом быть не должны
        out, asked, _ = await self._run_weather("что сказано про погоду")
        self.assertIn("Знамя Октября", out)
        self.assertEqual(asked, [])

    def test_spoken_place_follows_the_same_rules(self):
        self.assertEqual(spoken_place("погода Казань"), "Казань")
        self.assertEqual(spoken_place("погода в Туле"), "в туле")
        self.assertEqual(spoken_place("у нас в Казани дождь"), "")
        self.assertEqual(spoken_place("что сказано про погоду"), "")


_TULA = {"name": "Тула", "latitude": 54.19609, "longitude": 37.61822,
         "population": 482873, "feature_code": "PPLA"}
_TULE_AIRFIELD = {"name": "Туле", "latitude": 70.4, "longitude": 50.1, "feature_code": "AIRB"}


class _GeoClient:
    """Геокодер с таблицей ответов и счётчиком вызовов; прогноз всегда _FORECAST."""

    def __init__(self, geo, fail_geo=False):
        self.geo = geo
        self.fail_geo = fail_geo
        self.calls = []
        self.params = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get(self, url, **kwargs):
        params = kwargs.get("params") or {}
        if "geocoding-api" in url:
            self.calls.append(params.get("name"))
            if self.fail_geo:
                raise httpx.ConnectError("геокодер молчит")
            results = self.geo(params.get("name"), [])
            return httpx.Response(200, json={"results": results}, request=httpx.Request("GET", url))
        self.params.update(params)
        return httpx.Response(200, json=_FORECAST, request=httpx.Request("GET", url))


class BareCityWeatherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        webtools._GEO_CACHE.clear()
        webtools._GEO_ERR.clear()
        webtools._GEO_RETRY_BASE = 0.0

    async def _run(self, text, geo, fail_geo=False):
        client = _GeoClient(geo, fail_geo)
        with patch.object(webtools.httpx, "AsyncClient", lambda **kw: client):
            return await webtools._weather(text), client

    async def test_bare_city_name_is_resolved(self):
        out, client = await self._run("погода тула", lambda n, d: [dict(_TULA)] if n in ("тула", "тул") else d)
        self.assertIsNotNone(out)
        self.assertIn("Тула", out)
        self.assertNotIn("Знамя", out)
        self.assertEqual(client.params.get("latitude"), 54.19609)

    async def test_airfield_form_falls_through_to_the_city(self):
        # «туле» — аэродром в Гренландии; город должен найтись по отсечению «тул»
        out, client = await self._run(
            "погода в туле",
            lambda n, d: [dict(_TULE_AIRFIELD)] if n == "туле" else ([dict(_TULA)] if n == "тул" else d))
        self.assertEqual(client.params.get("latitude"), 54.19609)
        self.assertIn("Тула", out)

    async def test_not_a_city_falls_home_silently(self):
        out, _ = await self._run("погода туман", lambda n, d: d)
        self.assertIn("Знамя Октября", out)
        self.assertNotIn("проверить не удалось", out)

    async def test_adjective_after_weather_word_is_not_a_city(self):
        out, client = await self._run("погода хорошая", lambda n, d: [dict(_TULA)])
        self.assertEqual(client.calls, [], "прилагательное не должно ехать в геокодинг")
        self.assertIn("Знамя Октября", out)

    async def test_geocoding_outage_reports_home_with_honest_phrase(self):
        out, client = await self._run("погода тула", lambda n, d: [dict(_TULA)], fail_geo=True)
        self.assertIn("Знамя Октября", out)
        self.assertIn("проверить не удалось", out)
        self.assertEqual(client.params.get("latitude"), 55.47574)

    async def test_geocoder_retries_before_giving_up(self):
        client = _GeoClient(lambda n, d: [dict(_TULA)] if n in ("тула", "тул") else d)
        original = client.get
        attempts = {"n": 0}

        async def flaky(url, **kwargs):
            if "geocoding-api" in url:
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise httpx.ConnectError("геокодер моргнул")
            return await original(url, **kwargs)

        client.get = flaky
        with patch.object(webtools.httpx, "AsyncClient", lambda **kw: client):
            out = await webtools._weather("погода тула")
        self.assertIn("Тула", out)
        self.assertEqual(attempts["n"], 3)

    async def test_geocoder_outage_is_not_retried_every_call(self):
        client = _GeoClient(lambda n, d: [dict(_TULA)], fail_geo=True)
        with patch.object(webtools.httpx, "AsyncClient", lambda **kw: client):
            await webtools._weather("погода тула")
            first = len(client.calls)
            await webtools._weather("погода тула")
        self.assertGreaterEqual(first, 3, "первая фраза должна дойти до повторов")
        self.assertEqual(len(client.calls), first, "вторая фраза не должна долбить молчащий геокодер")

    async def test_city_result_is_cached(self):
        client = _GeoClient(lambda n, d: [dict(_TULA)] if n in ("тула", "тул") else d)
        with patch.object(webtools.httpx, "AsyncClient", lambda **kw: client):
            await webtools._weather("погода тула")
            await webtools._weather("погода тула")
        self.assertEqual(client.calls.count("тула"), 1)

    async def test_miss_is_cached_then_expires(self):
        client = _GeoClient(lambda n, d: d)
        with patch.object(webtools.httpx, "AsyncClient", lambda **kw: client):
            await webtools._weather("погода туман")
            await webtools._weather("погода туман")
            self.assertEqual(client.calls.count("туман"), 1)
            webtools._GEO_CACHE["туман"] = (time.monotonic() - 1, None)
            await webtools._weather("погода туман")
            self.assertEqual(client.calls.count("туман"), 2)

    async def test_followup_keeps_the_named_city(self):
        place = spoken_place("погода Тула")
        self.assertEqual(place, "в тула")
        out, client = await self._run("погода а завтра " + place,
                                      lambda n, d: [dict(_TULA)] if n in ("тула", "тул") else d)
        self.assertEqual(client.params.get("latitude"), 54.19609)

    def test_spoken_place_reads_bare_city(self):
        self.assertEqual(spoken_place("погода Тула"), "в тула")
        self.assertEqual(spoken_place("погода хорошая"), "")
        self.assertEqual(spoken_place("погода в Туле"), "в туле")
