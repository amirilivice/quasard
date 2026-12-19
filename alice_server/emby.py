"""Голосовое управление Emby на одном выбранном Samsung, с историей профиля tv."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx
from websockets.exceptions import WebSocketException

from .assistant_time import say_duration
from .phrases import spoken_list_label
from .samsung_tv import SamsungTV, update_private
from .emby_commands import Command, audio_name, match as match, normal, spoken_numbers as spoken_numbers

log = logging.getLogger("emby")
TICKS = 10_000_000
# Голосовой бюджет запуска: тишина дольше воспринимается как отказ (ср. MUSIC_CONFIRM_TIMEOUT_S).
PLAY_BUDGET_S = 10.0
PLAY_PROGRESS_S = 5.0
PLAY_VOICE_LIMIT_S = 22.0
# Stable Series Id in the configured Emby catalogue, not a match on part of a title.
SERIES_AUDIO_DEFAULTS = {"6358": "Red Head Sound"}

TRACK_ORDINALS = ("Первая", "Вторая", "Третья", "Четвёртая", "Пятая", "Шестая", "Седьмая", "Восьмая")
SPOKEN_TRACK_NAMES = {"redheadsound": "Рэд Хэд Саунд", "winmedia": "Вин Медиа", "tvshows": "Ти Ви Шоус"}
SPOKEN_LANGUAGES = {"eng": "английский", "en": "английский", "rus": "русский", "ru": "русский"}


def _spoken_track_name(stream):
    title = stream.get("Title") or ""
    key = audio_name(title)
    if key in SPOKEN_TRACK_NAMES:
        return SPOKEN_TRACK_NAMES[key]
    language = SPOKEN_LANGUAGES.get(stream.get("Language"))
    if not title and language:
        return f"{language} звук" if stream.get("Type") == "Audio" else f"язык {language}"
    label = normal(title or stream.get("DisplayTitle") or "без названия")[:60]
    return spoken_list_label(label)


@dataclass
class AudioQueue:
    session_id: str
    profile_id: str
    items: frozenset[str]
    title: str
    current_id: str
    seen_at: float


def _named_audio(streams, title):
    key = audio_name(title)
    return [stream for stream in streams if any(value and audio_name(value) == key
            for value in (stream.get("Title"), stream.get("DisplayTitle")))]



def _series_word(count: int) -> str:
    if count % 10 == 1 and count % 100 != 1:
        return "серия"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return "серии"
    return "серий"


class Emby:
    def __init__(self):
        self.account = Path(os.environ.get("EMBY_ACCOUNT", "/opt/kolonka/home/emby-account.json"))
        self.tv = SamsungTV(self.account)
        self._command_lock = asyncio.Lock()
        self.last_choices = []
        self.last_series = None
        self.last_track_item = None
        self.audio_queue: AudioQueue | None = None
        self._next_audio_poll = 0.0

    def active_for(self, device: str) -> bool:
        try:
            return device in json.loads(self.account.read_text()).get("voice_devices", [])
        except (OSError, ValueError) as exc:
            log.warning("Emby account не читается (active_for): %r", exc)
            return False

    def target(self, device: str, enabled: bool):
        if not self.account.exists():
            return
        cfg = json.loads(self.account.read_text())
        devices = set(cfg.get("voice_devices", []))
        devices.add(device) if enabled else devices.discard(device)
        update_private(self.account, {"voice_devices": sorted(devices)})

    async def _request(self, method: str, path: str, *, params=None, body=None):
        cfg = json.loads(self.account.read_text())
        async with httpx.AsyncClient(base_url=cfg["base_url"], headers={"X-Emby-Token": cfg["api_key"]}, timeout=15) as client:
            response = await client.request(method, path, params=params, json=body)
            response.raise_for_status()
            return response.json() if response.content else {}

    async def _within_budget(self, coro, deadline: float | None):
        """Ограничить вызов остатком общего дедлайна запуска; без дедлайна — как раньше.
        Отмена прерывает ожидание, но уже отправленные пакеты не отзываются — это
        ограничение зафиксировано в STATUS и в ответе голоса (результат неизвестен)."""
        if deadline is None:
            return await coro
        left = deadline - time.monotonic()
        if left <= 0:
            if inspect.iscoroutine(coro):
                coro.close()
            raise asyncio.TimeoutError()
        return await asyncio.wait_for(coro, timeout=left)

    def select_session(self, sessions: list[dict]) -> dict | None:
        cfg = json.loads(self.account.read_text())
        # У сервера есть другие Samsung за пределами дома. Их не выбираем даже
        # при отсутствии домашнего телевизора или при смене его session id.
        matches = [s for s in sessions if str(s.get("InternalDeviceId")) == str(cfg["device_internal_id"])
                   and s.get("RemoteEndPoint", "").split(":")[0] == cfg["tv_ip"]]
        if len(matches) > 1:
            raise RuntimeError("У телевизора несколько сеансов Emby. Перезапусти приложение на телевизоре.")
        return matches[0] if matches else None

    async def session(self, wake=False, deadline: float | None = None) -> dict:
        started = time.time()
        require_fresh = await self._within_budget(self.tv.ensure_emby(), deadline) if wake else False
        launched = require_fresh
        repaired = False
        attempts = 20 if wake else 1
        for attempt in range(attempts):
            result = self.select_session(await self._within_budget(self._request("GET", "/Sessions"), deadline))
            if result:
                fresh = self._activity(result) >= started - 1
                cfg = json.loads(self.account.read_text())
                if (not require_fresh or fresh) and result.get("UserId") != cfg["user_id"]:
                    raise RuntimeError("В Emby на телевизоре выбери профиль tv, чтобы продолжить твой просмотр.")
                if result.get("SupportsRemoteControl") and (not require_fresh or fresh) and result.get("Id"):
                    return result
                if (wake and attempt >= 3 and not launched and not repaired
                        and not result.get("SupportsRemoteControl")):
                    repaired = True
                    # Only repair a client that was already open. After a cold launch
                    # the stale server record must not trigger a DELETE on Samsung.
                    started = time.time()
                    require_fresh = True
                    try:
                        await self._within_budget(self.tv.restart_emby(), deadline)
                    except httpx.HTTPStatusError as exc:
                        log.warning("Emby app restart rejected: HTTP %s; waiting for control", exc.response.status_code)
                    except httpx.RequestError as exc:
                        log.warning("Emby app restart transport failed: %s; waiting for control", type(exc).__name__)
                    except asyncio.TimeoutError:
                        break  # дедлайн исчерпан — больше не ждём и ничего не отправляем
            if attempt < attempts - 1:
                delay = 1 if deadline is None else min(1, deadline - time.monotonic())
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
        raise RuntimeError("Emby на телевизоре не подключился к управлению.")

    async def _title_fallback(self, items, uid, title, kind):
        if items or not re.search(r"[а-я]{4,}[уиы]$", title):
            return items
        data = await self._request("GET", f"/Users/{uid}/Items", params={
            "SearchTerm": title[:-1], "Recursive": "true", "IncludeItemTypes": kind,
            "Fields": "UserData,OriginalTitle,ProductionYear", "Limit": 100,
        })
        return data.get("Items", [])

    async def _play_candidates(self, title: str, kind: str, *, exact_only: bool = False) -> list[dict]:
        cfg = json.loads(self.account.read_text())
        year = re.search(r"\s((?:19|20)\d{2})(?: года)?$", title)
        if year:
            title = title[:year.start()]
        data = await self._request("GET", f"/Users/{cfg['user_id']}/Items", params={
            "SearchTerm": title, "Recursive": "true", "IncludeItemTypes": kind,
            "Fields": "UserData,OriginalTitle,ProductionYear", "Limit": 100,
        })
        items = data.get("Items", [])
        if not exact_only:
            items = await self._title_fallback(items, cfg["user_id"], title, kind)
        if year:
            items = [x for x in items if x.get("ProductionYear") == int(year[1])]
        exact = [x for x in items if normal(x["Name"]) == title or normal(x.get("OriginalTitle") or "") == title]
        return exact if exact_only else exact or items

    async def exact_playback_titles(self, title: str) -> list[dict]:
        """Resolve bare playback titles without using partial matches to select a domain."""
        items = await self._play_candidates(title, "Movie,Series", exact_only=True)
        if not items and (first := re.fullmatch(r"(?:первый|первую часть) (.+)", title)):
            items = await self._play_candidates(first[1], "Movie", exact_only=True)
        return [item for item in items if item.get("Type") in ("Movie", "Series") and item.get("Id")]

    async def _split_series(self, title, series, uid):
        """Recognize one show stored as separate Emby entries, one owner per season."""
        if not 2 <= len(series) <= 8:
            return None
        first = series[0]
        name = normal(first.get("Name") or "")
        original = normal(first.get("OriginalTitle") or "")
        year = first.get("ProductionYear")
        term = re.sub(r"\s(?:19|20)\d{2}(?: года)?$", "", normal(title))
        names = {term}
        if re.search(r"[а-я]{4,}[иыу]$", term):
            names.update({term[:-1] + "а", term[:-1] + "я"})
        if not name or not original or not year or not names.intersection({name, original}):
            return None
        if any(s.get("Type") != "Series" or not s.get("Id") or s.get("ProductionYear") != year
               or normal(s.get("Name") or "") != name or normal(s.get("OriginalTitle") or "") != original
               for s in series):
            return None
        if len({s["Id"] for s in series}) != len(series):
            return None
        owners, episodes = {}, []
        async with asyncio.timeout(self.SEASON_EPISODES_BUDGET):
            for part in series:
                data = await self._request("GET", f"/Shows/{part['Id']}/Episodes", params={
                    "UserId": uid, "IsMissing": "false", "IsVirtualUnaired": "false",
                    "IsPlaceHolder": "false", "EnableUserData": "false"})
                rows = data.get("Items") if isinstance(data, dict) else None
                if not isinstance(rows, list) or data.get("TotalRecordCount", len(rows)) != len(rows):
                    raise ValueError("Incomplete episode catalogue")
                seasons = set()
                for row in rows:
                    if not isinstance(row, dict):
                        raise ValueError("Invalid episode metadata")
                    if any(row.get(k) for k in ("IsVirtualItem", "IsMissing", "IsVirtualUnaired", "IsPlaceHolder")):
                        continue
                    season = row.get("ParentIndexNumber")
                    if (type(season) is not int or type(row.get("IndexNumber")) is not int
                            or row.get("Type", "Episode") != "Episode" or not row.get("Id")
                            or row.get("SeriesId", part["Id"]) != part["Id"]):
                        raise ValueError("Incomplete episode numbering")
                    episodes.append(row)
                    if season > 0:
                        seasons.add(season)
                if not seasons or seasons.intersection(owners):
                    return None
                owners.update(dict.fromkeys(seasons, part))
        return owners, episodes

    def _ask_season(self, name, uid, episode, options):
        self.last_choices = []
        self.last_series = {"Name": name, "UserId": uid, "SeasonOptions": options}
        numbers = ", ".join(map(str, sorted(options)))
        which = f"Серия {episode}" if episode > 0 else "Последняя серия"
        return f"{which} «{name}» есть в сезонах {numbers}. Какой сезон включить?"

    async def find(self, title: str, kind: str, selector: Command | None = None) -> dict | str:
        self.last_choices = []
        cfg = json.loads(self.account.read_text())
        candidates = await self._play_candidates(title, kind)
        if not candidates and kind in ("Movie", "Movie,Series"):
            if first := re.fullmatch(r"(?:первый|первую часть) (.+)", title):
                candidates = await self._play_candidates(first[1], "Movie", exact_only=True)
        if not candidates:
            return f"В твоей библиотеке не нашла «{title}»."
        if len(candidates) > 1 and selector and selector.action in ("episode", "season"):
            if parts := await self._split_series(title, candidates, cfg["user_id"]):
                owners, rows = parts
                season = max(owners) if selector.season == -1 else selector.season
                if not season:
                    options = {ep["ParentIndexNumber"]: owners[ep["ParentIndexNumber"]]["Id"]
                               for ep in rows if ep["ParentIndexNumber"] > 0
                               and (selector.episode == -1 or ep["IndexNumber"] == selector.episode)}
                    if len(options) > 1:
                        return self._ask_season(candidates[0]["Name"], cfg["user_id"], selector.episode, options)
                    season = next(iter(options), 0)
                return owners.get(season) or "Этой серии или сезона нет в библиотеке."
        if len(candidates) != 1:
            self.last_choices = [{k: x[k] for k in ("Id", "Name", "Type", "ProductionYear") if k in x} for x in candidates[:4]]
            choices = ", ".join(x["Name"] + (f" {x['ProductionYear']} года" if x.get("ProductionYear") else "")
                                for x in candidates[:4])
            return f"Нашла несколько вариантов: {choices}. Уточни полное название."
        if kind == "Series" or candidates[0].get("Type") == "Series":
            self.last_series = {**candidates[0], "Type": "Series", "UserId": cfg["user_id"]}
        return candidates[0]

    async def search(self, command: Command) -> str:
        """Поиск каталога только для чтения: ничего не включает и не меняет."""
        if command.season or command.episode:
            return await self._search_episode(command)
        title = command.title
        year = re.search(r"\s((?:19|20)\d{2})(?: года)?$", title)
        term = (title[:year.start()] if year else title).strip()
        if not term:
            return "Назови фильм или сериал, который поискать."
        self.last_choices = []
        cfg = json.loads(self.account.read_text())
        data = await self._request("GET", f"/Users/{cfg['user_id']}/Items", params={
            "SearchTerm": term, "Recursive": "true",
            "IncludeItemTypes": command.kind or "Movie,Series",
            "Fields": "ProductionYear", "Limit": 10,
        })
        items = data.get("Items", [])
        if year:
            items = [x for x in items if x.get("ProductionYear") == int(year.group(1))]
        items = items[:3]
        if len(items) == 1 and items[0].get("Type") == "Series":
            self.last_series = {**items[0], "UserId": cfg["user_id"]}
        self.last_choices = [{k: x[k] for k in ("Id", "Name", "Type", "ProductionYear") if k in x} for x in items]
        if not items:
            return (f"В Эмби ничего не нашлось по запросу «{term}». "
                    "Поиск идёт по названию, по сюжету не искала — назови точнее.")
        parts = []
        for i, x in enumerate(items, 1):
            year_label = f" ({x['ProductionYear']})" if x.get("ProductionYear") else ""
            kind = {"Movie": "фильм", "Series": "сериал", "Episode": "серия"}.get(x.get("Type"), "")
            parts.append(f"{i}) {x.get('Name') or 'без названия'}{year_label}" + (f", {kind}" if kind else ""))
        return "Нашла: " + "; ".join(parts) + ". Что включить — скажи номер или название?"

    SEASON_EPISODES_BUDGET = 6.0

    async def inspect_episode(self, command: Command) -> str:
        """Проверка каталога без смены сессии, включения или нового выбора."""
        try:
            async with asyncio.timeout(self.SEASON_EPISODES_BUDGET):
                return await self._search_episode(command, availability_only=True)
        except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError, TimeoutError):
            return "Не удалось проверить каталог Emby. Это не значит, что серии нет."

    @staticmethod
    def _numbered_season_episodes(name: str, season: int, rows: list[dict]) -> str:
        # Keep the season filter local as well: some servers may ignore query filters.
        available = [r for r in rows if r.get("Type", "Episode") == "Episode"
                     and not any(r.get(k) for k in ("IsVirtualItem", "IsMissing", "IsVirtualUnaired", "IsPlaceHolder"))]
        if any(type(r.get("ParentIndexNumber")) is not int for r in available):
            return f"Не удалось получить полный список: у некоторых записей «{name}» в Emby не указан сезон."
        actual = [r for r in available if r["ParentIndexNumber"] == season]
        if not actual:
            return f"В каталоге Emby не нашла доступных серий {season} сезона «{name}»."
        numbers = sorted({r["IndexNumber"] for r in actual if type(r.get("IndexNumber")) is int
                          and r["IndexNumber"] > 0})
        if not numbers:
            return f"В {season} сезоне «{name}» есть записи в Emby, но номера серий не указаны."
        ranges = []
        start = end = numbers[0]
        for num in numbers[1:]:
            if num == end + 1:
                end = num
                continue
            ranges.append(str(start) if start == end else f"{start}–{end}")
            start = end = num
        ranges.append(str(start) if start == end else f"{start}–{end}")
        listing = ", ".join(ranges[:12])
        if len(ranges) > 12:
            listing += " и другие"
        details = (" Есть записи без номера." if any(type(r.get("IndexNumber")) is not int
                   or r["IndexNumber"] <= 0 for r in actual) else "")
        return (f"{season} сезон «{name}» в каталоге Emby: {len(numbers)} "
                f"{_series_word(len(numbers))} с номером. Номера: {listing}." + details)

    async def _search_episode(self, command: Command, availability_only: bool = False) -> str:
        """Точная пара сезон/серия по локальному каталогу: только чтение, без запуска.

        Нумерация берётся из ParentIndexNumber/IndexNumber, а не из цифр в названии:
        внешняя нумерация дубляжа может не совпадать с каталогом Emby.
        """
        term = command.title
        year = re.search(r"\s((?:19|20)\d{2})(?: года)?$", term)
        if year:
            term = term[:year.start()].strip()
        season_list = availability_only and command.action == "seasons"
        episode_list = availability_only and command.action == "season_episodes"
        exact_lookup = availability_only and command.action == "find_readonly"
        catalogue_question = season_list or episode_list or exact_lookup
        require_complete = episode_list or exact_lookup
        split_rows = None
        if not term:
            return "Назови сериал, в котором искать серию."
        cfg = json.loads(self.account.read_text())
        uid = cfg["user_id"]
        if command.item_id:
            item = await self._request("GET", f"/Users/{uid}/Items/{command.item_id}",
                                       params={"Fields": "ProductionYear"})
            if item.get("Type") != "Series":
                return "Нужно уточнить сериал: выбранная запись больше не является сериалом."
            series = [item]
            name = item.get("Name") or term
        else:
            lookup_params = {
                "SearchTerm": term, "IncludeItemTypes": "Series",
                "Fields": "OriginalTitle,ProductionYear", "Recursive": "true", "Limit": 100,
            }
            data = await self._request("GET", f"/Users/{uid}/Items", params=lookup_params)
            if require_complete and not isinstance(data, dict):
                return "Не удалось получить полный список сериалов из Emby."
            items = data.get("Items", [])
            if require_complete and (not isinstance(data.get("Items"), list) or
                    type(data.get("TotalRecordCount")) is int and data["TotalRecordCount"] > len(items)):
                return "Не удалось получить полный список сериалов из Emby."
            if catalogue_question:
                # Только совпавшее название, включая обычную форму «Клиники» → «Клиника».
                names = {term}
                stem = term[:-1] if re.search(r"[а-я]{4,}[иыу]$", term) else ""
                if stem:
                    names.update({stem + "а", stem + "я"})
                seen = {}
                def collect(rows):
                    for row in rows:
                        if not isinstance(row, dict) or not row.get("Id") or row.get("Type") != "Series":
                            continue
                        if year and row.get("ProductionYear") != int(year[1]):
                            continue
                        if any(normal(row.get(k) or "") in names for k in ("Name", "OriginalTitle")):
                            seen[row["Id"]] = row
                collect(items)
                if not seen and stem:
                    fallback = await self._request("GET", f"/Users/{uid}/Items", params={
                        "SearchTerm": stem, "Recursive": "true", "IncludeItemTypes": "Series",
                        "Fields": "OriginalTitle,ProductionYear", "Limit": 100,
                    })
                    if require_complete and not isinstance(fallback, dict):
                        return "Не удалось получить полный список сериалов из Emby."
                    fallback_items = fallback.get("Items", [])
                    if require_complete and (not isinstance(fallback.get("Items"), list) or
                            type(fallback.get("TotalRecordCount")) is int
                            and fallback["TotalRecordCount"] > len(fallback_items)):
                        return "Не удалось получить полный список сериалов из Emby."
                    collect(fallback_items)
                items = list(seen.values())
            else:
                items = await self._title_fallback(items, uid, term, "Series")
            if year:
                items = [x for x in items if x.get("ProductionYear") == int(year.group(1))]
            exact = [x for x in items if normal(x.get("Name", "")) == term or normal(x.get("OriginalTitle") or "") == term]
            series = exact or items
            if not series:
                return f"В Эмби не нашлось сериала «{term}» — проверь название."
            name = series[0].get("Name") or term
            if len(series) > 1 and (parts := await self._split_series(term, series, uid)):
                owners, split_rows = parts
                requested = max(owners) if command.season == -1 else command.season
                series = [owners[requested]] if requested in owners else []
            elif len(series) > 1:
                if len({normal(x.get("Name", "")) for x in series}) > 1:
                    listed = ", ".join(sorted({x.get("Name") or "без названия" for x in series})[:3])
                    return f"Нашла несколько сериалов: {listed}. Уточни полное название."
                years = sorted({x.get("ProductionYear") for x in series if x.get("ProductionYear")})
                if years:
                    return (f"Есть несколько сериалов «{name}»: {', '.join(str(y) for y in years)}. "
                            f"Уточни год — повтори запрос с годом, например «{name} {years[0]}».")
                return f"Есть несколько сериалов «{name}». Уточни полное название."
        if not availability_only and series:
            self.last_series = {**series[0], "Type": "Series", "UserId": uid}
        params = {"UserId": uid, "IsMissing": "false", "IsVirtualUnaired": "false"}
        if episode_list or exact_lookup:
            params.update(Season=command.season, IsPlaceHolder="false")
        catalog = ({"Items": split_rows} if split_rows is not None else
                   await self._request("GET", f"/Shows/{series[0]['Id']}/Episodes", params=params))
        if require_complete and not isinstance(catalog, dict):
            return f"Не удалось получить полный список серий {command.season} сезона «{name}» из Emby."
        rows = catalog.get("Items", [])
        if exact_lookup and (not isinstance(catalog.get("Items"), list)
                or type(catalog.get("TotalRecordCount")) is int and catalog["TotalRecordCount"] > len(rows)
                or any(not isinstance(x, dict) for x in rows)):
            return f"Не удалось проверить полный каталог Emby для «{name}»."
        if episode_list:
            if (not isinstance(catalog.get("Items"), list)
                    or type(catalog.get("TotalRecordCount")) is int and catalog["TotalRecordCount"] > len(rows)
                    or any(not isinstance(x, dict) for x in rows)):
                return f"Не удалось получить полный список серий {command.season} сезона «{name}» из Emby."
            return self._numbered_season_episodes(name, command.season, rows)
        if season_list and (type(catalog.get("TotalRecordCount")) is int and catalog["TotalRecordCount"] > len(rows)):
            return f"Не удалось получить полный список сезонов «{name}» из Emby."
        episodes = [x for x in rows if isinstance(x, dict)
                    and not any(x.get(k) for k in ("IsVirtualItem", "IsMissing", "IsVirtualUnaired"))]
        if exact_lookup:
            episodes = [x for x in episodes if not x.get("IsPlaceHolder")
                        and x.get("Type", "Episode") == "Episode"
                        and type(x.get("ParentIndexNumber")) is int and type(x.get("IndexNumber")) is int]
        if season_list:
            indices = {ep.get("ParentIndexNumber") for ep in episodes
                       if type(ep.get("ParentIndexNumber")) is int}
            numbered = sorted(i for i in indices if i > 0)
            specials = " Есть спецвыпуски." if 0 in indices else ""
            if not numbered:
                return f"В каталоге Emby у «{name}» не нашла доступных нумерованных сезонов." + specials
            numbers = ", ".join(str(i) for i in numbered[:12])
            if len(numbered) > 12:
                numbers += " и другие"
            return f"Сезоны «{name}» в каталоге Emby (всего {len(numbered)}): {numbers}." + specials
        season, episode = command.season, command.episode
        if not episodes:
            return f"В «{name}» такой записи в каталоге нет: доступные серии не найдены."
        if season == -1:
            season = max((x.get("ParentIndexNumber", 0) for x in episodes), default=0)
        if episode == -1:
            available = [x for x in episodes if not season or x.get("ParentIndexNumber") == season]
            if not season and len({x.get("ParentIndexNumber") for x in available}) > 1:
                return "В каком сезоне искать последнюю серию?"
            episode = max((x.get("IndexNumber", 0) for x in available), default=0)
        if season and episode:
            chosen = [x for x in episodes
                      if x.get("ParentIndexNumber") == season and x.get("IndexNumber") == episode]
            if not chosen:
                return (f"Не нашла в «{name}» {episode} серию {season} сезона — "
                        "такой записи в каталоге нет.")
        elif episode:
            chosen = [x for x in episodes if x.get("IndexNumber") == episode]
            seasons = sorted({x.get("ParentIndexNumber") for x in chosen if x.get("ParentIndexNumber") is not None})
            if not chosen:
                return f"Не нашла в «{name}» {episode} серию — такой записи в каталоге нет."
            if len(seasons) > 1:
                return (f"Серия {episode} есть в нескольких сезонах: {', '.join(str(s) for s in seasons)}. "
                        "Уточни сезон — повтори запрос с номером сезона.")
        elif season:
            count = sum(1 for x in episodes if x.get("ParentIndexNumber") == season)
            if not count:
                return f"В каталоге «{name}» нет {season} сезона."
            return (f"В {season} сезоне «{name}» {count} {_series_word(count)}. "
                    "Скажи номер. Какую серию найти?")
        if len(chosen) > 1:
            if exact_lookup:
                return f"В каталоге Emby есть {episode} серия {season} сезона «{name}», в нескольких вариантах."
            return "Нашла несколько записей этой серии. Уточни вариант в Emby."
        ep = chosen[0]
        if availability_only:
            return f"В каталоге Emby есть {ep.get('IndexNumber')} серия {ep.get('ParentIndexNumber')} сезона «{name}»."
        self.last_choices = [{k: ep[k] for k in ("Id", "Name", "Type", "ParentIndexNumber", "IndexNumber") if k in ep}]
        return (f"Нашла: {ep.get('Name') or 'без названия'} ({ep.get('ParentIndexNumber')} сезон, "
                f"{ep.get('IndexNumber')} серия) в сериале «{name}». Что включить — скажи номер или название?")

    async def _media_streams(self, item, state=None):
        state = state or {}
        stream_source = state.get("MediaSource") or {}
        if stream_source.get("MediaStreams"):
            return stream_source["MediaStreams"]
        source_id = state.get("MediaSourceId")
        if not source_id and item.get("MediaStreams"):
            return item["MediaStreams"]
        full = await self._full_item(item)
        if source_id:
            source = next((entry for entry in full.get("MediaSources") or [] if entry.get("Id") == source_id), None)
            if source:
                return source.get("MediaStreams") or []
            if full.get("MediaSources"):
                return []
        return full.get("MediaStreams") or []

    async def _preferred_audio_index(self, item, title, state=None):
        streams = await self._media_streams(item, state)
        matches = _named_audio([stream for stream in streams if stream.get("Type") == "Audio"], title)
        return matches[0].get("Index") if len(matches) == 1 else None

    async def _apply_preferred_audio(self, session, item_id, title, deadline=None):
        """Apply after playback only if this exact episode is still playing."""
        try:
            index = await self._within_budget(self._preferred_audio_index(session["NowPlayingItem"], title,
                                                                          session.get("PlayState")), deadline)
            if index is None:
                return False
            live = await self.session(deadline=deadline)
            if (live.get("Id") != session.get("Id") or live.get("UserId") != session.get("UserId")
                    or (live.get("NowPlayingItem") or {}).get("Id") != item_id):
                return False
            if (live.get("PlayState") or {}).get("AudioStreamIndex") == index:
                return True
            if "SetAudioStreamIndex" not in live.get("SupportedCommands", []):
                return False
            await self._within_budget(self._request("POST", f"/Sessions/{live['Id']}/Command", body={
                "Name": "SetAudioStreamIndex", "Arguments": {"Index": str(index)},
            }), deadline)
            return await self._confirm(lambda current: current.get("Id") == live["Id"]
                and current.get("UserId") == live.get("UserId")
                and (current.get("NowPlayingItem") or {}).get("Id") == item_id
                and (current.get("PlayState") or {}).get("AudioStreamIndex") == index,
                deadline=deadline)
        except (RuntimeError, OSError, ValueError, httpx.HTTPError):
            log.info("Emby preferred audio could not be confirmed")
            return False

    def audio_poll_due(self):
        return self.audio_queue is not None and time.monotonic() >= self._next_audio_poll

    async def poll_audio_queue(self):
        if not self.audio_poll_due() or self._command_lock.locked():
            return
        self._next_audio_poll = time.monotonic() + 3
        async with self._command_lock:
            queue = self.audio_queue
            if queue is None:
                return
            if time.monotonic() - queue.seen_at > 300:
                self.audio_queue = None
                return
            try:
                session = await self.session()
            except (RuntimeError, OSError, ValueError, httpx.HTTPError):
                return
            item = session.get("NowPlayingItem") or {}
            item_id = item.get("Id")
            if session["Id"] != queue.session_id or session.get("UserId") != queue.profile_id:
                self.audio_queue = None
            elif item_id and item_id not in queue.items:
                self.audio_queue = None
            elif item_id and time.time() - self._activity(session) < 60:
                queue.seen_at = time.monotonic()
                if item_id != queue.current_id and not (session.get("PlayState") or {}).get("IsPaused"):
                    queue.current_id = item_id
                    await self._apply_preferred_audio(session, item_id, queue.title)

    async def _prepare_playback(self, on_wait):
        """Keep one cancellable launch. Only a spoken progress update buys extra time."""
        started = time.monotonic()
        deadline = started + PLAY_BUDGET_S
        if on_wait is None:
            return await self.session(wake=True, deadline=deadline), deadline

        limit = started + PLAY_VOICE_LIMIT_S
        opening = asyncio.create_task(self.session(wake=True, deadline=limit))
        try:
            done, _ = await asyncio.wait({opening}, timeout=min(PLAY_PROGRESS_S, PLAY_BUDGET_S))
            if not done:
                await self._within_budget(on_wait(), deadline)
                deadline = limit
            return await self._within_budget(opening, deadline), deadline
        finally:
            if not opening.done():
                opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)

    async def play(self, command: Command, *, on_wait=None) -> str:
        if command.item_id:
            cfg = json.loads(self.account.read_text())
            item = await self._request("GET", f"/Users/{cfg['user_id']}/Items/{command.item_id}",
                                       params={"Fields": "UserData"})
        elif command.action in ("episode", "season") and not command.title:
            current = (await self.session()).get("NowPlayingItem") or {}
            if not current.get("SeriesId"):
                return "Назови сериал для выбора серии."
            item = {"Id": current["SeriesId"], "Name": current.get("SeriesName", "Сериал")}
        else:
            if command.action in ("episode", "season"):
                try:
                    item = await self.find(command.title, command.kind, command)
                except (ValueError, httpx.HTTPError, asyncio.TimeoutError):
                    return "Не удалось проверить сезоны и серии в Emby. Попробуй ещё раз."
            else:
                item = await self.find(command.title, command.kind)
        if isinstance(item, str):
            return item
        cfg = json.loads(self.account.read_text())
        uid = cfg["user_id"]
        if command.item_id and command.action in ("episode", "season") and (
                item.get("Type") != "Series" or item.get("Id") != command.item_id):
            return "Запись сериала изменилась. Повтори название, сезон и серию."
        if command.kind == "Series" or item.get("Type") == "Series":
            self.last_series = {**item, "Type": "Series", "UserId": uid}
        elif item.get("Type") == "Episode" and item.get("SeriesId") and item.get("SeriesName"):
            self.last_series = {"Id": item["SeriesId"], "Name": item["SeriesName"],
                                "Type": "Series", "UserId": uid}
        if command.kind == "Series" or item.get("Type") == "Series":
            data = await self._request("GET", "/Shows/NextUp", params={"UserId": uid, "SeriesId": item["Id"], "Limit": 1})
            episodes = (await self._request("GET", f"/Shows/{item['Id']}/Episodes", params={
                "UserId": uid, "Fields": "UserData", "IsMissing": "false", "IsVirtualUnaired": "false",
            })).get("Items", [])
            episodes = sorted((x for x in episodes if x.get("Id") and x.get("ParentIndexNumber", 0) > 0
                               and not any(x.get(k) for k in ("IsVirtualItem", "IsMissing", "IsVirtualUnaired", "IsPlaceHolder"))),
                              key=lambda x: (x.get("ParentIndexNumber", 0), x.get("IndexNumber", 0)))
            next_up = data.get("Items", [])
            if command.action in ("episode", "season"):
                season = command.season
                if not season and not command.title and not command.item_id:
                    season = current.get("ParentIndexNumber", 1)
                if season == -1:
                    season = max((x.get("ParentIndexNumber", 0) for x in episodes), default=0)
                if not season:
                    seasons = {x.get("ParentIndexNumber") for x in episodes
                               if command.episode == -1 or x.get("IndexNumber") == command.episode}
                    if len(seasons) > 1:
                        return self._ask_season(item["Name"], uid, command.episode, dict.fromkeys(seasons, item["Id"]))
                    season = next(iter(seasons), 0)
                chosen = [x for x in episodes if x.get("ParentIndexNumber") == season]
                number = max((x.get("IndexNumber", 0) for x in chosen), default=0) if command.episode == -1 else command.episode
                if command.action == "episode" and sum(x.get("IndexNumber") == number for x in chosen) > 1:
                    return "Нашла несколько записей этой серии. Уточни вариант в Emby."
                first = (next((x for x in chosen if x.get("IndexNumber") == number), None)
                         if command.action == "episode" else
                         next((x for x in chosen if not x.get("UserData", {}).get("Played")), chosen[0] if chosen else None))
                if not first:
                    return "Этой серии нет в библиотеке."
            else:
                next_id = next_up[0]["Id"] if next_up else None
                first = next((x for x in episodes if x["Id"] == next_id and not x.get("UserData", {}).get("Played")), None)
                first = first or next((x for x in episodes if not x.get("UserData", {}).get("Played")), None)
            if not first:
                return f"Все доступные серии «{item['Name']}» уже просмотрены."
            # Очередь содержит только непросмотренные серии начиная с NextUp.
            start = next((i for i, x in enumerate(episodes) if x["Id"] == first["Id"]), 0)
            queue = [first] + [x for x in episodes[start:] if x["Id"] != first["Id"] and
                               (command.action in ("episode", "season") or not x.get("UserData", {}).get("Played"))]
            label = f"{item['Name']}, сезон {first.get('ParentIndexNumber', 1)}, серия {first.get('IndexNumber', 1)}"
        else:
            first, queue, label = item, [item], item["Name"]
        offset = 0 if command.from_start else int(first.get("UserData", {}).get("PlaybackPositionTicks", 0))
        series_id = self.last_series.get("Id") if self.last_series else None
        audio_title = SERIES_AUDIO_DEFAULTS.get(series_id)
        audio_index = None
        if audio_title:
            try:
                audio_index = await self._preferred_audio_index(first, audio_title)
            except (OSError, ValueError, httpx.HTTPError):
                log.info("Emby preferred audio metadata unavailable")
        # Preparation, PlayNow and confirmation share the same absolute deadline.
        try:
            session, deadline = await self._prepare_playback(on_wait)
        except (RuntimeError, OSError, ValueError, httpx.HTTPError, asyncio.TimeoutError, WebSocketException) as exc:
            log.warning("Emby playback session unavailable after catalogue selection: %s", type(exc).__name__)
            return (f"Нашла: {label}. Emby на телевизоре не готов к управлению. "
                    f"Открой Emby на телевизоре вручную и повтори. Воспроизведение не подтверждено.")
        current = session.get("NowPlayingItem") or {}
        if current.get("Id") == first["Id"]:
            sid = session["Id"]
            exhausted = False
            if command.from_start:
                try:
                    await self._within_budget(self._request("POST", f"/Sessions/{sid}/Playing/Seek",
                                                             body={"Command": "Seek", "SeekPositionTicks": 0}), deadline)
                except asyncio.TimeoutError:
                    exhausted = True  # дедлайн исчерпан — команду не отправляли
            if session.get("PlayState", {}).get("IsPaused") and not exhausted:
                try:
                    await self._within_budget(self._request("POST", f"/Sessions/{sid}/Playing/Unpause",
                                                             body={"Command": "Unpause"}), deadline)
                except asyncio.TimeoutError:
                    exhausted = True
            if not exhausted and await self._confirm(lambda s: s.get("NowPlayingItem", {}).get("Id") == first["Id"]
                                   and not s.get("PlayState", {}).get("IsPaused")
                                   and (not command.from_start or self._position(s) < 5 * TICKS),
                                   deadline=deadline):
                answer = f"Продолжаю: {label}." if not command.from_start else f"Включаю сначала: {label}."
                if audio_title and (session.get("PlayState") or {}).get("AudioStreamIndex") != audio_index:
                    if not await self._apply_preferred_audio(session, first["Id"], audio_title, deadline=deadline):
                        answer += f" Телевизор не подтвердил озвучку {audio_title}."
                return answer
            return "Телевизор пока не подтвердил воспроизведение."
        play_request = {"ItemIds": [x["Id"] for x in queue], "PlayCommand": "PlayNow", "StartPositionTicks": offset}
        if audio_index is not None:
            play_request["AudioStreamIndex"] = audio_index
        if deadline - time.monotonic() <= 0:
            # Бюджет исчерпался до отправки: запрос не отправлен — понятная подсказка.
            return (f"Нашла: {label}. Телевизор не успел подготовиться к запуску — "
                    f"ничего не отправлял. Открой Emby на телевизоре вручную и повтори.")
        issued = time.time()
        self.audio_queue = None
        try:
            await self._within_budget(self._request("POST", f"/Sessions/{session['Id']}/Playing",
                                                    body=play_request), deadline)
        except (asyncio.TimeoutError, httpx.HTTPError):
            # PlayNow мог уйти, но результат неизвестен: не обещаем тишины, без дублей.
            log.warning("Emby PlayNow: ответ потерян, состояние запуска неизвестно")
            return "Команда могла быть отправлена, но запуск не подтверждён: проверь экран телевизора."
        for _ in range(24):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(.5, left))
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                actual = self.select_session(await self._within_budget(self._request("GET", "/Sessions"), deadline)) or {}
            except (asyncio.TimeoutError, httpx.HTTPError):
                break  # подтверждение недоступно — запуск остаётся неподтверждённым
            if (actual.get("Id") == session["Id"]
                    and actual.get("UserId") == session.get("UserId")
                    and actual.get("NowPlayingItem", {}).get("Id") == first["Id"]
                    and not actual.get("PlayState", {}).get("IsPaused")
                    and self._activity(actual) >= issued - .25
                    and abs(self._position(actual) - offset) <= (time.time() - issued + 5) * TICKS):
                suffix = ""
                if audio_title:
                    if len(queue) > 1:
                        self.audio_queue = AudioQueue(session["Id"], session["UserId"],
                            frozenset(play_request["ItemIds"]), audio_title, first["Id"], time.monotonic())
                    actual_state = actual.get("PlayState") or {}
                    if audio_index is None or actual_state.get("AudioStreamIndex") != audio_index:
                        confirmed = await self._apply_preferred_audio(actual, first["Id"], audio_title, deadline=deadline)
                        if not confirmed:
                            suffix = (f" Дорожку {audio_title} для этой серии не нашла." if audio_index is None
                                      else f" Телевизор не подтвердил озвучку {audio_title}.")
                return f"{'Продолжаю' if offset else 'Включаю'}: {label}." + suffix
        return "Команда отправлена, но телевизор пока не подтвердил воспроизведение — проверь экран телевизора."

    @staticmethod
    def _activity(session: dict) -> float:
        try:
            return datetime.fromisoformat(session["LastActivityDate"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, TypeError):
            return 0

    @classmethod
    def _position(cls, session: dict) -> int:
        state = session.get("PlayState") or {}
        position = int(state.get("PositionTicks", 0))
        activity = cls._activity(session)
        if activity and not state.get("IsPaused"):
            # PositionTicks — последняя отчётная позиция, а не часы плеера.
            elapsed = min(15, max(0, time.time() - activity))
            position += int(elapsed * float(state.get("PlaybackRate", 1)) * TICKS)
        return position

    async def _confirm(self, predicate, timeout: float = 4, deadline: float | None = None) -> bool:
        end = time.monotonic() + timeout
        if deadline is not None:
            end = min(end, deadline)
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return False
            try:
                actual = self.select_session(await self._within_budget(self._request("GET", "/Sessions"), end)) or {}
            except (asyncio.TimeoutError, httpx.HTTPError):
                return False
            if predicate(actual):
                return True
            await asyncio.sleep(min(.25, max(0.0, end - time.monotonic())))

    async def _full_item(self, item: dict) -> dict:
        if not item.get("Id"):
            raise RuntimeError("Сейчас на телевизоре ничего не играет.")
        uid = json.loads(self.account.read_text())["user_id"]
        return await self._request("GET", f"/Users/{uid}/Items/{item['Id']}", params={"Fields": "MediaStreams,MediaSources,Chapters"})

    async def execute(self, command: Command, device: str, *, on_wait=None) -> str:
        async with self._command_lock:
            self.last_choices = []
            self.last_series = None
            self.last_track_item = None
            return await self._execute(command, device, on_wait=on_wait)

    async def _execute(self, command: Command, device: str, *, on_wait=None) -> str:
        try:
            from .torrmon import shared
            if answer := await shared(command.action, getattr(self, 'account', None)):
                return answer
            if command.action in ("play", "episode", "season"):
                result = (await self.play(command) if on_wait is None
                          else await self.play(command, on_wait=on_wait))
                if result.startswith(("Включаю:", "Включаю сначала:", "Продолжаю:")):
                    self.target(device, True)
                return result
            if command.action == "on":
                try:
                    await self.session(wake=True, deadline=time.monotonic() + PLAY_VOICE_LIMIT_S)
                except (RuntimeError, TimeoutError) as exc:
                    try:
                        state = await self.tv.power_state()
                    except Exception:
                        state = None
                    if state == "on":
                        return f"Телевизор включён, но Emby не открылся: {str(exc) or 'превышено время ожидания'}"
                    return f"Emby не открылся: {str(exc) or 'превышено время ожидания'}"
                self.target(device, True)
                return "Телевизор включён. Emby открыт."
            if command.action == "off":
                if await self.tv.power_off() is False:
                    return "Телевизор сейчас не отвечает по сети. Возможно, он уже выключен."
                self.target(device, False)
                return "Выключаю телевизор."
            if command.action == "restart":
                await self.tv.restart_emby()
                self.target(device, True)
                return "Перезапускаю Emby на телевизоре."
            if command.action == "input":
                return ("Переключать вход телевизора я пока не умею — извини. "
                        "Могу включить, выключить или изменить громкость.")
            if command.action == "help":
                return "Могу включить фильм или сериал, продолжить просмотр, выбрать серию и сезон, перемотать вперёд или назад, переключить озвучку и субтитры, изменить громкость и скорость."
            if command.action == "clarify":
                return "Уточни команду для телевизора: включить фильм, пауза, продолжить, остановить или перемотать на нужное время."
            if command.action in ("volume", "volume_get", "louder", "quieter", "mute", "unmute"):
                actual = await self.tv.sound(command.action, command.value)
                self.target(device, True)
                if command.action in ("mute", "unmute"):
                    return "Звук выключен." if actual else "Звук включён."
                return f"Громкость телевизора {actual}."
            if command.action == "find":
                return await self.search(command)
            # A request about the film on screen must not turn on the TV
            # or silently select the last title from viewing history.
            current = command.kind == "current"
            session = await self.session(wake=command.action == "resume" and not current, deadline=time.monotonic() + PLAY_VOICE_LIMIT_S)
            sid = session["Id"]
            state = session.get("PlayState") or {}
            item = session.get("NowPlayingItem") or {}
            if current and not item:
                return "Сейчас на телевизоре ничего не играет."
            if current and item.get("Type") in ("Audio", "AudioBook"):
                return "Сейчас фильм не идёт."
            if command.action == "resume" and not item:
                cfg = json.loads(self.account.read_text())
                recent = (await self._request("GET", f"/Users/{cfg['user_id']}/Items/Resume", params={
                    "IncludeItemTypes": "Movie,Episode", "Limit": 1,
                })).get("Items", [])
                if not recent:
                    return "Нет незаконченного просмотра. Назови фильм или сериал."
                last = recent[0]
                is_episode = last.get("Type") == "Episode"
                title = last.get("SeriesName") if is_episode else last.get("Name")
                if not title:
                    return "Назови фильм или сериал, который нужно продолжить."
                return await self._execute(Command("play", normal(title), "Series" if is_episode else "Movie"), device)
            if command.action == "what":
                label = item.get("Name", "ничего")
                if item.get("SeriesName"):
                    label = f"{item['SeriesName']}, сезон {item.get('ParentIndexNumber', 1)}, серия {item.get('IndexNumber', 1)}"
                if current and state.get("IsPaused"):
                    return "На паузе «" + label + "»."
                return "Сейчас идёт: " + label + "."
            if current and command.action == "duration":
                duration = int(item.get("RunTimeTicks") or 0)
                if duration <= 0:
                    return "Длительность фильма пока неизвестна."
                return "Фильм длится " + say_duration(duration / TICKS, accusative=True) + "."
            if current and command.action == "rate":
                speed = float(state.get("PlaybackRate", 1) or 0)
                if not 0 < speed <= 16:
                    return "Не удалось определить скорость просмотра."
                if speed == 1:
                    return "Фильм идёт на обычной скорости."
                return "Скорость фильма " + f"{speed:g}".replace(".", ",") + " от обычной."
            if command.action in ("position", "remaining") and current:
                if state.get("PositionTicks") is None:
                    return "Телевизор не сообщил текущую позицию."
                position = max(0, self._position(session))
                if command.action == "position":
                    if not position:
                        return "Фильм в самом начале."
                    return "От начала фильма прошло " + say_duration(position / TICKS) + "."
                duration = int(item.get("RunTimeTicks") or 0)
                if duration <= 0:
                    return "Длительность фильма пока неизвестна."
                speed = float(state.get("PlaybackRate") or 1)
                if not 0 < speed <= 16:
                    return "Не удалось определить скорость просмотра."
                if position >= duration:
                    return "Фильм уже закончился."
                prefix = "Фильм на паузе. " if state.get("IsPaused") else ""
                return prefix + "До конца просмотра примерно " + say_duration((duration - position) / TICKS / speed) + "."
            if command.action == "remaining":
                minutes = max(0, round((int(item.get("RunTimeTicks", 0)) - self._position(session)) / TICKS / 60))
                return f"До конца примерно {minutes} минут." if item else "Сейчас ничего не играет."
            simple = {"pause": "Pause", "resume": "Unpause", "stop": "Stop", "next": "NextTrack", "prev": "PreviousTrack"}
            if command.action in simple:
                if not item:
                    if command.action == "stop":
                        return "Просмотр уже остановлен."
                    return "Сейчас на телевизоре ничего не играет. Назови фильм или сериал."
                boundary = (int(session.get("PlaylistIndex", 0)) == 0 if command.action == "prev" else
                            int(session.get("PlaylistIndex", 0)) >= int(session.get("PlaylistLength", 0)) - 1)
                if command.action in ("next", "prev") and boundary:
                    if not item.get("SeriesId"):
                        return "В очереди нет другой серии. Назови сериал или номер серии."
                    uid = json.loads(self.account.read_text())["user_id"]
                    episodes = (await self._request("GET", f"/Shows/{item['SeriesId']}/Episodes", params={"UserId": uid, "IsMissing": "false"})).get("Items", [])
                    episodes = sorted((x for x in episodes if x.get("ParentIndexNumber", 0) > 0 and not any(x.get(k) for k in ("IsVirtualItem", "IsMissing", "IsVirtualUnaired"))),
                                      key=lambda x: (x.get("ParentIndexNumber", 0), x.get("IndexNumber", 0)))
                    current_index = next((i for i, x in enumerate(episodes) if x["Id"] == item["Id"]), None)
                    target = (current_index + (1 if command.action == "next" else -1)) if current_index is not None else -1
                    if not 0 <= target < len(episodes):
                        return "Другой серии в этом направлении нет."
                    episode = episodes[target]
                    return await self._execute(Command("episode", kind="Series", season=episode["ParentIndexNumber"],
                                                       episode=episode["IndexNumber"], from_start=True), device)
                if current and not item.get("Id"):
                    return "Не удалось определить текущее видео."
                if current and command.action in ("pause", "resume"):
                    if state.get("IsPaused") is (command.action == "pause"):
                        return "Фильм уже на паузе." if command.action == "pause" else "Фильм уже идёт."
                name = simple[command.action]
                await self._request("POST", f"/Sessions/{sid}/Playing/{name}", body={"Command": name})
                predicates = {
                    "pause": lambda s: bool(s.get("PlayState", {}).get("IsPaused")),
                    "resume": lambda s: bool(s.get("NowPlayingItem")) and not s.get("PlayState", {}).get("IsPaused"),
                    "stop": lambda s: not s.get("NowPlayingItem"),
                    "next": lambda s: s.get("NowPlayingItem", {}).get("Id") not in (None, item.get("Id")),
                    "prev": lambda s: s.get("NowPlayingItem", {}).get("Id") not in (None, item.get("Id")),
                }
                def confirmed(actual):
                    if current:
                        if not actual or actual.get("Id") != sid or actual.get("UserId") != session.get("UserId"):
                            return False
                        if command.action != "stop":
                            if (actual.get("NowPlayingItem") or {}).get("Id") != item.get("Id"):
                                return False
                            return (actual.get("PlayState") or {}).get("IsPaused") is (command.action == "pause")
                    return predicates[command.action](actual)
                if not await self._confirm(confirmed, timeout=10 if command.action in ("next", "prev") else 4):
                    return "Телевизор пока не подтвердил команду. Попробуй ещё раз."
            elif command.action in ("seek", "seek_absolute", "start", "middle", "chapter_next", "chapter_prev", "intro"):
                if not state.get("CanSeek"):
                    return "Сейчас перемотка недоступна."
                if current and not item.get("Id"):
                    return "Не удалось определить текущее видео."
                if current and command.action == "seek" and state.get("PositionTicks") is None:
                    return "Телевизор не сообщил текущую позицию."
                position = max(0, self._position(session) + int(command.value * TICKS)) if command.action == "seek" else int(command.value * TICKS)
                if command.action in ("chapter_next", "chapter_prev", "intro"):
                    full = await self._request("GET", f"/Users/{json.loads(self.account.read_text())['user_id']}/Items/{item['Id']}", params={"Fields": "Chapters"})
                    chapters = full.get("Chapters") or []
                    now = self._position(session)
                    if command.action == "intro":
                        positions = [int(x["StartPositionTicks"]) for x in chapters if x.get("MarkerType") == "IntroEnd" and int(x["StartPositionTicks"]) > now]
                    else:
                        positions = [int(x["StartPositionTicks"]) for x in chapters if
                                     (int(x["StartPositionTicks"]) > now + TICKS if command.action == "chapter_next" else int(x["StartPositionTicks"]) < now - 3 * TICKS)]
                    if not positions:
                        return "В этом видео нет подходящей метки главы или заставки."
                    position = max(positions) if command.action == "chapter_prev" else min(positions)
                duration = item.get("RunTimeTicks")
                if command.action == "middle":
                    if int(duration or 0) <= 0:
                        return "Длительность фильма пока неизвестна."
                    position = int(duration) // 2
                if current and command.action == "seek" and duration and position >= int(duration):
                    return "Это уже за пределами фильма. Перемотку не выполняю."
                if duration:
                    position = min(position, max(0, int(duration) - TICKS))
                await self._request("POST", f"/Sessions/{sid}/Playing/Seek", body={"Command": "Seek", "SeekPositionTicks": position})
                issued = time.monotonic()

                def reached(actual):
                    if current and (not actual or actual.get("Id") != sid or actual.get("UserId") != session.get("UserId")
                                    or (actual.get("NowPlayingItem") or {}).get("Id") != item.get("Id")
                                    or (actual.get("PlayState") or {}).get("PositionTicks") is None):
                        return False
                    return abs(self._position(actual) - position) < (time.monotonic() - issued + 3) * TICKS

                if not await self._confirm(reached):
                    return "Телевизор пока не подтвердил перемотку. Попробуй ещё раз."
            elif command.action in ("favorite", "unfavorite", "watched", "unwatched"):
                if not item:
                    return "Сначала включи фильм или серию."
                uid = json.loads(self.account.read_text())["user_id"]
                favorite = command.action in ("favorite", "unfavorite")
                enabled = command.action in ("favorite", "watched")
                collection = "FavoriteItems" if favorite else "PlayedItems"
                result = await self._request("POST" if enabled else "DELETE", f"/Users/{uid}/{collection}/{item['Id']}")
                if result.get("IsFavorite" if favorite else "Played") != enabled:
                    return "Emby не подтвердил изменение."
                return {"favorite": "Добавила в избранное.", "unfavorite": "Убрала из избранного.",
                        "watched": "Отметила просмотренным.", "unwatched": "Отметила непросмотренным."}[command.action]
            else:
                general = {"home": "GoHome", "back": "Back", "search": "GoToSearch", "select": "Select", "speed": "SetPlaybackRate",
                           "up": "MoveUp", "down": "MoveDown", "left": "MoveLeft", "right": "MoveRight", "settings": "GoToSettings"}
                arguments = {}
                check = None
                if command.action == "speed":
                    if not .25 <= command.value <= 2:
                        return "Скорость можно выбрать от четверти до двух."
                    arguments = {"PlaybackRate": str(command.value)}
                    check = lambda s: abs(float(s.get("PlayState", {}).get("PlaybackRate", 1)) - command.value) < .01
                if command.action in ("audio", "audio_name", "sub_on", "sub_eng", "sub_off", "audio_index", "subtitle_index", "audio_list", "sub_list"):
                    if not item.get("Id"):
                        return "Сейчас на телевизоре ничего не играет."
                    streams = await self._media_streams(item, state)
                    kind = "Audio" if command.action.startswith("audio") else "Subtitle"
                    available = sorted((x for x in streams if x.get("Type") == kind), key=lambda x: x.get("Index", 0))
                    if command.item_id and command.item_id != item["Id"]:
                        return "Видео сменилось. Спроси ещё раз, какие дорожки есть."
                    if command.action in ("audio_list", "sub_list"):
                        if not available:
                            return "В этом видео нет доступных дорожек."
                        self.last_track_item = item["Id"]
                        heading = "Доступны озвучки." if kind == "Audio" else "Доступны субтитры."
                        labels = [f"{ordinal} дорожка. {_spoken_track_name(stream)}."
                                  for ordinal, stream in zip(TRACK_ORDINALS, available)]
                        if len(available) > len(TRACK_ORDINALS):
                            labels.append(f"Перечислила первые восемь из {len(available)}.")
                        question = "Какую дорожку включить? Скажи номер."
                        return "\n".join([heading, *labels, question])
                    language = command.title or ("eng" if command.action == "sub_eng" else "rus")
                    language_codes = {"rus": ("rus", "ru"), "eng": ("eng", "en")}.get(language, (language,))
                    choices = [x for x in available if str(x.get("Language", "")).lower() in language_codes]
                    if command.action == "audio_name":
                        choices = _named_audio(available, command.title)
                        if len(choices) > 1:
                            return "Есть несколько дорожек с таким названием. Скажи номер нужной озвучки."
                    elif command.action in ("audio_index", "subtitle_index"):
                        choices = available[int(command.value) - 1:int(command.value)] if command.value >= 1 else []
                    elif command.action == "sub_on" and not command.title and not choices:
                        choices = available
                    if not choices and command.action != "sub_off":
                        return "В этом видео нет нужной звуковой дорожки или субтитров."
                    index = -1 if command.action == "sub_off" else choices[0]["Index"]
                    name = "SetAudioStreamIndex" if kind == "Audio" else "SetSubtitleStreamIndex"
                    arguments = {"Index": str(index)}
                    stream_key = "AudioStreamIndex" if kind == "Audio" else "SubtitleStreamIndex"
                    check = lambda s: (s.get("Id") == sid and s.get("UserId") == session.get("UserId")
                        and (s.get("NowPlayingItem") or {}).get("Id") == item["Id"]
                        and (s.get("PlayState") or {}).get(stream_key) == index)
                else:
                    name = general[command.action]
                if name not in session.get("SupportedCommands", []):
                    return "Emby на телевизоре не поддерживает эту команду."
                await self._request("POST", f"/Sessions/{sid}/Command", body={"Name": name, "Arguments": arguments})
                if check and not await self._confirm(check):
                    return "Телевизор не подтвердил изменение. Возможно, этот режим недоступен для текущего видео."
                if command.action in ("audio", "audio_name", "audio_index"):
                    queue = self.audio_queue
                    if queue and queue.session_id == sid and queue.profile_id == session.get("UserId") and item["Id"] in queue.items:
                        queue.current_id = item["Id"]
                    label = _spoken_track_name(choices[0])
                    self.target(device, True)
                    return f"Озвучка: {label}."
            self.target(device, True)
            return {"pause": "Пауза.", "resume": "Продолжаю.", "stop": "Просмотр остановлен.",
                    "next": "Включаю следующую серию.", "prev": "Включаю предыдущую серию.",
                    "seek": "Перематываю.", "middle": "Перематываю на середину.", "seek_absolute": "Перематываю.", "start": "Включаю сначала."}.get(command.action, "Готово.")
        except RuntimeError as exc:
            return str(exc)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
                httpx.HTTPError, asyncio.TimeoutError, WebSocketException):
            log.exception("Ошибка управления Emby")
            return "Не удалось выполнить команду на телевизоре. Попробуй ещё раз."
