"""HTTP-прокси для треков ЗГПД: станция не умеет TLS к music.ssh24.ru (старый GStreamer).

GET /t/{track_id}  ->  поток mp3 из локального API ЗГПД (127.0.0.1:8001).
Токен медиа получаем сами, станции он не нужен.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

API = os.environ.get("ZGPD_BASE", "http://127.0.0.1:8001")
TOKEN_FILE = Path(os.environ.get("ZGPD_TOKEN_FILE", "/opt/kolonka/data/zgpd_token.txt"))

app = FastAPI()
_media = {"token": "", "ts": 0.0}
CACHE = Path(os.environ.get("KOLONKA_MUSIC_CACHE", "/opt/kolonka/data/music-cache"))
CACHE_LIMIT = 512 * 1024 * 1024
_cache_locks: dict[str, asyncio.Lock] = {}


def _jwt() -> str:
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def _headers() -> dict:
    return {"Authorization": "Bearer " + _jwt(), "User-Agent": "kolonka-proxy"}


async def _media_token() -> str:
    if not _media["token"] or time.time() - _media["ts"] > 300:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get(f"{API}/api/auth/media-token", headers=_headers())
            r.raise_for_status()
            _media["token"] = r.json().get("token", "")
            _media["ts"] = time.time()
    return _media["token"]


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/t/{track_id}")
async def track(track_id: int, bitrate: int = 320):
    if track_id < 1 or not 64 <= bitrate <= 320:
        raise HTTPException(400, "invalid track or bitrate")
    CACHE.mkdir(parents=True, exist_ok=True)
    key = f"{track_id}-{bitrate}"
    path = CACHE / f"{key}.mp3"
    async with _cache_locks.setdefault(key, asyncio.Lock()):
        if not path.exists():
            temporary = path.with_suffix(".part")
            try:
                token = await _media_token()
                url = f"{API}/api/tracks/{track_id}/transcode?format=mp3&bitrate={bitrate}&token={token}"
                async with httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0), follow_redirects=True) as client:
                    async with client.stream("GET", url, headers=_headers()) as response:
                        if response.status_code >= 400:
                            raise HTTPException(response.status_code, "upstream refused")
                        with temporary.open("wb") as target:
                            async for chunk in response.aiter_bytes(65536):
                                target.write(chunk)
                if not temporary.stat().st_size:
                    raise HTTPException(502, "empty upstream track")
                temporary.replace(path)
            except HTTPException:
                raise
            except httpx.HTTPError as e:
                raise HTTPException(502, f"upstream error: {e}")
            finally:
                temporary.unlink(missing_ok=True)
        path.touch()
        files = sorted(CACHE.glob("*.mp3"), key=lambda item: item.stat().st_mtime)
        total = sum(item.stat().st_size for item in files)
        for item in files:
            if total <= CACHE_LIMIT:
                break
            if item != path:
                total -= item.stat().st_size
                item.unlink(missing_ok=True)
    # FileResponse обслуживает Range и Content-Length: GStreamer может точно
    # перейти на сохранённый OffsetMs, чего не позволял поток без размера.
    return FileResponse(path, media_type="audio/mpeg")


@app.get("/r/{station_id}")
async def radio(station_id: str):
    """Поток интернет-радио ЗГПД (без TLS для старого плеера станции)."""
    url = f"{API}/api/radio/stream/{station_id}"
    client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0), follow_redirects=True)
    try:
        req = client.build_request("GET", url, headers=_headers())
        resp = await client.send(req, stream=True)
    except Exception as e:  # noqa: BLE001
        await client.aclose()
        raise HTTPException(502, f"upstream error: {e}")
    if resp.status_code >= 400:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(resp.status_code, "upstream refused")

    async def body():
        try:
            async for chunk in resp.aiter_raw(65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(body(), media_type="audio/mpeg")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8085, log_level="info")
