"""Синтез речи. Каждый движок отдаёт PCM (float32 моно + частота) для одного предложения;
uniproxy склеивает предложения в непрерывный Ogg/Opus 48 кГц и стримит станции.

Движки:
  f5     — F5-TTS ESpeech с клоном голоса по эталону: отдельный процесс tools/f5_server.py (env_f5)
  edge   — Microsoft Edge TTS (онлайн, без ключа) — запасной
  openai — любой OpenAI-совместимый /audio/speech
  gemini — Google Gemini TTS (нативный API, облако); при сбое — openai по fallback_base_url
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np

from .audio import decode_to_pcm, pcm_to_ogg_opus
from .config import TtsCfg

log = logging.getLogger("tts")


def _prune_tts_cache(cache_dir, keep_days=30.0, now=None):
    """Удаляет *.npz кэша синтеза старше keep_days; возвращает число удалённых."""
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    for p in cache_dir.glob("*.npz"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except Exception:
            continue
    return removed


def _cache_prune_due(writes, every=100):
    """Пора ли чистить кэш: каждые every записей (0 - не пора)."""
    return writes > 0 and writes % every == 0


class Synthesizer:
    def __init__(self, cfg: TtsCfg, cache_dir: Path) -> None:
        self.cfg = cfg
        self.cache_dir = cache_dir / "tts_cache"
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            _prune_tts_cache(self.cache_dir)
        except Exception:
            pass
        self._lock = threading.Lock()
        self._client = None
        self._cache_writes = 0
        self._warm_after = 0.0

    # ------------------------------------------------------------ API
    def load(self) -> None:
        """Движки сетевые (f5/edge/openai), грузить при старте нечего."""

    async def warm_local(self) -> tuple[np.ndarray, int] | None:
        """После простоя загружаем голос без проигрывания, кэша фраз и облачного резерва."""
        if not self.cfg.preload_local or self.cfg.engine != "openai" or time.monotonic() < self._warm_after:
            return
        url = urlsplit(self.cfg.base_url)
        if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
                or url.username is not None or url.query or url.fragment):
            return
        try:
            async with asyncio.timeout(8):
                return await self._openai("Да.", self.cfg.base_url)
        except Exception as exc:
            log.warning("Прогрев локального голоса отложен (%s)", type(exc).__name__)

    async def synth_pcm(self, text: str) -> tuple[np.ndarray, int]:
        text = _prepare(text)
        if not text:
            return np.zeros(0, dtype=np.float32), 48000
        key = hashlib.sha1(f"{self.cfg.engine}|{self._voice_id()}|{text}".encode()).hexdigest()
        cached = self.cache_dir / f"{key}.npz"
        if self.cfg.cache and cached.exists():
            z = np.load(cached)
            return z["pcm"].astype(np.float32), int(z["rate"])
        t0 = time.monotonic()
        if self.cfg.engine == "edge":
            pcm, rate = await self._edge(text)
        elif self.cfg.engine == "openai":
            try:
                pcm, rate = await self._openai(text, self.cfg.base_url)
            except Exception:
                if getattr(self.cfg, "fallback_engine", "") == "gemini":
                    log.warning("Локальный TTS недоступен, беру Gemini", exc_info=True)
                    pcm, rate = await self._gemini(
                        text, "https://generativelanguage.googleapis.com/v1beta", voice="Puck")
                elif not getattr(self.cfg, "fallback_base_url", ""):
                    raise
                else:
                    log.warning("Основной TTS недоступен, беру резервный", exc_info=True)
                    pcm, rate = await self._openai(text, self.cfg.fallback_base_url)
        elif self.cfg.engine == "gemini":
            try:
                pcm, rate = await self._gemini(text)
            except Exception:
                if not getattr(self.cfg, "fallback_base_url", ""):
                    raise
                log.warning("Gemini TTS недоступен, беру локальный резерв", exc_info=True)
                pcm, rate = await self._openai(text, self.cfg.fallback_base_url)
        elif self.cfg.engine == "f5":  # отдельный процесс tools/f5_server.py (клон голоса)
            pcm, rate = await self._openai(text, self.cfg.f5_url)
        else:
            raise ValueError(f"Неизвестный TTS engine: {self.cfg.engine}")
        log.info("TTS %.2fs (%.1fs аудио): %r", time.monotonic() - t0, len(pcm) / rate, text[:60])
        if self.cfg.cache:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            np.savez(cached, pcm=pcm.astype(np.float16), rate=rate)
            self._cache_writes = getattr(self, "_cache_writes", 0) + 1
            if _cache_prune_due(self._cache_writes):
                _prune_tts_cache(self.cache_dir)
        return pcm, rate

    async def synth(self, text: str) -> bytes:
        """Целиком в Ogg/Opus (для TTS.Generate и /_say)."""
        pcm, rate = await self.synth_pcm(text)
        return pcm_to_ogg_opus(pcm if pcm.size else np.zeros(4800, dtype=np.float32), rate)

    def _voice_id(self) -> str:
        c = self.cfg
        return {"edge": f"{c.voice}{c.rate}", "f5": c.f5_voice_id}.get(c.engine, c.voice)

    # ------------------------------------------------------------ сетевые
    async def _edge(self, text: str) -> tuple[np.ndarray, int]:
        import edge_tts  # type: ignore

        comm = edge_tts.Communicate(text, self.cfg.voice, rate=self.cfg.rate)
        mp3 = bytearray()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                mp3 += chunk["data"]
        return await asyncio.to_thread(decode_to_pcm, bytes(mp3)), 48000

    async def _openai(self, text: str, base_url: str) -> tuple[np.ndarray, int]:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=60)
        self._warm_after = time.monotonic() + 120
        r = await self._client.post(
            base_url.rstrip("/") + "/audio/speech",
            headers={"Authorization": f"Bearer {self.cfg.api_key}"},
            json={"model": self.cfg.openai_model, "voice": self.cfg.voice, "input": text, "response_format": "wav"},
        )
        r.raise_for_status()
        return await asyncio.to_thread(decode_to_pcm, r.content), 48000

    async def _gemini(self, text: str, base_url: str | None = None, voice: str | None = None) -> tuple[np.ndarray, int]:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=90)
        body = {
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice or self.cfg.voice or "Puck"}}},
            },
        }
        url = (base_url or self.cfg.base_url).rstrip("/") + f"/models/{self.cfg.gemini_model}:generateContent"
        # Бесплатный тариф отдаёт ~3–4 запросов в минуту: одна пауза и повтор,
        # иначе голос каждые пару фраз съезжает на локальный резерв.
        for attempt in range(2):
            r = await self._client.post(url, headers={"x-goog-api-key": self.cfg.api_key}, json=body)
            if r.status_code == 429 and attempt == 0:
                wait = float(r.headers.get("retry-after") or 0) or 4.0
                log.warning("Gemini TTS 429, повторяю через %.0f с", min(wait, 15))
                await asyncio.sleep(min(wait, 15))
                continue
            break
        r.raise_for_status()
        for part in r.json()["candidates"][0]["content"]["parts"]:
            if "inlineData" in part:
                return await asyncio.to_thread(decode_to_pcm, base64.b64decode(part["inlineData"]["data"])), 48000
        raise RuntimeError("Gemini TTS вернула текст вместо аудио")


_UNITS = {"%": " процентов", "°C": " градусов", "°": " градусов", "км/ч": " километров в час", "&": " и "}


def _prepare(text: str) -> str:
    text = text.strip()
    for k, v in _UNITS.items():
        text = text.replace(k, v)
    text = re.sub(r"[«»\"“”„*_#]", "", text)
    return re.sub(r"\s+", " ", text).strip()
