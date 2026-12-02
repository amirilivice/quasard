"""Прогноз погоды через wttr.in."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .config import DeviceCfg

log = logging.getLogger("web")

_DAY_NAMES = ("сегодня", "завтра", "послезавтра")


def _num(value: object) -> int:
    try:
        return int(float(str(value)))
    except (ValueError, OverflowError):
        return 0


def _text(obj: dict) -> str:
    for key in ("lang_ru", "weatherDesc"):
        items = obj.get(key) or []
        if items and (value := str(items[0].get("value") or "").strip()):
            return value.lower()
    return ""


async def _wttr_json(location: str) -> dict | None:
    url = f"https://wttr.in/{quote(location, safe=',.')}"
    async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "curl/8.0"}) as client:
        for attempt in (1, 2):
            try:
                response = await client.get(url, params={"format": "j1", "lang": "ru"})
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                log.warning("Прогноз, попытка %d: %r", attempt, exc)
    return None


async def forecast(device: DeviceCfg, city: str = "", day: str = "") -> str:
    city, day = city.strip(), day.strip().lower()
    if day and day not in _DAY_NAMES:
        try:
            target = date.fromisoformat(day)
        except ValueError:
            return "нужны сегодня, завтра, послезавтра или дата ГГГГ-ММ-ДД"
    else:
        target = None

    try:
        data = await _wttr_json(city or f"{device.latitude},{device.longitude}")
        if not data or not (days := data.get("weather")):
            return "погода не ответила"
        first = date.fromisoformat(days[0]["date"])
        today = first if city else datetime.now(ZoneInfo(device.timezone)).date()
        if target is None:
            offset = _DAY_NAMES.index(day) if day else 0
            target = today + timedelta(days=offset)
        if target < today:
            return "эта дата уже прошла"
        if target >= today + timedelta(days=len(_DAY_NAMES)):
            return "доступен прогноз на три дня"
        forecast_day = next((item for item in days if date.fromisoformat(item["date"]) == target), None)
        if forecast_day is None:
            return "на эту дату прогноза нет"

        area = ((data.get("nearest_area") or [{}])[0].get("areaName") or [{}])[0]
        place = str(area.get("value") or "").strip() or city or "Погода дома"
        head = f"{place}, {target:%d.%m}"
        sentences = []
        if target == today and (current := data.get("current_condition")):
            now = current[0]
            description = _text(now)
            sentences.append(f"Сейчас {_num(now.get('temp_C')):+d} °C, ощущается как "
                             f"{_num(now.get('FeelsLikeC')):+d} °C" + (f", {description}" if description else ""))
        lo, hi = _num(forecast_day.get("mintempC")), _num(forecast_day.get("maxtempC"))
        hourly = forecast_day.get("hourly") or []
        mid = next((h for h in hourly if str(h.get("time")) == "1200"), {})
        description = _text(mid)
        sentences.append(f"За день от {lo:+d} до {hi:+d} °C" + (f", днём {description}" if description else ""))
        rain = max((_num(h.get("chanceofrain")) for h in hourly), default=0)
        snow = max((_num(h.get("chanceofsnow")) for h in hourly), default=0)
        wind = max((_num(h.get("windspeedKmph")) for h in hourly), default=0)
        precipitation = [f"{name} до {chance}%" for name, chance in (("дождь", rain), ("снег", snow)) if chance]
        if precipitation:
            sentences.append("Осадки: " + ", ".join(precipitation))
        if wind:
            sentences.append(f"Ветер до {wind} км/ч")
        return f"{head}: " + ". ".join(sentences) + "."
    except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
        log.warning("Не удалось разобрать прогноз: %r", exc)
        return "погода не ответила"
