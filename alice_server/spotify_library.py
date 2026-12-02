"""Медиатека, каталог и OAuth-токены Spotify Web API."""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re
import tempfile
import time
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import httpx

from .config import Config

log = logging.getLogger("spotify_library")

TOKEN_URL = "https://accounts.spotify.com/api/token"
API_URL = "https://api.spotify.com/v1"
HTTP_TIMEOUT = 10
CACHE_SECONDS = 60
LIKED_CACHE_SECONDS = 600
MIN_PLAYLIST_SCORE = 0.6


def save_tokens(path: Path, data: dict) -> None:
    # Замена файла целиком защищает от чтения частично записанного JSON.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _fold(text: str) -> str:
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return " ".join(text.split())


def _similarity(wanted: str, name: str) -> float:
    """Похожесть 0–1: каждое слово запроса сравниваем с лучшим словом названия, усредняем."""
    name_words = name.split()
    wanted_words = wanted.split()
    if not name_words or not wanted_words:
        return 0.0
    total = 0.0
    for word in wanted_words:
        total += max(difflib.SequenceMatcher(None, word, nw).ratio() for nw in name_words)
    return total / len(wanted_words)


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "y",
    "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e",
    "ю": "yu", "я": "ya",
}


def _norm_name(text: str) -> str:
    """Для сравнения названий: нижний регистр, ё и акценты -> базовые буквы, кириллица -> латиница,
    всё лишнее (пробелы, знаки) убрано."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = "".join(_TRANSLIT.get(ch, ch) for ch in text)
    return re.sub(r"[\W_]+", "", text)


CONTAIN_MIN_RATIO = 0.6  # короткая строка должна составлять не меньше 60% длинной, чтобы сработал containment


def name_score(query: str, name: str) -> float:
    """Похожесть названия на запрос, 0..1. Одна строка целиком внутри другой — не меньше 0.9."""
    a, b = _norm_name(query), _norm_name(name)
    if not a or not b:
        return 0.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    # Containment поднимает до 0.9 только если короткая строка не сильно короче длинной:
    # иначе совпадали бы названия с одним общим коротким словом.
    if (a in b or b in a) and min(len(a), len(b)) / max(len(a), len(b)) >= CONTAIN_MIN_RATIO:
        ratio = max(ratio, 0.9)
    return round(min(1.0, ratio), 3)


def rank_playlists(items: list[dict], wanted: str, limit: int = 5) -> list[tuple[float, dict]]:
    """Плейлисты, похожие на запрос: (оценка 0–1, плейлист), от лучшего. Точное совпадение — 1.0,
    подстрока — 0.95, дальше нечёткое сравнение по словам (difflib)."""
    key = _fold(wanted)
    if not key:
        return []
    scored: list[tuple[float, dict]] = []
    for item in items:
        name = _fold(item.get("name") or "")
        if not name:
            continue
        if name == key:
            score = 1.0
        elif key in name:
            score = 0.95
        else:
            score = _similarity(key, name)
        scored.append((round(score, 3), item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    # Слабые совпадения не отдаём: они мешают выбрать по названию.
    return [pair for pair in scored if pair[0] >= MIN_PLAYLIST_SCORE][:limit]


def liked_uris_for_artist(tracks: list[dict], artist_id: str | None, artist_name: str) -> list[str]:
    """uri лайкнутых треков, где среди исполнителей есть этот: по id, а если id не нашли — по имени."""
    name_key = artist_name.strip().casefold()
    uris: list[str] = []
    for track in tracks:
        artists = track.get("artists") or []
        if artist_id:
            hit = any(a.get("id") == artist_id for a in artists)
        else:
            hit = any((a.get("name") or "").strip().casefold() == name_key for a in artists)
        if hit and track.get("uri"):
            uris.append(track["uri"])
    return uris

def _first_artist(obj: dict) -> str:
    artists = obj.get("artists") or []
    return (artists[0] or {}).get("name", "") if artists else ""

def _catalog_uri(kind: str, item: dict) -> str:
    if item.get("id"):
        return f"spotify:{kind}:{item['id']}"
    return item.get("uri") or ""


class SpotifyLibrary:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg.spotify
        self._tokens_path = cfg.spotify_tokens_path
        self._token_lock = asyncio.Lock()
        self._items: list[dict] = []
        self._items_at: float | None = None
        self._liked: list[dict] = []
        self._liked_at: float | None = None
        self._top_tracks_blocked = False
        self._uid: str | None = None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=HTTP_TIMEOUT)

    async def _access_token(self, rejected: str | None = None) -> str:
        async with self._token_lock:
            try:
                data = json.loads(self._tokens_path.read_text(encoding="utf-8"))
                token = data["access_token"]
                expires_at = data.get("saved_at", 0) + int(data.get("expires_in", 3600))
                if token != rejected and time.time() < expires_at - 120:
                    return token
                refresh = data["refresh_token"]
            except (OSError, ValueError, KeyError, TypeError):
                raise RuntimeError("Токены Spotify недоступны. Запустите python -m tools.spotify_auth code.") from None
            if not (self._cfg.client_id and self._cfg.client_secret):
                raise RuntimeError("Заполните client_id и client_secret для Spotify.")
            try:
                async with self._client() as client:
                    response = await client.post(
                        TOKEN_URL, auth=(self._cfg.client_id, self._cfg.client_secret),
                        data={"grant_type": "refresh_token", "refresh_token": refresh},
                    )
                response.raise_for_status()
                fresh = response.json()
                token = fresh["access_token"]
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                raise RuntimeError("Не удалось обновить токен Spotify.") from None
            data.update(fresh, saved_at=int(time.time()))
            save_tokens(self._tokens_path, data)
            return token

    async def _api(self, path: str, method: str = "GET", body: dict | None = None) -> dict:
        token = await self._access_token()
        try:
            async with self._client() as client:
                for attempt in range(2):
                    response = await client.request(
                        method, API_URL + path, headers={"Authorization": f"Bearer {token}"}, json=body,
                    )
                    if response.status_code != 401 or attempt:
                        break
                    token = await self._access_token(rejected=token)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Spotify API: нет связи ({type(exc).__name__})") from None
        if not response.is_success:
            try:
                message = response.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = ""
            raise RuntimeError(f"Spotify API {response.status_code}: {message}".rstrip(": "))
        return response.json() if response.content else {}


    async def search(self, kind: str, query: str, limit: int = 5) -> list[str]:
        """Поиск Spotify: kind — track/artist/album/playlist. Строки «название — исполнитель (uri)»."""
        field = {"track": "tracks", "artist": "artists", "album": "albums", "playlist": "playlists"}[kind]
        data = await self._api(f"/search?type={kind}&limit={limit}&q={quote(query, safe='')}")
        lines: list[str] = []
        for item in ((data.get(field) or {}).get("items")) or []:
            if not item:  # Spotify иногда отдаёт null-элементы
                continue
            if kind == "artist":
                who = ""
            elif kind == "playlist":
                who = (item.get("owner") or {}).get("display_name") or ""
            else:
                artists = item.get("artists") or []
                who = artists[0].get("name", "") if artists else ""
            head = f"{item.get('name')} — {who}" if who else f"{item.get('name')}"
            if kind == "album" and (release_date := item.get("release_date")):
                head = f"{head} — дата релиза {release_date}"
            lines.append(f"{head} ({item.get('uri')})")
        return lines

    async def playlists(self, force: bool = False) -> list[dict]:
        if not force and self._items_at is not None and time.monotonic() - self._items_at < CACHE_SECONDS:
            return self._items
        items: list[dict] = []
        offset = 0
        while True:
            page = await self._api(f"/me/playlists?limit=50&offset={offset}")
            batch = page.get("items") or []
            items.extend([item for item in batch if item])
            offset += 50
            if not batch or offset >= int(page.get("total") or 0):
                break
        self._items, self._items_at = items, time.monotonic()
        log.info("Плейлистов получено: %d", len(items))
        return items

    async def find_artist(self, name: str) -> dict | None:
        """Первый исполнитель по релевантности поиска Spotify."""
        if not _fold(name):
            return None
        data = await self._api(f"/search?type=artist&limit=5&q={quote(name, safe='')}")
        items = [item for item in ((data.get("artists") or {}).get("items")) or [] if item]
        return items[0] if items else None

    async def artist_top_uris(self, artist_id: str, artist_name: str) -> list[str]:
        """Популярные треки исполнителя, до 10, с поиском по каталогу при недоступности top-tracks."""
        if not self._top_tracks_blocked:
            try:
                data = await self._api(f"/artists/{artist_id}/top-tracks?market=from_token")
                uris = [t["uri"] for t in (data.get("tracks") or []) if t and t.get("uri")][:10]
                if uris:
                    return uris
            except RuntimeError as exc:
                if not str(exc).startswith(("Spotify API 403", "Spotify API 404")):
                    raise
                self._top_tracks_blocked = True
                log.warning("top-tracks закрыт для приложения (%s), беру треки из поиска", exc)
        # Поиск Spotify отдаёт не больше 10 результатов на страницу, а popularity в ответе уже нет.
        # Берём три страницы по релевантности поиска и оставляем треки этого исполнителя.
        query = quote('artist:"%s"' % artist_name, safe="")
        pages = await asyncio.gather(*(self._api(f"/search?type=track&limit=10&offset={off}&q={query}")
                                       for off in (0, 10, 20)))
        uris: list[str] = []
        for data in pages:
            for t in ((data.get("tracks") or {}).get("items")) or []:
                if not t or not t.get("uri") or t["uri"] in uris:
                    continue
                if any(a.get("id") == artist_id for a in t.get("artists") or []):
                    uris.append(t["uri"])
        return uris[:10]

    async def liked_tracks(self, force: bool = False) -> list[dict]:
        """Все «Любимые треки» (/me/tracks, по 50 на страницу). Кэш 10 минут; страницы грузим по 4 сразу."""
        if not force and self._liked_at is not None and time.monotonic() - self._liked_at < LIKED_CACHE_SECONDS:
            return self._liked
        first = await self._api("/me/tracks?limit=50&offset=0")
        total = int(first.get("total") or 0)
        items: list[dict] = list(first.get("items") or [])
        semaphore = asyncio.Semaphore(4)

        async def page(offset: int) -> list[dict]:
            async with semaphore:
                return (await self._api(f"/me/tracks?limit=50&offset={offset}")).get("items") or []

        for batch in await asyncio.gather(*(page(off) for off in range(50, total, 50))):
            items.extend(batch)
        tracks = [item["track"] for item in items if item and item.get("track") and item["track"].get("uri")]
        self._liked, self._liked_at = tracks, time.monotonic()
        log.info("Любимых треков получено: %d", len(tracks))
        return tracks

    async def _user_id(self) -> str:
        if not self._uid:
            self._uid = (await self._api("/me")).get("id")
        if not self._uid:
            raise RuntimeError("Spotify /me: нет id пользователя")
        return self._uid

    async def liked_uri(self) -> tuple[str, str]:
        """Настоящие «Любимые треки» (раздел «Мне нравится») как контекст воспроизведения."""
        uid = await self._user_id()
        return f"spotify:user:{uid}:collection", "Любимые треки"

    async def recently_played(self, limit: int = 50) -> list[dict]:
        """Последние проигрывания, новые первыми: элементы {track, played_at, context}."""
        data = await self._api(f"/me/player/recently-played?limit={limit}")
        return [item for item in (data.get("items") or []) if item and item.get("track")]

    async def artist_albums(self, artist_id: str, limit: int = 10) -> list[dict]:  # Spotify режет limit до 10
        """Альбомы и синглы исполнителя, новые первыми (по дате релиза)."""
        data = await self._api(f"/artists/{artist_id}/albums?include_groups=album,single&limit={limit}")
        items = [item for item in (data.get("items") or []) if item]
        return sorted(items, key=lambda item: item.get("release_date") or "", reverse=True)

    async def find_candidates(self, query: str, limit: int = 5) -> list[dict]:
        """Кандидаты из каталога, истории и медиатеки Spotify, без дублей по URI."""
        variants = [query]
        nospace = query.replace(" ", "")
        if nospace != query:
            variants.append(nospace)
        recent_items, liked, own_playlists, *catalog = await asyncio.gather(
            self.recently_played(), self.liked_tracks(), self.playlists(),
            *(self._api(f"/search?type=artist,album,track,playlist&limit={limit}&q={quote(v, safe='')}") for v in variants),
            return_exceptions=True,
        )
        if isinstance(recent_items, Exception):
            log.warning("Недавно игравшее не получено: %s", recent_items)
            recent_items = []
        if isinstance(liked, Exception):
            log.warning("Лайкнутые треки не получены: %s", liked)
            liked = []
        if isinstance(own_playlists, Exception):
            log.warning("Плейлисты пользователя не получены: %s", own_playlists)
            own_playlists = []
        good = [data for data in catalog if not isinstance(data, Exception)]

        raw: list[tuple[str, str, str, str, str]] = []  # (kind, name, artist, uri, date)
        mine: Counter[str] = Counter()
        liked_artists: dict[str, str] = {}
        for track in liked:
            mine[track["uri"]] = 1
            raw.append(("track", track.get("name") or "", _first_artist(track), track["uri"], ""))
            album = track.get("album") or {}
            album_uri = _catalog_uri("album", album)
            if album_uri:
                mine[album_uri] += 1
                raw.append(("album", album.get("name") or "", _first_artist(album) or _first_artist(track),
                            album_uri, album.get("release_date") or ""))
            artists = {_catalog_uri("artist", artist): artist.get("name") or ""
                       for artist in track.get("artists") or [] if artist}
            for uri, name in artists.items():
                if uri:
                    mine[uri] += 1
                    if name:
                        liked_artists[uri] = name
        for uri, name in liked_artists.items():
            if name_score(query, name) >= 0.7:
                raw.append(("artist", name, "", uri, ""))
        for item in recent_items:
            track = item["track"]
            album = track.get("album") or {}
            raw.append(("track", track.get("name") or "", _first_artist(track), track.get("uri") or "", ""))
            if album.get("uri"):
                raw.append(("album", album.get("name") or "", _first_artist(album) or _first_artist(track),
                            album["uri"], album.get("release_date") or ""))
            for artist in track.get("artists") or []:
                if artist and artist.get("uri"):
                    raw.append(("artist", artist.get("name") or "", "", artist["uri"], ""))
        for data in good:
            for item in ((data.get("artists") or {}).get("items")) or []:
                if item and item.get("uri"):
                    raw.append(("artist", item.get("name") or "", "", item["uri"], ""))
            for item in ((data.get("albums") or {}).get("items")) or []:
                if item and item.get("uri"):
                    raw.append(("album", item.get("name") or "", _first_artist(item), item["uri"],
                                item.get("release_date") or ""))
            for item in ((data.get("tracks") or {}).get("items")) or []:
                if item and item.get("uri"):
                    raw.append(("track", item.get("name") or "", _first_artist(item), item["uri"], ""))

            for item in ((data.get("playlists") or {}).get("items")) or []:
                if item and item.get("uri"):
                    raw.append(("playlist", item.get("name") or "", "", item["uri"], ""))

        recent_uris = {uri for item in recent_items
                       for uri in [item["track"].get("uri"), (item["track"].get("album") or {}).get("uri"),
                                   *[a.get("uri") for a in item["track"].get("artists") or [] if a]]
                       if uri}
        recent_uris.update((item.get("context") or {}).get("uri") for item in recent_items)
        best: dict[str, dict] = {}
        for kind, name, artist, uri, date in raw:
            if not name or not uri:
                continue
            score = name_score(query, name)
            if kind != "artist":
                score = max(score, name_score(query, artist) if artist else 0.0,
                            name_score(query, f"{artist} {name}") if artist else 0.0)
            cand = {"kind": kind, "name": name, "artist": artist, "uri": uri, "date": date,
                    "recent": uri in recent_uris, "score": round(score, 3), "mine": mine[uri]}
            old = best.get(uri)
            if old is None or cand["score"] > old["score"]:
                best[uri] = cand
        for score, item in rank_playlists(own_playlists, query, limit=len(own_playlists)):
            uri = _catalog_uri("playlist", item)
            if score >= 0.8 and uri:
                best[uri] = {"kind": "playlist", "name": item["name"], "artist": "", "uri": uri,
                             "date": "", "recent": uri in recent_uris, "score": score, "mine": 1}

        def rank(candidate: dict) -> tuple[bool, float, int]:
            personal = candidate["mine"] > 0 and candidate["score"] >= 0.7
            return personal, candidate["score"], candidate["mine"] if personal else 0

        if not best and not good:
            raise catalog[0]
        return sorted(best.values(), key=rank, reverse=True)
