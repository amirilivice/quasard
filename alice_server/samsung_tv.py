"""Включение Samsung по LAN и запуск установленного Emby."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import socket
import ssl
import tempfile
import threading
from xml.etree import ElementTree as ET
from pathlib import Path
from urllib.parse import urlencode

import httpx
import websockets


log = logging.getLogger("samsung_tv")
_account_lock = threading.RLock()


def update_private(path: Path, changes: dict) -> None:
    with _account_lock:
        cfg = json.loads(path.read_text())
        cfg.update(changes)
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(cfg, file, ensure_ascii=False)
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)


class SamsungTV:
    def __init__(self, account: Path):
        self.account = account

    async def _render(self, action: str, argument: str = "", value: int = 0) -> dict:
        if action not in ("GetVolume", "SetVolume", "GetMute", "SetMute"):
            raise ValueError("unsupported sound action")
        cfg = json.loads(self.account.read_text())
        service = "urn:schemas-upnp-org:service:RenderingControl:1"
        extra = f"<{argument}>{int(value)}</{argument}>" if argument else ""
        body = (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                f'<u:{action} xmlns:u="{service}"><InstanceID>0</InstanceID>'
                f'<Channel>Master</Channel>{extra}</u:{action}></s:Body></s:Envelope>')
        async with httpx.AsyncClient(timeout=3) as client:
            response = await client.post(f"http://{cfg['tv_ip']}:9197/upnp/control/RenderingControl1",
                content=body, headers={"Content-Type": 'text/xml; charset="utf-8"',
                                       "SOAPAction": f'"{service}#{action}"'})
            response.raise_for_status()
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as exc:
            raise RuntimeError("Телевизор прислал непонятный ответ при управлении звуком.") from exc
        values = {e.tag.rsplit("}", 1)[-1]: e.text for e in root.iter()}
        if "Fault" in values:
            raise RuntimeError("Телевизор не подтвердил управление звуком.")
        return values

    async def sound(self, action: str, value: float = 0) -> int | bool:
        if action in ("mute", "unmute"):
            desired = action == "mute"
            await self._render("SetMute", "DesiredMute", int(desired))
            reported = str((await self._render("GetMute")).get("CurrentMute") or "").lower()
            if reported not in ("0", "1", "true", "false"):
                raise RuntimeError("Телевизор не сообщил состояние звука.")
            current = reported in ("1", "true")
            if current != desired:
                raise RuntimeError("Телевизор не подтвердил изменение звука.")
            return current
        try:
            current = int((await self._render("GetVolume")).get("CurrentVolume"))
        except (ValueError, TypeError) as exc:
            raise RuntimeError("Телевизор не сообщил уровень громкости.") from exc
        if action == "volume_get":
            return current
        target = int(value) if action == "volume" else min(100, max(0, current + (5 if action == "louder" else -5)))
        if not 0 <= target <= 100:
            raise RuntimeError("Громкость телевизора можно выбрать от нуля до ста.")
        await self._render("SetVolume", "DesiredVolume", target)
        try:
            actual = int((await self._render("GetVolume")).get("CurrentVolume"))
        except (ValueError, TypeError) as exc:
            raise RuntimeError("Телевизор не сообщил уровень громкости.") from exc
        if actual != target:
            raise RuntimeError("Телевизор не подтвердил изменение громкости.")
        return actual

    async def power_state(self) -> str | None:
        cfg = json.loads(self.account.read_text())
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                result = await client.get(f"http://{cfg['tv_ip']}:8001/api/v2/")
                return result.json().get("device", {}).get("PowerState")
        except (httpx.HTTPError, ValueError):
            return None

    async def power_on(self, *, awake: bool | None = None):
        if awake is None:
            awake = await self.power_state() == "on"
        if awake:
            return
        await self.wake()
        # WOL и загрузка сетевого API опережают включение экрана. Toggle в этот
        # момент может снова выключить уже просыпающийся ТВ. Включение выполняет
        # только WOL; при необходимости повторяем пакет, не переключая питание.
        await asyncio.sleep(1)
        # Не больше ~8 секунд ожидания: молчаливая полуминутная пауза хуже честной ошибки.
        for attempt in range(7):
            state = await self.power_state()
            if state == "on":
                return
            if attempt % 3 == 2:
                await self.wake()
            await asyncio.sleep(1)
        raise RuntimeError("Телевизор не ответил и не подтвердил включение. Проверь питание и сеть телевизора.")

    async def wake(self):
        cfg = json.loads(self.account.read_text())
        mac = bytes.fromhex(cfg["tv_mac"].replace(":", ""))
        packet = b"\xff" * 6 + mac * 16
        broadcast = cfg["tv_ip"].rsplit(".", 1)[0] + ".255"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for _ in range(3):
                for port in (7, 9):
                    sock.sendto(packet, (broadcast, port))
                await asyncio.sleep(.2)

    async def remote(self, commands: list[dict]):
        cfg = json.loads(self.account.read_text())
        query = {"name": base64.b64encode(b"Kolonka").decode()}
        if cfg.get("tv_token"):
            query["token"] = cfg["tv_token"]
        url = f"wss://{cfg['tv_ip']}:8002/api/v2/channels/samsung.remote.control?{urlencode(query)}"
        async with websockets.connect(url, ssl=ssl._create_unverified_context(), open_timeout=5) as ws:
            for _ in range(8):
                event = json.loads(await asyncio.wait_for(ws.recv(), 12))
                if event.get("event") == "ms.channel.connect":
                    token = (event.get("data") or {}).get("token")
                    if token:
                        update_private(self.account, {"tv_token": token})
                    break
                if event.get("event") in ("ms.channel.unauthorized", "ms.channel.timeOut"):
                    raise RuntimeError("Разреши пульт «Kolonka» на экране телевизора.")
            else:
                raise RuntimeError("Телевизор не подтвердил подключение пульта.")
            for command in commands:
                await ws.send(json.dumps(command))
                await asyncio.sleep(.3)

    @staticmethod
    def key(key: str) -> dict:
        return {"method": "ms.remote.control", "params": {
            "Cmd": "Click", "DataOfCmd": key, "Option": "false", "TypeOfRemote": "SendRemoteKey",
        }}

    async def _app_visible(self, client, url) -> bool:
        try:
            response = await client.get(url)
            response.raise_for_status()
            status = response.json()
            return isinstance(status, dict) and status.get("visible") is True
        except (httpx.HTTPError, ValueError):
            return False

    async def _wait_app_visible(self, client, url) -> bool:
        for _ in range(3):
            await asyncio.sleep(1)
            if await self._app_visible(client, url):
                return True
        return False

    async def _launch_emby_remote(self, app_id: str, action_type: str):
        command = {"method": "ms.channel.emit", "params": {
            "event": "ed.apps.launch", "to": "host",
            "data": {"action_type": action_type, "appId": app_id, "metaTag": ""},
        }}
        await asyncio.wait_for(self.remote([command]), timeout=6)

    async def ensure_emby(self) -> bool:
        """Return False if Emby was already open, True after requesting launch."""
        cfg = json.loads(self.account.read_text())
        app_id = cfg.get("tv_app_id", "3201606009872")
        url = f"http://{cfg['tv_ip']}:8001/api/v2/applications/{app_id}"
        async with httpx.AsyncClient(timeout=2) as client:
            # A sleeping TV cannot report foreground apps. Do not spend a second
            # network timeout probing one before sending Wake-on-LAN.
            awake = await self.power_state() == "on"
            if awake and await self._app_visible(client, url):
                return False
            await self.power_on(awake=awake)
            if not awake and await self._app_visible(client, url):
                return True
            # Some TVs accept the socket message without actually opening the app.
            # Use the app's foreground status to decide whether to try another route.
            sent = False
            try:
                await self._launch_emby_remote(app_id, "NATIVE_LAUNCH")
                sent = True
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
                log.info("Emby native launch transport failed: %s", type(exc).__name__)
            if await self._wait_app_visible(client, url):
                return True
            try:
                response = await client.post(url)
                response.raise_for_status()
                sent = True
            except httpx.HTTPStatusError as exc:
                log.info("Emby REST launch rejected: HTTP %s", exc.response.status_code)
            except httpx.RequestError as exc:
                log.info("Emby REST launch transport failed: %s", type(exc).__name__)
            if await self._wait_app_visible(client, url):
                return True
            try:
                await self._launch_emby_remote(app_id, "DEEP_LINK")
                return True
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
                log.info("Emby deep link transport failed: %s", type(exc).__name__)
            if sent:
                # The TV status endpoint may lag, so also let Emby check for a new session.
                return True
        raise RuntimeError("Телевизор не принял команду открыть Emby.")

    async def power_off(self):
        state = await self.power_state()
        if state is None:
            # В глубоком ожидании сетевое API выключено. Не будим ТВ ради
            # команды выключения и не посылаем toggle в неизвестном состоянии.
            state = await self.power_state()
            if state is None:
                return False
        if state == "standby":
            return True
        if state != "on":
            raise RuntimeError("Телевизор не сообщил состояние питания.")
        await self.remote([self.key("KEY_POWER")])
        for _ in range(8):
            await asyncio.sleep(.5)
            if await self.power_state() in ("standby", None):
                return True
        raise RuntimeError("Телевизор не подтвердил выключение.")

    async def restart_emby(self):
        cfg = json.loads(self.account.read_text())
        app_id = cfg.get("tv_app_id", "3201606009872")
        async with httpx.AsyncClient(timeout=5) as client:
            url = f"http://{cfg['tv_ip']}:8001/api/v2/applications/{app_id}"
            (await client.delete(url)).raise_for_status()
            await asyncio.sleep(1)
            (await client.post(url)).raise_for_status()
