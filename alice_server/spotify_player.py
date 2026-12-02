"""Клиент Spotify Connect на этом же компьютере, управление через Web API."""
from __future__ import annotations

import asyncio
import socket
from urllib.parse import urlencode

from .config import SpotifyCfg
from .spotify_library import SpotifyLibrary


class SpotifyPlayer:
    def __init__(self, cfg: SpotifyCfg, library: SpotifyLibrary) -> None:
        self.cfg = cfg
        self.library = library
        self.device_name = cfg.device.strip() or socket.gethostname()
        self._start_lock = asyncio.Lock()
        self._toggle_lock = asyncio.Lock()

    async def _device(self) -> dict | None:
        devices = (await self.library._api("/me/player/devices")).get("devices") or []
        return next((device for device in devices if device.get("name") == self.device_name
                     and device.get("id") and not device.get("is_restricted")), None)

    async def _run(self, command: list[str]) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *command, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise RuntimeError("Не удалось запустить команду клиента Spotify.") from None
        try:
            async with asyncio.timeout(15):
                if await proc.wait():
                    raise RuntimeError("Команда клиента Spotify завершилась с ошибкой.")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def _wait_device(self) -> dict | None:
        deadline = asyncio.get_running_loop().time() + 15
        while True:
            if device := await self._device():
                return device
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.5)

    async def _ensure_device(self) -> dict:
        if device := await self._device():
            return device
        if not (self.cfg.start_cmd or self.cfg.restart_cmd):
            raise RuntimeError("Spotify недоступен.")
        async with self._start_lock:
            if device := await self._device():
                return device
            if self.cfg.start_cmd:
                try:
                    await self._run(self.cfg.start_cmd)
                except (RuntimeError, TimeoutError):
                    if not self.cfg.restart_cmd:
                        raise
                else:
                    if device := await self._wait_device():
                        return device
            if self.cfg.restart_cmd:
                await self._run(self.cfg.restart_cmd)
                if device := await self._wait_device():
                    return device
            raise RuntimeError("Spotify недоступен.")

    async def restart(self) -> None:
        if not self.cfg.restart_cmd:
            raise RuntimeError("Команда перезапуска Spotify не настроена.")
        async with self._start_lock:
            await self._run(self.cfg.restart_cmd)
            if not await self._wait_device():
                raise RuntimeError("Spotify недоступен.")

    async def _player(self, action: str, method: str = "PUT", body: dict | None = None, **params: str) -> None:
        device = await self._ensure_device()
        for attempt in range(2):
            path = f"/me/player/{action}?" + urlencode({"device_id": device["id"], **params})
            try:
                await self.library._api(path, method, body)
                return
            except RuntimeError as exc:
                reason = str(exc).lower()
                if body is None and action in ("play", "pause") and "restriction violated" in reason:
                    return
                if attempt or ("spotify api 404" not in reason and "no active device" not in reason):
                    raise
                device = await self._ensure_device()
                if action != "play" and action != "pause" and not device.get("is_active"):
                    await self.library._api("/me/player", "PUT", {"device_ids": [device["id"]], "play": False})

    async def status(self) -> dict | None:
        player = await self.library._api("/me/player")
        device = player.get("device") or {}
        if device.get("name") != self.device_name:
            return {"paused": True} if await self._device() else None
        item = player.get("item") or {}
        artists = item.get("artists") or []
        return {
            "title": item.get("name") or "",
            "artist": (artists[0] or {}).get("name", "") if artists else "",
            "uri": item.get("uri") or "",
            "context": (player.get("context") or {}).get("uri") or "",
            "paused": not bool(player.get("is_playing")),
        }

    async def play_uri(self, uri: str) -> None:
        if uri.startswith("spotify:track:"):
            await self.play_uris([uri])
        else:
            await self._player("play", body={"context_uri": uri})

    async def play_uris(self, uris: list[str]) -> None:
        await self._player("play", body={"uris": uris})

    async def shuffle(self, enabled: bool) -> None:
        await self._player("shuffle", state=str(enabled).lower())

    async def set_repeat(self, state: str) -> None:
        await self._player("repeat", state=state)

    async def like_current(self, like: bool) -> None:
        uri = (await self.status() or {}).get("uri", "")
        if not uri.startswith("spotify:track:"):
            raise RuntimeError("У клиента Spotify нет текущего трека.")
        # Для записи в медиатеку используем /me/library вместо прежнего PUT /me/tracks.
        await self.library._api("/me/library?" + urlencode({"uris": uri}), "PUT" if like else "DELETE")

    async def command(self, action: str) -> None:
        endpoint, method = {
            "pause": ("pause", "PUT"), "resume": ("play", "PUT"),
            "next": ("next", "POST"), "prev": ("previous", "POST"),
        }[action]
        await self._player(endpoint, method)

    async def toggle(self) -> None:
        async with self._toggle_lock:
            status = await self.status()
            await self.command("pause" if status and not status["paused"] else "resume")
