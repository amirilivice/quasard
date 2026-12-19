"""Типизированный план от локальной модели (Ollama на том же сервере) для фраз
подбора в Emby, которые правила не типизировали.

Модель только предлагает: ответ строго проверяется по закрытому списку действий
PLAN_ACTIONS и диапазонам значений. Выдуманные названия (не дословные из фразы),
действие вне схемы и любая ошибка — None; тогда помощник честно говорит, что не
понял, и не делает никаких вызовов управления."""
from __future__ import annotations

import json
import logging
import re

import httpx

from .emby_commands import GENRES, PLAN_ACTIONS, EmbyRequest
from .phrases import normal

log = logging.getLogger("emby_plan")

SYSTEM_PROMPT = (
    "Ты разбираешь одну голосовую фразу про Emby (домашнее видеохранилище) в типизированный план. "
    "Отвечай ровно одним JSON-объектом без пояснений. Поля: "
    'action — один из "suggest", "find", "clarify", "refuse": suggest — человека просят подобрать '
    "что-нибудь для просмотра без конкретного названия; find — названо конкретное название; "
    "clarify — данных не хватает и нужен один короткий уточняющий вопрос; refuse — фраза вообще "
    'не про подбор в Emby. kind — "movie", "series" или "". genre — один из: "комедия", "боевик", '
    '"фантастика", "триллер", "ужасы", "драма", "мультфильм" или "". title — название дословно из '
    'фразы, только если оно там есть, иначе "". season и episode — целые числа, 0 если не названы. '
    "no_play — true, если человек просит не включать, не запускать или просто предложить. "
    "Ничего не выдумывай: title и genre — только из фразы; сомневаешься — clarify или refuse."
)


async def typed_plan(text: str, cfg) -> EmbyRequest | None:
    """Одна попытка в пределах таймаута; любая ошибка или неверная схема — None."""
    if not cfg.plan_model.strip() or not cfg.plan_base_url.strip():
        return None
    body = {
        "model": cfg.plan_model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": text + " /no_think"}],
        "temperature": 0,
        "max_tokens": 300,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    url = cfg.plan_base_url.rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(cfg.plan_timeout_s, connect=2.0)) as client:
            response = await client.post(url, json=body)
        response.raise_for_status()
        payload = json.loads(response.json()["choices"][0]["message"]["content"])
    except Exception as exc:  # noqa: BLE001 — модель недоступна или мусор: честный отказ без исполнения
        log.info("План Эмби от локальной модели не получен: %s", exc)
        return None
    return validate(payload, text)


_GENRE_STEMS = {"комедия": "комед", "боевик": "боевик", "фантастика": "фантаст",
                "триллер": "триллер", "ужасы": "ужа", "драма": "драм", "мультфильм": "мульт"}


def validate(payload, phrase: str) -> EmbyRequest | None:
    """Жёсткая проверка по закрытому списку; всё сомнительное — None."""
    if not isinstance(payload, dict):
        return None
    action = payload.get("action")
    if not isinstance(action, str) or action not in PLAN_ACTIONS:
        return None
    kind = payload.get("kind", "")
    if kind not in ("", "movie", "series"):
        return None
    genre = payload.get("genre", "")
    if genre not in ("", *GENRES):
        return None
    title = payload.get("title", "")
    if not isinstance(title, str) or len(title) > 80:
        return None
    phrase_n = normal(phrase)
    if title and normal(title) not in phrase_n:
        return None  # выдуманное название — модели не верим
    # Предпочтения берём только из фразы: выдуманное genre/kind/нумерация не сохраняются.
    if genre and _GENRE_STEMS[genre] not in phrase_n:
        genre = ""
    kind = "Movie" if "фильм" in phrase_n else "Series" if "сериал" in phrase_n else ""
    season, episode = payload.get("season", 0), payload.get("episode", 0)
    for value in (season, episode):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 50:
            return None
    if (season or episode) and not re.search(r"сери|сезон", phrase_n):
        season = episode = 0
    no_play = payload.get("no_play", False)
    if not isinstance(no_play, bool):
        return None
    return EmbyRequest(goal=action, kind=kind, genre=genre, title=title.strip(),
                       season=season, episode=episode, deny_play=no_play)