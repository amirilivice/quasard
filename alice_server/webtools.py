"""Данные из интернета для ответов: погода, курс валют, новости, поиск в интернете.

Вызывается перед запросом к LLM: если вопрос требует свежих данных, возвращаем
короткую справку по-русски, которую модель использует в ответе.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from html import unescape
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree as ET

import httpx
from .intents import _number, _plural, _day_words

log = logging.getLogger("webtools")

TZ = ZoneInfo("Europe/Moscow")
DEFAULT_CITY = "Москва"

_WEATHER_RE = re.compile(r"\b(погод\w*|температур\w*|дожд\w*|снег\w*|ветер|жарко|холодно|градус\w*)\b", re.I)
_CURRENCY_RE = re.compile(r"\b(курс\w*|доллар\w*|евро|юан\w*|валют\w*)\b", re.I)
_NEWS_RE = re.compile(r"\b(новост\w*|что нового|что случилось|что происходит в мире|свежие события)\b", re.I)

_WEATHER_CODE = {
    0: "ясно", 1: "в основном ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "изморозь", 51: "слабая морось", 53: "морось", 55: "сильная морось",
    61: "небольшой дождь", 63: "дождь", 65: "сильный дождь", 66: "ледяной дождь", 67: "ледяной дождь",
    71: "небольшой снег", 73: "снег", 75: "сильный снег", 77: "снежная крупа",
    80: "ливень", 81: "ливень", 82: "сильный ливень", 85: "снегопад", 86: "сильный снегопад",
    95: "гроза", 96: "гроза с градом", 99: "сильная гроза с градом",
}


# Границы слова обязательны: без них «сказано/указано» ловятся как «казан»
_CANON_CITIES = (
    (r"\bмоскв", "Москва"),
    (r"\b(?:питер|петербург|спб)", "Санкт-Петербург"),
    (r"\bекатеринбург", "Екатеринбург"),
    (r"\bновосибирск", "Новосибирск"),
    (r"\bказан", "Казань"),
    (r"\bнижн\w*\s+новгород", "Нижний Новгород"),
)

# домашняя локация: названный город в такой фразе игнорируется
_HOME_MARKER = re.compile(r"знам[яеени]+ октябр|подольск|у нас|дома")


_PREP = {"Москва": "в Москве", "Санкт-Петербург": "в Санкт-Петербурге", "Казань": "в Казани",
         "Екатеринбург": "в Екатеринбурге", "Новосибирск": "в Новосибирске"}


def _in_city(name: str) -> str:
    return _PREP.get(name, f"в городе {name}")


_FORECAST_WEEKDAYS = (r"понедельник", r"вторник", r"сред[ау]", r"четверг", r"пятниц[ау]", r"суббот[ау]", r"воскресенье")
_FORECAST_WHEN = re.compile(
    r"\b(?:(?:в|во|на)\s+)?(?:" + "|".join(_FORECAST_WEEKDAYS) + r"|выходны[ех]|неделю)\b"
)


def _location_text(text):
    # «В пятницу» задаёт дату. В «в пятницу в Туле» нужен только второй предлог.
    return " ".join(_FORECAST_WHEN.sub(" ", text.lower()).split())


def _city_candidates(text: str) -> list[str]:
    """Города-кандидаты: сначала известные, потом слово после «в»/«во»/«на» в любых падежах."""
    low = _location_text(text)
    cands: list[str] = []
    for pat, canon in _CANON_CITIES:
        if re.search(pat, low):
            cands.append(canon)
    # ASR отдаёт текст в нижнем регистре, поэтому регистр не учитываем
    after = re.findall(r"\b(?:в|во|на)\s+([а-яёa-z\-]{3,})", low)
    for w in after:
        if w in ("москве", "москва", "погода", "городе", "сейчас", "сегодня", "завтра", "выходные"):
            continue
        forms = [w]
        for cut in (1, 2, 3):
            if len(w) - cut >= 3:
                forms.append(w[:-cut])
        for form in forms:
            if form not in cands:
                cands.append(form)
    cands.append(DEFAULT_CITY)
    return cands


def spoken_place(text: str) -> str:
    """Город фразы для прогрессии диалога: каноническое имя или слово после «в/во»."""
    low = _location_text(text)
    if _HOME_MARKER.search(low):
        return ""
    for pat, canon in _CANON_CITIES:
        if re.search(pat, low):
            return canon
    m = re.search(r"\b(?:в|во) ([а-яёa-z\-]{3,})", low)
    if m:
        return f"в {m.group(1)}"
    bare = _bare_city_words(low)
    return f"в {bare[0]}" if bare else ""


_GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
_GEO_TIMEOUT = 6.0
_GEO_RETRY_BASE = 0.4
_GEO_ERR_TTL = 60
_GEO_ERR: dict[str, float] = {}
# Город не переезжает — сутки; промах (не город или мусор ASR) гасим на десять минут.
_GEO_CACHE: dict[str, tuple[float, dict | None]] = {}
_GEO_TTL = 24 * 3600
_GEO_MISS_TTL = 10 * 60
_GEO_MAX = 512
_GEO_STOPWORDS = frozenset((
    "сейчас", "сегодня", "завтра", "послезавтра", "будет", "была", "было", "дома", "тут", "там",
    "уже", "ещё", "еще", "какая", "как", "нет", "есть", "выходные", "прогноз", "утром", "вечером",
    "днём", "ночью", "хорошая", "хорошо", "отличная", "отлично", "замечательная", "плохая",
    "скверная", "серая", "ясная", "наступает", "портится", "выпадает",
))


def _bare_city_words(low: str) -> list[str]:
    """Названный город без предлога: «погода Тула». Границы слова и стоп-слова,
    чтобы «погода хорошая» или «что сказано про погоду» не уехали в геокодинг."""
    words: list[str] = []
    for w in re.findall(r"\bпогод\w*\s+([а-яё\-]{3,})\b", low):
        if w in _GEO_STOPWORDS:
            continue
        forms = [w]
        for cut in (1, 2, 3):
            if len(w) - cut >= 3:
                forms.append(w[:-cut])
        for form in forms:
            if form not in words:
                words.append(form)
    return words


def _remember_geo(name: str, place: dict | None) -> None:
    if len(_GEO_CACHE) >= _GEO_MAX:
        _GEO_CACHE.clear()
    _GEO_CACHE[name] = (time.monotonic() + (_GEO_TTL if place else _GEO_MISS_TTL), place)


def _remember_geo_error(key: str) -> None:
    """Сбой геокодера не долбит API каждый запрос: короткая пауза на то же имя."""
    now = time.monotonic()
    for k, until in list(_GEO_ERR.items()):
        if until <= now:
            _GEO_ERR.pop(k, None)
    if len(_GEO_ERR) >= _GEO_MAX:
        _GEO_ERR.clear()
    _GEO_ERR[key] = now + _GEO_ERR_TTL


async def _resolve_city(c: httpx.AsyncClient, name: str, strict: bool = False) -> tuple[str, dict | None]:
    """Город из геокодера: «ok» с местом, «missing» (это не город), «error» (сеть молчит).
    strict отсеивает деревни и аэродромы — для голых названий после «погода»."""
    key = name.lower()
    hit = _GEO_CACHE.get(key)
    if hit and hit[0] > time.monotonic():
        return ("ok", hit[1]) if hit[1] else ("missing", None)
    if _GEO_ERR.get(key, 0) > time.monotonic():
        return ("error", None)
    results = None
    for attempt in range(3):
        try:
            g = await c.get(_GEO_URL, params={"name": name, "count": 8, "language": "ru", "format": "json"},
                            timeout=_GEO_TIMEOUT)
            g.raise_for_status()
            results = (g.json() or {}).get("results") or []
            break
        except Exception:  # noqa: BLE001
            if attempt == 2:
                _remember_geo_error(key)
                return ("error", None)
            await asyncio.sleep(_GEO_RETRY_BASE * (attempt + 1))
    best, best_score = None, -1.0
    for p in results:
        pname = (p.get("name") or "").lower()
        if not pname or not pname.startswith(key[:3]):
            continue
        code = str(p.get("feature_code", ""))
        if code and not code.startswith("PPL"):
            continue  # аэродромы и прочие не-города, включая «Туле» в Гренландии
        pop = p.get("population") or 0
        if strict and pop < 1000:
            continue
        score = 100.0 if pname == key else (50.0 if pname.startswith(key) else 0.0)
        score += 30.0 + min(pop, 20_000_000) / 1_000_000
        if score > best_score:
            best, best_score = p, score
    if best is None:
        _remember_geo(key, None)
        return ("missing", None)
    _remember_geo(key, best)
    return ("ok", best)


def forecast_indices(text, today):
    if "послезавтра" in text:
        return [2]
    if "завтра" in text:
        return [1]
    if "выходн" in text:
        saturday = (5 - today.weekday()) % 7
        return [saturday, saturday + 1]
    if "недел" in text:
        return list(range(7))
    for day, patterns in enumerate(_FORECAST_WEEKDAYS):
        if re.search(rf"\b{patterns}\b", text):
            return [(day - today.weekday()) % 7]
    date = re.search(r"\b(\d{1,2})[./](\d{1,2})\b", text)
    if not date:
        months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
        named = re.search(r"\b(\d{1,2}) (" + "|".join(months) + r")\b", text)
        if named:
            from datetime import date as Date
            try:
                target = Date(today.year, months.index(named[2])+1, int(named[1]))
            except ValueError:
                return []
            days = (target - today).days
            return [days] if 0 <= days <= 7 else []
    if date:
        from datetime import date as Date
        try:
            days = (Date(today.year, int(date[2]), int(date[1])) - today).days
        except ValueError:
            return []
        return [days] if 0 <= days <= 7 else []
    return [0]


def _spoken_number(value, feminine=False):
    n = int(round(value))
    if n < 0:
        return "минус " + _spoken_number(-n, feminine)
    if n < 100:
        return _number(n, feminine)
    if n == 100:
        return "сто"
    raise ValueError("weather value out of range")


def _temperature(value):
    n = int(round(value))
    sign = "плюс " if n > 0 else ""
    return sign + _spoken_number(n) + " " + _plural(abs(n), "градус", "градуса", "градусов")


def _percentage(value):
    if value is None:
        return "вероятность осадков неизвестна"
    n = int(round(value))
    return "вероятность осадков " + _spoken_number(n) + " " + _plural(n, "процент", "процента", "процентов")


def _forecast_date(date):
    d = datetime.fromisoformat(date)
    months = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
    return _day_words(d.day) + " " + months[d.month - 1]


def _clock_time(local):
    return (_number(local.hour) + " " + _plural(local.hour, "час", "часа", "часов") + " " +
            _number(local.minute, True) + " " + _plural(local.minute, "минута", "минуты", "минут"))


_HOME_LAT, _HOME_LON = 55.47574, 37.53836


async def current_brief() -> str | None:
    """Короткая строка текущей погоды дома для карточки дня; None, если источник молчит."""
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            f = await c.get("https://api.open-meteo.com/v1/forecast", params={
                "latitude": _HOME_LAT, "longitude": _HOME_LON,
                "current": "temperature_2m,weather_code", "timezone": "auto"})
            f.raise_for_status()
            cur = (f.json() or {}).get("current") or {}
            if cur.get("temperature_2m") is None:
                return None
            desc = _WEATHER_CODE.get(cur.get("weather_code"))
            return f"Сейчас {_temperature(float(cur['temperature_2m']))}" + (f", {desc}" if desc else "")
    except Exception:  # noqa: BLE001
        return None


async def _weather(text: str) -> str | None:
    try:
        low = text.lower()
        async with httpx.AsyncClient(timeout=8) as c:
            # город без предлога («погода Казань», «погода Тула») — тоже явное указание, а не дом
            location = _location_text(low)
            bare = _bare_city_words(location) if not _HOME_MARKER.search(low) else []
            named = bool(re.search(r"\b(?:в|во) [а-яёa-z]", location)) or any(
                re.search(pat, low) for pat, _ in _CANON_CITIES)
            home = not (named or bare) or bool(_HOME_MARKER.search(low))
            honest = ""
            if home:
                place = {"latitude": 55.47574, "longitude": 37.53836, "name": "посёлок Знамя Октября"}
            else:
                # Не подменяем неизвестный явно заданный город Москвой.
                place = None
                geo_error = False
                # Сначала выверенные имена (канон и падежи после «в»), затем догадки
                # после слова «погода» — иначе догадка с той же строчкой затрёт кэш канона.
                for candidate in [x for x in _city_candidates(text) if x != DEFAULT_CITY]:
                    status, hit = await _resolve_city(c, candidate)
                    geo_error = geo_error or status == "error"
                    if status == "ok":
                        place = hit
                        break
                if place is None:
                    for candidate in bare:
                        status, hit = await _resolve_city(c, candidate, strict=True)
                        geo_error = geo_error or status == "error"
                        if status == "ok":
                            place = hit
                            break
                if place is None and re.search(r"москв", low):
                    status, hit = await _resolve_city(c, "Москва")
                    geo_error = geo_error or status == "error"
                    place = hit
                if place is None:
                    if named:
                        return "Не удалось определить город для прогноза. Уточни его название."
                    place = {"latitude": 55.47574, "longitude": 37.53836, "name": "посёлок Знамя Октября"}
                    if geo_error:
                        honest = "Город проверить не удалось — показываю погоду дома. "
            f = await c.get("https://api.open-meteo.com/v1/forecast", params={
                "latitude": place["latitude"], "longitude": place["longitude"],
                "current": "temperature_2m,weather_code,wind_speed_10m,apparent_temperature",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
                "hourly": "temperature_2m,precipitation_probability,weather_code",
                "timezone": "auto", "forecast_days": 8, "wind_speed_unit": "ms"})
            f.raise_for_status()
            d = f.json()
        local = datetime.now(ZoneInfo(d.get("timezone") or "Europe/Moscow"))
        indices = forecast_indices(low, local.date())
        if not indices:
            return "По этому запросу нет прогноза в пределах ближайших восьми дней. Уточни дату."
        cur, day, hourly = d.get("current", {}), d.get("daily", {}), d.get("hourly", {})
        parts = [honest + "Погода: " + place["name"] + "."]
        period = next((p for p in ("утром", "днем", "вечером", "ночью") if p in low.replace("ё", "е")), None)
        if period:
            hours = {"утром": (6, 12), "днем": (12, 18), "вечером": (18, 24), "ночью": (0, 6)}[period]
            for i in indices:
                date = day["time"][i]
                selected = [k for k, stamp in enumerate(hourly["time"]) if stamp.startswith(date) and hours[0] <= int(stamp[11:13]) < hours[1]]
                temps = [hourly["temperature_2m"][k] for k in selected if hourly["temperature_2m"][k] is not None]
                rains = [hourly["precipitation_probability"][k] for k in selected if hourly["precipitation_probability"][k] is not None]
                if temps:
                    parts.append(f"{_forecast_date(date)} {period}: минимум {_temperature(min(temps))}, максимум {_temperature(max(temps))}; {_percentage(max(rains) if rains else None)}.")
        else:
            if indices == [0] and not re.search(r"сегодня|недел|выходн", low):
                description = _WEATHER_CODE.get(cur.get("weather_code"), "условия не уточнены")
                wind = int(round(cur['wind_speed_10m']))
                parts.append(f"Сейчас {description}, {_temperature(cur['temperature_2m'])}, ощущается как {_temperature(cur['apparent_temperature'])}. Ветер {_spoken_number(wind)} {_plural(wind, 'метр', 'метра', 'метров')} в секунду.")
            for i in indices:
                date = day["time"][i]
                description = _WEATHER_CODE.get(day["weather_code"][i], "условия не уточнены")
                parts.append(f"{_forecast_date(date)}: {description}, минимум {_temperature(day['temperature_2m_min'][i])}, максимум {_temperature(day['temperature_2m_max'][i])}, {_percentage(day['precipitation_probability_max'][i])}.")
        parts.append(f"Источник Open Meteo, получено в {_clock_time(local)}.")
        return " ".join(parts)
    except Exception as e:
        log.warning("погода недоступна: %s", type(e).__name__)
        return None


_CACHE: dict[str, tuple[float, str]] = {}


async def _cached_fetch(key: str, ttl: float, url: str, params: dict | None = None, **kw) -> str | None:
    """Кэш сырых ответов: курсы и лента меняются редко, долбить их каждый вопрос незачем."""
    hit = _CACHE.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=8, **kw) as c:
            r = await c.get(url, params=params)
            r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        log.warning("Источник недоступен (%s)", type(e).__name__)
        return None
    _CACHE[key] = (time.monotonic() + ttl, r.text)
    return r.text


async def _currency(text: str) -> str | None:
    xml = await _cached_fetch("cbr", 6 * 3600, "https://www.cbr.ru/scripts/XML_daily.asp")
    if xml is None:
        return None
    names = {"доллар": "USD", "доллара": "USD", "евро": "EUR", "юан": "CNY"}
    want = {code for key, code in names.items() if key in text.lower()} or {"USD", "EUR"}
    out = []
    for code in want:
        m = re.search(rf'<CharCode>{code}</CharCode>.*?<Nominal>(\d+)</Nominal>.*?<Value>([\d,]+)</Value>',
                      xml, re.S)
        if m:
            nominal, value = int(m.group(1)), float(m.group(2).replace(",", "."))
            out.append(f"{nominal} {code} = {value:.2f} ₽")
    date = re.search(r'<ValCurs Date="([^"]+)"', xml)
    return ("Курс ЦБ РФ на " + (date[1] if date else "дату публикации") + ": " + ", ".join(out) + ".") if out else None


async def _news(text: str) -> str | None:
    xml = await _cached_fetch("lenta", 15 * 60, "https://lenta.ru/rss/news", follow_redirects=True)
    if xml is None:
        return None
    root = ET.fromstring(xml)
    items = root.findall("./channel/item")
    topic = re.sub(r"\b(?:расскажи|покажи|какие|последние|свежие|новости|нового|что|сейчас|сегодня|про|о|об|в|мире|мир|мировые|есть)\b", " ", text.lower())
    words = [w[:max(4, len(w)-2)] for w in topic.split() if len(w) > 2]
    if words:
        items = [i for i in items if any(w in ((i.findtext("title") or "") + " " + (i.findtext("description") or "")).lower() for w in words)]
    if not items:
        return "В текущей ленте Lenta.ru новостей по этой теме не нашла."
    titles = [(i.findtext("title") or "").strip() for i in items[:4]]
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    return f"Заголовки Lenta.ru, проверено {now:%d.%m в %H:%M}: " + "; ".join(titles) + "."


_HOROSCOPE_RE = re.compile(r"\bгороскоп\w*|\bастропрогноз\w*|\bчто зв[её]зды\b", re.I)
# (регулярка в тексте, русское имя, английское имя для API)
_ZODIAC = (
    (r"овн", "Овен", "aries"),
    (r"тельц", "Телец", "taurus"),
    (r"близнец", "Близнецы", "gemini"),
    (r"\bрак\w*", "Рак", "cancer"),
    (r"льв", "Лев", "leo"),
    (r"\bдев\w*", "Дева", "virgo"),
    (r"\bвес\w*", "Весы", "libra"),
    (r"скорпион", "Скорпион", "scorpio"),
    (r"стрелец", "Стрелец", "sagittarius"),
    (r"козерог", "Козерог", "capricorn"),
    (r"водоле", "Водолей", "aquarius"),
    (r"\bрыб\w*", "Рыбы", "pisces"),
)


def zodiac_sign(text: str) -> tuple[str, str] | None:
    """(русское имя, английское имя для API) знака зодиака, названного во фразе."""
    low = text.lower()
    for pat, ru, en in _ZODIAC:
        if re.search(pat, low):
            return ru, en
    return None


async def horoscope_context(sign: tuple[str, str]) -> str | None:
    """Гороскоп знака на сегодня из бесплатного API; None при неудаче."""
    ru, en = sign
    raw = await _cached_fetch(f"horoscope-{en}", 6 * 3600,
                              "https://freehoroscopeapi.com/api/v1/get-horoscope/daily",
                              params={"sign": en, "day": "TODAY"}, follow_redirects=True)
    if raw is None:
        return None
    try:
        data = json.loads(raw).get("data") or {}
        horo = (data.get("horoscope") or "").strip()
    except Exception:  # noqa: BLE001
        return None
    if not horo:
        return None
    return (f"Гороскоп для знака {ru} на сегодня (дата {data.get('date', '')}, "
            f"источник freehoroscopeapi.com), оригинал: {horo}. "
            f"Перескажи его по-русски в своём обычном стиле, сохранив смысл; "
            f"не выдумывай деталей сверх текста.")


async def _gnews_search(query: str, limit: int = 5) -> str | None:
    """Google News RSS: свежие заголовки по любому запросу — DDG с этого IP блокируют."""
    try:
        async with httpx.AsyncClient(timeout=8, headers=_UA) as c:
            r = await c.get("https://news.google.com/rss/search",
                            params={"q": query, "hl": "ru", "gl": "RU", "ceid": "RU:ru"})
            r.raise_for_status()
        items = ET.fromstring(r.text).findall("./channel/item")
        if not items:
            return None
        lines = [f"Поиск Google News по запросу «{query}» (используй в ответе, называй источники):"]
        for i, it in enumerate(items[:limit], 1):
            title = (it.findtext("title") or "").strip()
            src = it.find("source")
            pub = (it.findtext("pubDate") or "").strip()[:16]
            extra = ", ".join(x for x in ((src.text if src is not None else ""), pub) if x)
            lines.append(f"{i}) {title}" + (f" [{extra}]" if extra else ""))
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001
        log.warning("поиск: Google News недоступен: %s", type(e).__name__)
        return None


_GOOGLE_VERB_RE = re.compile(r"\b(?:за|по)?гугл(?:и|ить|ишь|ите|ани)\b", re.I)
_SEARCH_VERB_RE = re.compile(r"\b(?:ищи|найди|узнай|поищи(?:те)?|поискать|найти|узнать|проверь(?= (?:информацию|новости|дату выхода)))\b", re.I)
_NET_RE = re.compile(
    r"\b(?:(?:в|по|из)\s+(?:интернет[аеу]?|инет[аеу]?|сети|гугл[еау]?|google|яндекс[еау]?)|онлайн)\b", re.I)
_LOOK_RE = re.compile(
    r"\b(?:посмотри|глянь|проверь|проверь-ка|пробей|посмотреть|проверить|посмотришь|глянешь|"
    r"поищешь|найдешь|найдёшь|поиск|покажи|расскажи|выясни|прочитай)\b", re.I)
_FRESH = re.compile(
    r"^(?:когда (?:выйдет|выходит|состоится|начнется|начнётся)|какие последние новости|"
    r"(?:сколько (?:сейчас |сегодня )?стоит|какая (?:сейчас |сегодня )?цена) .+ (?:сегодня|сейчас)|"
    r"(?:сколько (?:сейчас|сегодня) стоит|какая (?:сейчас|сегодня) цена)|"
    r"(?:кто|что) (?:сейчас|сегодня) (?:лидирует|возглавляет|победил|выиграл|происходит))\b", re.I)
_LEAD = re.compile(
    r"^(?:(?:алиса|эй|слушай|ну|а|ты|давай|будь добра|пожалуйста|можешь|сможешь|можно|"
    r"могла бы ты|не могла бы ты|мне|нам|расскажи мне|я хочу чтобы ты|я хочу)[\s,.:!—-]+)+", re.I)
_FORBID_WEB = re.compile(
    r"\b(?:без (?:интернета|сети)|не (?:надо |нужно |стоит |хочу )?(?:ищи|искать|поиск\w*|гугл\w*|"
    r"загугл\w*|погугл\w*|смотри|проверяй|отправляй)|парол\w*|токен доступа|api[- ]?ключ\w*)\b", re.I)
_LOCAL_LEAD = re.compile(
    r"^(?:запиши|запомни|добавь|записать|создай|поставь|поставить|напомни|включи|выключи|"
    r"запусти(?! поиск)|назови заметку|он сказал|она сказала|переведи фразу|что значит|как сказать)\b", re.I)
_TRIM = " \t\n,.!?;:—-"
_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}
# Wikimedia отбивает браузерный User-Agent (429) и дефолтный httpx (403) — нужен описательный.
_WIKI_UA = {"User-Agent": "kolonka-home-assistant/1.0 (personal use)"}

_NO_TOPIC = ("Пользователь просит поискать в интернете, но не назвал тему. "
             "Спроси, что именно искать.")


def _search_plan(text: str) -> tuple[bool, str]:
    """Remove only the request and its channel, retaining the topic on either side."""
    if not text or len(text) > 1000 or _FORBID_WEB.search(text):
        return False, ""
    body = _LEAD.sub("", text.strip(_TRIM)).strip(_TRIM)
    if _LOCAL_LEAD.match(body):
        return False, ""
    if re.search(r"\b(?:в (?:моих |наших )?(?:заметках|делах|покупках|напоминаниях|записях)|"
                 r"в (?:эмби|emby|згпд)|мои (?:дела|заметки|напоминания|покупки))\b", body, re.I):
        return False, ""
    net = _NET_RE.search(body)
    verbs = [_GOOGLE_VERB_RE.search(body), _SEARCH_VERB_RE.search(body)]
    if net:
        verbs.append(_LOOK_RE.search(body))
    verb = min(filter(None, verbs), key=lambda mark: mark.start(), default=None)
    if not verb:
        if _FRESH.match(body):
            return True, body
        return False, ""
    if verb.start() and re.search(r"\b(?:не|никогда|отмена|цитата|сказал\w*|пример|фраз\w*)\b", body[:verb.start()], re.I):
        return False, ""
    if verb.start() and not net and not _GOOGLE_VERB_RE.search(body):
        return False, ""
    if not net and verb[0].lower() in {"найти", "поискать", "узнать"} and body == text.strip(_TRIM):
        return False, ""
    # A trailing "в интернете" used to erase everything between the two markers.
    left, right = body[:verb.start()], body[verb.end():]
    if net:
        if net.end() <= verb.start():
            left = _NET_RE.sub(" ", left, count=1)
        elif (not re.sub(r"\b(?:мне|нам|пожалуйста|ка)\b", "", right[:net.start() - verb.end()], flags=re.I).strip(_TRIM)
              or not body[net.end():].strip(_TRIM) and not _GOOGLE_VERB_RE.search(body)):
            right = _NET_RE.sub(" ", right, count=1)
    left, right = (part.strip(_TRIM) for part in (left, right))
    if left.lower() in {"выполни", "сделай", "запусти", "произведи"} or (
            len(left.split()) == 1 and body[:verb.start()].rstrip().endswith(",") and not right):
        left = ""
    if verb[0].lower() == "поиск" and left.lower() in {"через", "используй"}:
        left = ""
    query = " ".join((left + " " + right).split()).strip(_TRIM)
    query = re.sub(r"^(?:(?:мне|нам|пожалуйста|ка|информацию (?:о|про))\b[\s,.:—-]*)+", "", query, flags=re.I)
    query = re.sub(r"[\s,]+пожалуйста$", "", query, flags=re.I).strip(_TRIM)
    if query.lower() in {"это", "об этом", "про это", "там", "информацию", "что-нибудь"}:
        query = ""
    return True, query


def explicit_search(text: str) -> bool:
    lead = _LEAD.sub("", text.strip(_TRIM))
    marked = (_NET_RE.search(text) or _GOOGLE_VERB_RE.search(text) or _FRESH.match(lead)
              or re.match(r"(?:поищи|найди|узнай|провер[ьи]) (?:мне )?(?:информацию|инфу|сведения|"
                          r"(?:свежие |последние )?новости|отзывы|дату выхода)\b", lead, re.I))
    return bool(marked and _search_plan(text)[0])


def prefer_search(assistant, device, text: str) -> bool:
    """An explicit web channel takes priority over guessing a media title."""
    if not explicit_search(text):
        return False
    if not assistant:
        return True
    return not (assistant.store.context(device).get("pending") or assistant.ringing.get(device)
                or assistant.media_dialogue.pending.get(device))


def topic_reply(text: str) -> bool:
    """Only an otherwise unhandled topic may complete the one-shot voice prompt."""
    bare = re.sub(r"\s+", " ", text.strip().lower().replace("ё", "е"))
    bare = re.sub(r"[\s,.!?]+$", "", bare)
    bare = re.sub(r"[\s,.!?]+$", "", bare.removesuffix(" пожалуйста")).strip()
    bare = re.sub(r"[\s,.!?]+$", "", bare).strip()
    if bare in ("еще", "дальше", "назад", "пауза", "продолжи"):
        return False
    return bool(text.strip() and not _search_plan(text)[0] and not _FORBID_WEB.search(text)
                and not _LOCAL_LEAD.match(text) and not re.search(
                    r"\b(?:нет|да|не|отмена|отмени|передумал\w*|ничего|хватит|стоп|забудь|"
                    r"дел[ао]?|напоминани\w*|замет\w*|парол\w*|покупк\w*|будильник\w*|таймер\w*|"
                    r"сценари\w*|пылесос\w*|робот\w*|лоток|включи|выключи|запусти)\b", text, re.I))


def _strip_tags(s: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _real_url(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        if qs.get("uddg"):
            return qs["uddg"][0]
    return href


def _parse_results(page: str, limit: int = 5) -> list[tuple[str, str, str]]:
    """(заголовок, домен, сниппет) из HTML-выдачи DuckDuckGo."""
    snippets = [_strip_tags(s) for s in
                re.findall(r'<a\b[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>', page, re.S)]
    out = []
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page, re.S):
        attrs, inner = m.group(1), m.group(2)
        if "result__a" not in attrs:
            continue
        href = re.search(r'href="([^"]+)"', attrs)
        title = _strip_tags(inner)
        if not href or not title:
            continue
        url = _real_url(href.group(1))
        out.append((title, urlparse(url).netloc or url[:60],
                    (snippets[len(out)] if len(out) < len(snippets) else "")[:300]))
        if len(out) >= limit:
            break
    return out


async def _ddg_search(query: str, limit: int = 5) -> list[tuple[str, str, str]] | None:
    """Выдача DuckDuckGo; при блокировке (202/403) или сбое — None, без повторов."""
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=True, headers=_UA) as c:
            r = await c.get("https://html.duckduckgo.com/html/", params={"q": query})
            if r.status_code != 200:
                log.info("поиск: DuckDuckGo отдал %s", r.status_code)
                return None
            return _parse_results(r.text, limit) or None
    except Exception as e:  # noqa: BLE001
        log.warning("поиск: DuckDuckGo недоступен: %s", type(e).__name__)
        return None


async def _mwmbl_search(query: str, limit: int = 5) -> list[tuple[str, str, str]] | None:
    """mwmbl.org — бесплатный независимый поисковый индекс; с этого IP отвечает (DDG блокируется)."""
    raw = await _cached_fetch(f"mwmbl-{query.lower()}", 300,
                              "https://api.mwmbl.org/api/v1/search/",
                              params={"s": query}, follow_redirects=True)
    if raw is None:
        return None
    try:
        items = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(items, list) or not items:
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = "".join(p.get("value", "") for p in item.get("title") or [])
        url = item.get("url") or ""
        if not title.strip() or not url:
            continue
        snippet = "".join(p.get("value", "") for p in item.get("extract") or [])[:300]
        out.append((title.strip(), urlparse(url).netloc or url[:60], snippet))
        if len(out) >= limit:
            break
    return out or None


async def _wiki_search(query: str, limit: int = 3) -> list[dict]:
    """Википедия: заголовки и вводные статьи — крайний запасной источник."""
    try:
        async with httpx.AsyncClient(timeout=8, headers=_WIKI_UA) as c:
            r = await c.get("https://ru.wikipedia.org/w/api.php", params={
                "action": "query", "generator": "search", "gsrsearch": query, "gsrlimit": limit,
                "prop": "extracts", "exintro": 1, "explaintext": 1, "format": "json", "redirects": 1})
            r.raise_for_status()
            pages = (r.json().get("query") or {}).get("pages") or {}
    except Exception as e:  # noqa: BLE001
        log.warning("поиск: Википедия недоступна: %s", type(e).__name__)
        return []
    out = []
    for page in sorted(pages.values(), key=lambda p: p.get("index", 0)):
        extract = (page.get("extract") or "").strip()
        if page.get("title") and extract:
            out.append({"title": page["title"], "text": extract[:600]})
    return out


_SEARCH_BUDGET = 3.8


async def _web_search(query: str, limit: int = 5) -> str | None:
    """Справка для модели: mwmbl-поиск, DuckDuckGo, Google News и Википедия тянутся параллельно."""
    tasks = [asyncio.create_task(fetch) for fetch in (
        _mwmbl_search(query, limit), _ddg_search(query, limit),
        _gnews_search(query), _wiki_search(query))]
    try:
        # Keep completed sources even if one of the four providers hangs.
        await asyncio.wait(tasks, timeout=_SEARCH_BUDGET)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    mwmbl, ddg, news, wiki = [None if isinstance(x, BaseException) else x for x in results]
    blocks = []
    for src, items in (("mwmbl", mwmbl), ("DuckDuckGo", ddg)):
        if items:
            lines = [f"Поиск {src} по запросу «{query}» (используй в ответе, называй источники):"]
            for i, (title, domain, snip) in enumerate(items, 1):
                lines.append(f"{i}) {title} — {domain}: {snip}")
            blocks.append("\n".join(lines))
    if news:
        blocks.append(news)
    if wiki:
        lines = [f"Справка Википедии по запросу «{query}» (используй в ответе):"]
        lines += [f"{i}) {p['title']}: {p['text']}" for i, p in enumerate(wiki, 1)]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else None


def is_weather_query(text):
    if not _WEATHER_RE.search(text):
        return False
    return bool(re.search(r"погод", text, re.I)) or not re.search(r"духовк|кипен|температура тела|температуру тела|температура воды|градус\w* (?:цельсия|фаренгейта|алкогол)|в угле|треугольник|процессор|видеокарт", text, re.I)


async def context_for(text: str) -> str | None:
    """Короткая справка из интернета под вопрос, либо None."""
    if not text or _FORBID_WEB.search(text):
        return None
    try:
        need, query = _search_plan(text)
        if need and explicit_search(text):
            return await _web_search(query) if query else _NO_TOPIC
        if _HOROSCOPE_RE.search(text):
            sign = zodiac_sign(text)
            if sign:
                horo = await horoscope_context(sign)
                if horo:
                    return horo
                return await _web_search(f"гороскоп для {sign[0]} на сегодня")
            return ("Пользователь просит гороскоп, но не назвал знак зодиака. "
                    "Коротко спроси, какой у него знак.")
        if is_weather_query(text):
            return await _weather(text)
        if _CURRENCY_RE.search(text):
            return await _currency(text)
        if need:
            return await _web_search(query) if query else _NO_TOPIC
        if _NEWS_RE.search(text):
            return await _news(text)
    except Exception as e:  # noqa: BLE001
        log.warning("webtools: %s", type(e).__name__)
    return None


if __name__ == "__main__":
    import asyncio
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    for q in ("Какая погода в Москве?", "Какой курс доллара?", "Что нового в мире?", "Погугли курс биткоина"):
        print(q, "->", asyncio.run(context_for(q)))
