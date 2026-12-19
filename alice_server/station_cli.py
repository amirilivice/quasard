"""Управление колонкой через её собственный CLI (`q cli`) по SSH.

В прошивке 1.324 есть два плеера: наш audio_play уходит в новый AudioPlayerCapability,
а директива player_pause маршрутизируется в легаси-плеер и ничего не делает. Зато
локальный CLI maind умеет управлять тем самым плеером:
  o — пауза, p — плей/пауза, n — следующий, l — предыдущий, s — начать диалог.
"""

from __future__ import annotations

import asyncio
import json
import logging

log = logging.getLogger("station_cli")

SSH_KEY = "/opt/kolonka/station_ed25519"
HOST = "root@192.168.200.57"
PORT = "2222"
CLI = "/system/vendor/quasar/q"

_CMD = {
    "pause": "o",
    "toggle": "p",
    "next": "n",
    "prev": "l",
    "listen": "s",
    "cancel": "c",
}


async def send_text(text: str) -> bool:
    """Создать настоящий TextInput с refMessageId; пустой ref прошивка игнорирует."""
    if not isinstance(text, str) or not 1 <= len(text) <= 2000 or any(ord(c) < 32 for c in text):
        return False
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", 9087), .5)
        writer.write(json.dumps({"command": "q", "text": text}, ensure_ascii=False).encode() + b"\n")
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), 3)).get("status") == "ok"
    except (OSError, ValueError, asyncio.TimeoutError):
        return False
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()


async def send(name: str) -> bool:
    key = _CMD.get(name)
    if not key:
        return False
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", 9087), 0.3)
        writer.write(json.dumps({"command": key}).encode() + b"\n")
        await writer.drain()
        reply = await asyncio.wait_for(reader.readline(), 2.5)
        if json.loads(reply).get("status") == "ok":
            log.info("station_cli: %s (%s), постоянное соединение", name, key)
            return True
    except (OSError, ValueError, asyncio.TimeoutError):
        pass
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
    remote = (
        "export LD_LIBRARY_PATH=/system/vendor/quasar/libs; "
        # CLI подключается к endpoint асинхронно. Немедленный x завершает его
        # раньше отправки команды, хотя процесс возвращает код 0.
        f"{{ sleep 0.25; printf '%s\\n' '{key}'; sleep 0.75; printf '%s\\n' x; }} "
        f"| {CLI} cli > /dev/null 2>&1"
    )
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-i", SSH_KEY, "-p", PORT,
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", HOST, remote,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=12)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("station_cli: таймаут команды %s", name)
        return False
    log.info("station_cli: %s (%s) rc=%s", name, key, proc.returncode)
    return proc.returncode == 0
