"""Служебные метки ответа модели, которые вырезаются перед озвучкой и сохранением."""
from __future__ import annotations

import re

_MARK_RE = re.compile(r"\[\s*(ждать|не\s+мне)\s*\]", re.IGNORECASE)
_OPEN_MARK_RE = re.compile(r"\[\s*(?:ждать\s*|не(?:\s+мне)?\s*)?$", re.IGNORECASE)


def in_open_mark(text: str) -> bool:
    return _OPEN_MARK_RE.search(text) is not None


def split_mark(text: str) -> tuple[str, str | None]:
    """Возвращает чистый текст и «listen», если есть [ждать] и отсутствует [не мне]."""
    marks = {re.sub(r"\s+", "", match.group(1).lower()) for match in _MARK_RE.finditer(text)}
    if not marks:
        return text.strip(), None
    clean = re.sub(r"[ \t]{2,}", " ", _MARK_RE.sub("", text)).strip()
    return clean, "listen" if marks == {"ждать"} else None
