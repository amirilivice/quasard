"""Музыка из ЗГПД (свой сервис на 192.168.200.2) вместо Яндекс Музыки.

Интерфейс повторяет alice_server.music.Music: волна, поиск, шаг по очереди,
прямая ссылка на mp3, лайк, директивы audio_play.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
from pathlib import Path

import os

import httpx

from .music import CB_PREFIX, GET_NEXT, Session, TrackInfo  # noqa: F401
from .protocol import client_action

log = logging.getLogger("music.zgpd")

BASE = os.environ.get("ZGPD_BASE", "http://192.168.200.2")
_RADIO_DEADLINE_S = 25.0
PUBLIC_BASE = os.environ.get("ZGPD_PUBLIC_BASE", "http://192.168.200.2:8085")

# Подтверждение запуска (раунд 27): ожидание свежего доказательства ограничено.
MUSIC_CONFIRM_TIMEOUT_S = 10.0
MUSIC_CONFIRM_POLL_S = 1.5

def _find_token(data_dir: Path) -> str:
    env = os.environ.get("ZGPD_TOKEN", "").strip()
    if env:
        return env
    # Match the stream proxy. Never pick up another user's file from cwd.
    configured = os.environ.get("ZGPD_TOKEN_FILE", "").strip()
    path = Path(configured) if configured else Path(data_dir) / "zgpd_token.txt"
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        log.warning("Не удалось прочитать настройки ЗГПД (%s)", type(exc).__name__)
        return ""


def _norm(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    return re.sub(r"[^а-яa-z0-9\s]+", " ", s).strip()


def _score(q: str, name: str) -> int:
    q, n = _norm(q), _norm(name)
    if not q or not n:
        return 0
    if q == n:
        return 100
    if n.startswith(q):
        return 80
    if q in n:
        return 60
    return 20 if all(w in n for w in q.split()) else 0


def _event_session_start_s(state: dict) -> float:
    """Исходная метка события: LastPlayTimestamp (начало сессии) в секундах эпохи.

    0.0 — метка отсутствует или нечитаема: снимок тогда неразличим и доказательством не служит.
    """
    current = state.get("CurrentlyPlaying") or {}
    raw = state.get("LastPlayTimestamp") or current.get("LastPlayTimestamp") or 0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    return value / 1000.0 if value > 1e11 else value  # станция шлёт epoch-миллисекунды


class Music:
    """Провайдер музыки ЗГПД."""

    def __init__(self, cfg, data_dir: Path) -> None:
        self.cfg = cfg
        self.data_dir = data_dir
        self.sessions: dict[str, Session] = {}
        self.player_states: dict[str, dict] = {}
        self.player_state_ts: dict[str, float] = {}
        self.player_state_src_ts: dict[str, float] = {}
        self.playback_starts: dict[str, tuple[str, str, float]] = {}
        self._token = _find_token(data_dir)
        self._media = ""
        self._media_ts = 0.0
        self._headers = {"Authorization": "Bearer " + self._token, "User-Agent": "yandex-station-mini"}

    def _http(self) -> httpx.AsyncClient:
        # клиент на каждый запрос: uvicorn держит два event loop, общий клиент ломается
        return httpx.AsyncClient(base_url=BASE, timeout=20, follow_redirects=True, headers=self._headers)

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    async def _get(self, path: str) -> dict:
        async with self._http() as c:
            r = await c.get(path)
            r.raise_for_status()
            return r.json()

    async def media_token(self) -> str:
        if not self._media or time.time() - self._media_ts > 300:
            data = await self._get("/api/auth/media-token")
            self._media = data.get("token", "")
            self._media_ts = time.time()
        return self._media

    # ------------------------------------------------------------ источники
    async def _wave_batch(self) -> list[TrackInfo]:
        data = await self._get("/api/recommend/wave")
        tracks = data.get("tracks") or []
        return [self._info(t) for t in tracks]

    @staticmethod
    def _info(t: dict) -> TrackInfo:
        artists = t.get("artist_name") or ", ".join(a.get("name", "") for a in (t.get("artists") or []))
        cover = t.get("cover_path") or ""
        if cover and not cover.startswith("http"):
            cover = f"{BASE}/api/artwork/{cover}"
        return TrackInfo(id=str(t.get("id") or ""), title=t.get("title") or "", artists=artists,
                         duration_ms=int((t.get("duration") or 0) * 1000),
                         cover=cover, album_id=str(t.get("album_id") or ""))

    async def start_wave(self, device: str) -> Session:
        s = Session(kind="radio", title="Волна ЗГПД")
        s.queue = await self._wave_batch()
        self.sessions[device] = s
        return s

    async def _search_all(self, q: str) -> dict:
        return await self._get("/api/search?q=" + urllib.parse.quote(q))

    async def song_candidates(self, query: str) -> list[TrackInfo]:
        """Resolve a named song without replacing the current queue or starting a player."""
        found = await self._search_all(query)
        title = _norm(query)
        tracks = [self._info(t) for t in (found.get("tracks") or []) if t.get("id") and t.get("title")]
        exact = [t for t in tracks if _norm(t.title) == title]
        if not exact:
            # Search may also include the artist, e.g. «Северный ветер Рассвет».
            words = set(title.split())
            exact = [t for t in tracks if words <= set(_norm(t.title + " " + t.artists).split())]
        by_id = {}
        for track in exact:
            by_id.setdefault(track.id, track)
        return list(by_id.values())[:4]

    async def has_exact_catalog_title(self, title: str) -> bool:
        found = await self._search_all(title)
        return any(_norm(item.get(field) or "") == _norm(title)
                   for group, field in (("artists", "name"), ("albums", "title"), ("tracks", "title"))
                   for item in (found.get(group) or []))

    async def _playlist_by_name(self, query: str) -> tuple[str, list[TrackInfo]] | None:
        for source in ("/api/playlists", "/api/playlists/public"):
            data = await self._get(source)
            pls = data.get("playlists") or []
            best_pl = None
            best_score = 0
            for pl in pls:
                sc = _score(query, pl.get("name", ""))
                if sc > best_score:
                    best_pl, best_score = pl, sc
            if best_pl and best_score >= 60:
                full = await self._get(f"/api/playlists/{best_pl['id']}")
                tracks = [self._info(t) for t in (full.get("tracks") or [])]
                if tracks:
                    return best_pl.get("name", query), tracks
        return None

    async def _radio_station(self, query: str) -> tuple[str, list[TrackInfo]] | None:
        """Радио: станция по названию или по жанру. Возвращает один «трек»-поток."""
        genres = (await self._get("/api/radio/genres")).get("genres") or []
        genre_key = None
        for g in genres:
            if _score(query, g.get("label", "")) >= 80 or _norm(query) == _norm(g.get("key", "")):
                genre_key = g["key"]
                genre_label = g.get("label", query)
                break
        if genre_key:
            stations = (await self._get(f"/api/radio/stations?genre={genre_key}")).get("stations") or []
            if stations:
                st = stations[0]
                return genre_label, [self._radio_track(st)]
            return None
        # поиск станции по названию: перебираем жанры, пока не найдём совпадение
        _deadline = time.monotonic() + _RADIO_DEADLINE_S
        for g in genres:
            if time.monotonic() > _deadline:
                break
            stations = (await self._get(f"/api/radio/stations?genre={g['key']}")).get("stations") or []
            scored = sorted(((_score(query, s.get("name", "")), s) for s in stations),
                            key=lambda x: x[0], reverse=True)
            if scored and scored[0][0] >= 80:
                return scored[0][1].get("name", query), [self._radio_track(scored[0][1])]
        return None

    @staticmethod
    def _radio_track(station: dict) -> TrackInfo:
        return TrackInfo(id="radio:" + str(station.get("id")), title=station.get("name", "Радио"),
                         artists="Радио", duration_ms=0,
                         cover=f"{BASE}{station.get('icon', '')}" if station.get("icon") else "")

    async def start_search(self, device: str, query: str) -> Session | None:
        raw = _norm(query)
        raw = re.sub(r"^(включи|поставь|запусти|вруби)\s+", "", raw).strip(" .")
        q = re.sub(r"^(мне\s+)?(группу|группа|артиста|артист|исполнителя|песню|песня|трек|композицию|"
                   r"альбом|плейлист|сборник|радио|жанр|музыку|музыка|волну|подборку)\s+", "", raw)
        q = q.strip(" .")
        log.info("музыкальный запрос: %r -> %r", raw, q)

        async def make(kind_title: str, tracks: list[TrackInfo]) -> Session | None:
            if not tracks:
                return None
            s = Session(kind="list", title=kind_title, queue=tracks)
            self.sessions[device] = s
            return s

        if ("подборк" in raw and "дн" in raw) or raw in ("подборка дня", "дейли", "daily"):
            data = await self._get("/api/recommend/daily")
            s = await make("Подборка дня", [self._info(t) for t in (data.get("tracks") or [])])
            if s:
                return s
        if raw in ("мои лайки", "лайки", "любимое", "мое любимое", "моя музыка"):
            data = await self._get("/api/likes?limit=50")
            s = await make("Мои лайки", [self._info(t) for t in (data.get("tracks") or [])])
            if s:
                return s
        if "новинк" in q or "новые релизы" in q or "new" == q:
            data = await self._get("/api/new-releases")
            s = await make("Новинки", [self._info(t) for t in (data.get("tracks") or [])])
            if s:
                return s
        if "премьер" in q:
            data = await self._get("/api/recommend/premiere-tracks")
            s = await make("Премьеры", [self._info(t) for t in (data.get("tracks") or [])])
            if s:
                return s
        if "путешеств" in q or "journey" in q:
            data = await self._get("/api/recommend/journey")
            s = await make("Путешествие по музыке", [self._info(t) for t in (data.get("tracks") or [])])
            if s:
                return s
        if q.startswith("похож") or q.startswith("similar"):
            name = re.sub(r"^(похожие на|похожий на|похожее на|похож на|similar)\s+", "", q)
            data = await self._get("/api/recommend/similar?q=" + urllib.parse.quote(name))
            s = await make(f"Похожее на {name}", [self._info(t) for t in (data.get("tracks") or [])])
            if s:
                return s
        if "плейлист" in raw or "сборник" in raw:
            name = re.sub(r".*?(плейлист|сборник)\s*", "", raw).strip()
            found = await self._playlist_by_name(name)
            if found:
                s = await make(found[0], found[1])
                if s:
                    return s
        if "радио" in raw or raw.startswith("станция"):
            name = re.sub(r".*?(радио|станция)\s*", "", raw).strip()
            found = await self._radio_station(name)
            if found:
                s = await make("Радио " + found[0], found[1])
                if s:
                    return s


        title, tracks = await self._resolve_tracks(q, query)
        if tracks:
            return await make(title, tracks)
        # поиск не дал результата — пробуем радио по жанру/названию станции
        radio = await self._radio_station(q)
        if radio:
            return await make("Радио " + radio[0], radio[1])
        return None

    async def _resolve_tracks(self, q: str, query: str) -> tuple[str, list[TrackInfo]]:
        found = await self._search_all(q or query)
        tracks: list[TrackInfo] = []
        title = query

        def best(items: list[dict], key: str) -> dict | None:
            scored = sorted(((_score(q, it.get(key, "")), it) for it in items), reverse=True,
                            key=lambda x: x[0])
            return scored[0][1] if scored and scored[0][0] >= 60 else None

        artist = best(found.get("artists") or [], "name")
        if artist:
            data = await self._get(f"/api/artists/{artist['id']}/tracks?limit=50")
            tracks = [self._info(t) for t in data.get("tracks", [])]
            title = artist.get("name", query)
        if not tracks:
            album = best(found.get("albums") or [], "title")
            if album:
                data = await self._get(f"/api/albums/{album['id']}")
                tracks = [self._info(t) for t in data.get("tracks", [])]
                title = album.get("title", query)
        if not tracks:
            tracks = [self._info(t) for t in (found.get("tracks") or [])[:20]]
            if tracks:
                title = tracks[0].title
        return title, tracks

    _KIND_PREFIX = re.compile(
        r"^(мне\s+)?(группу|группа|артиста|артист|исполнителя|песню|песня|трек|композицию|"
        r"альбом|плейлист|сборник|радио|жанр|музыку|музыка|волну|подборку)(\s+|$)")
    _CURRENT_TRACK = re.compile(
        r"^(?:этот|эта|эту|текущий|текущая|текущую)\s+(?:трек|песню|песня|композицию|музыку)?"
        r"|^сейчас играющ\w*(?:\s+(?:трек|песня|песню))?$")

    async def enqueue(self, device: str, query: str) -> str:
        """Ставит найденный трек следующим в очереди. Ничего не запускает."""
        s = self.sessions.get(device)
        if s is None or s.current is None:
            return "Сейчас ничего не играет. Включи музыку, и тогда поставлю трек следующим."
        q = _norm(query or "")
        q = re.sub(r"^(включи|поставь|запусти|добавь)\s+", "", q).strip(" .")
        q = self._KIND_PREFIX.sub("", q).strip(" .")
        if self._CURRENT_TRACK.match(q):
            s.queue.insert(s.pos + 1, s.current)
            return f"Поставила «{s.current.title}» следующим."
        if not q:
            return "Назови трек, который поставить следующим."
        _, tracks = await self._resolve_tracks(q, query)
        if not tracks:
            return f"Не нашла «{q}» в ЗГПД."
        s.queue[s.pos + 1:s.pos + 1] = tracks
        if len(tracks) == 1:
            return f"Поставила «{tracks[0].title}» следующим."
        return f"Поставила следующим: «{tracks[0].title}» и ещё {len(tracks) - 1} после него."

    # ------------------------------------------------------------ навигация
    async def step(self, device: str, delta: int, skipped: bool = False) -> TrackInfo | None:
        s = self.sessions.get(device)
        if s is None:
            return None
        s.pos = max(0, s.pos + delta)
        if s.kind == "radio" and s.pos >= len(s.queue) - 1:
            s.queue += await self._wave_batch()
        if s.pos >= len(s.queue):
            return None
        return s.current

    async def stream_url(self, track: TrackInfo) -> tuple[str, int]:
        if track.id == "silence":
            return f"{PUBLIC_BASE}/silence", 64
        await self.media_token()  # прогреваем кеш токена для прокси
        # станция не умеет TLS к публичному домену ЗГПД: отдаём локальный HTTP-прокси
        if track.id.startswith("radio:"):
            return f"{PUBLIC_BASE}/r/{track.id[6:]}", 128
        return f"{PUBLIC_BASE}/t/{track.id}?bitrate=320", 320

    async def pause_directives(self, device: str, request_id: str) -> list[dict]:
        """Настоящая пауза нового AudioPlayerCapability."""
        return [client_action("playback_pause")]

    def observe_player_state(self, device: str, state: dict) -> None:
        if state and (state.get("CurrentlyPlaying") or {}).get("StreamId"):
            self.player_states[device] = state
            self.player_state_ts[device] = time.time()
            self.player_state_src_ts[device] = _event_session_start_s(state)

    async def resume_directives(self, device: str, request_id: str) -> list[dict]:
        state = self.player_states.get(device) or {}
        current = state.get("CurrentlyPlaying") or {}
        track_id = str(current.get("StreamId") or "")
        if state.get("PlayerState") == "Playing" and track_id != "silence":
            return []
        if not track_id.isdigit():
            return []
        session = self.sessions.get(device)
        if session is None or session.current is None or session.current.id != track_id:
            track = TrackInfo(track_id, current.get("Title", ""), current.get("SubTitle", ""),
                              int(state.get("DurationMs") or 0), "")
            session = Session(kind="list", title="Продолжение", queue=[track], pos=0)
            self.sessions[device] = session
        offset = max(0, int(state.get("OffsetMs") or 0))
        return await self.play_directives(device, request_id, session.current, offset_ms=offset)

    async def rate(self, device: str, like: bool) -> TrackInfo | None:
        s = self.sessions.get(device)
        if s is None or s.current is None:
            return None
        try:
            endpoint = "likes" if like else "dislikes"
            async with self._http() as c:
                r = await c.post(f"/api/{endpoint}/track/{s.current.id}")
                r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            log.warning("оценка трека не удалась: %r", e)
            return None
        return s.current

    async def track_started(self, device: str) -> None:
        s = self.sessions.get(device)
        if s is not None:
            s.started_at = time.time()
            s.fail_streak = 0

    def note_playback_started(self, device: str, request_id: str, track_id: str) -> None:
        self.playback_starts[device] = (request_id, track_id, time.time())

    async def wait_playback_started(self, device: str, request_id: str, track_id: str, since: float,
                                    timeout: float = MUSIC_CONFIRM_TIMEOUT_S,
                                    poll: float = MUSIC_CONFIRM_POLL_S) -> bool:
        """Ждёт доказательства, что именно этот трек начал играть на device в этой попытке.

        Только наблюдает — Play повторно не отправляется. Доказательства: on_started-колбэк
        с этим request_id и треком; либо свежее состояние целевого плеера: пришло после
        команды, Playing, точный StreamId и исходная метка события (LastPlayTimestamp)
        не раньше команды. Старый снимок, повтор прежней позиции/метки, продолжение старой
        попытки и поздние события отменённой попытки несут старую метку и не подтверждают;
        без метки снимок неразличим — тоже не подтверждает.
        """
        deadline = time.monotonic() + timeout
        while True:
            started = self.playback_starts.get(device)
            if started and started[0] == request_id and started[1] == track_id and started[2] >= since:
                return True
            at = self.player_state_ts.get(device, 0.0)
            if at >= since:
                state = self.player_states.get(device) or {}
                current = state.get("CurrentlyPlaying") or {}
                if (state.get("PlayerState") == "Playing"
                        and current.get("StreamId") == track_id
                        and self.player_state_src_ts.get(device, 0.0) >= since):
                    return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(poll)

    # ------------------------------------------------------------ директивы
    async def play_directives(self, device: str, request_id: str, track: TrackInfo, *,
                              offset_ms: int = 0) -> list[dict]:
        s = self.sessions[device]
        url, bitrate = await self.stream_url(track)
        nxt = s.queue[s.pos + 1] if s.pos + 1 < len(s.queue) else None
        music_meta = {"type": "Radio" if s.kind == "radio" else "Playlist", "id": s.title,
                      "description": "", "repeat_mode": "None"}
        if nxt:
            music_meta["next_track_info"] = {"type": "Track", "id": nxt.id}

        def cb(name: str, ignore: bool = True) -> dict:
            return {"name": CB_PREFIX + name,
                    "payload": {"track_id": track.id, "@request_id": request_id},
                    "ignore_answer": ignore, "type": "server_action", "is_led_silent": True}

        audio_play = {
            "name": "audio_play",
            "sub_name": "music",
            "type": "client_action",
            "is_led_silent": True,
            "payload": {
                "stream": {"id": track.id, "type": "Track", "url": url, "format": "MP3", "codec": "Mp3",
                           "bitrate": bitrate, "offset_ms": offset_ms, "duration_ms": track.duration_ms},
                "metadata": {"title": track.title, "subtitle": track.artists, "art_image_url": track.cover,
                             "hide_progress_bar": False, "glagol_metadata": {"music_metadata": music_meta}},
                "callbacks": {"on_started": cb("on_started"), "on_stopped": cb("on_stopped"),
                              "on_finished": cb("on_finished"), "on_failed": cb("on_failed", ignore=False)},
                "scenario_meta": {"owner": "music"},
                "background_mode": "Ducking",
                "screen_type": "Music",
                "provider_name": "ЗГПД",
                "set_pause": False,
                "playback_speed": 1,
                "karaoke_mode": "Undefined",
            },
        }
        get_next = {
            "name": GET_NEXT,
            "type": "server_action",
            "is_led_silent": True,
            "payload": {"@request_id": request_id, "stack_session_id": request_id,
                        "@scenario_name": "HollywoodMusic", "stack_product_scenario_name": "music",
                        "@recovery_params": {}, "aqw_device": device},
        }
        return [audio_play, get_next]


def say_track(t: TrackInfo) -> str:
    return f"{t.artists}, {t.title}." if t.artists else f"{t.title}."
