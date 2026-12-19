"""Постоянное соединение с q cli: команда не ждёт нового SSH и запуска CLI."""
from __future__ import annotations

import asyncio
import json
import logging

log = logging.getLogger("kolonka.cli")
ALLOWED = frozenset("opnlscq")


class StationCLI:
    def __init__(self):
        self.proc = None
        self.ready = asyncio.Event()
        self.lock = asyncio.Lock()

    async def run(self):
        while True:
            self.ready.clear()
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    "ssh", "-i", "/opt/kolonka/station_ed25519", "-p", "2222",
                    "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                    "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
                    "root@192.168.200.57",
                    "export LD_LIBRARY_PATH=/system/vendor/quasar/libs; exec /system/vendor/quasar/q cli",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                while line := await self.proc.stdout.readline():
                    if b"endpoint removed" in line:
                        self.ready.clear()
                    if b"endpoint added" in line:
                        self.ready.set()
                        log.info("CLI готов")
                await self.proc.wait()
            except Exception:
                log.exception("Соединение CLI прервано")
            finally:
                self.ready.clear()
                if self.proc and self.proc.returncode is None:
                    self.proc.kill()
                    await self.proc.wait()
            await asyncio.sleep(1)

    async def client(self, reader, writer):
        try:
            data = await asyncio.wait_for(reader.readline(), 2)
            request = json.loads(data)
            command = request.get("command")
            if command not in ALLOWED:
                raise ValueError("unknown command")
            text = request.get("text", "")
            if command == "q" and (not isinstance(text, str) or not 1 <= len(text) <= 2000
                                   or any(ord(c) < 32 for c in text)):
                raise ValueError("invalid text")
            async with self.lock:
                await asyncio.wait_for(self.ready.wait(), 2)
                self.proc.stdin.write((command + "\n").encode())
                await self.proc.stdin.drain()
                if command == "q":
                    # q переключает CLI на чтение строки запроса.
                    await asyncio.sleep(.08)
                    self.proc.stdin.write((text + "\n").encode())
                    await self.proc.stdin.drain()
            result = {"status": "ok"}
        except Exception:
            result = {"status": "error"}
        writer.write(json.dumps(result).encode() + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()


async def main():
    cli = StationCLI()
    reconnect = asyncio.create_task(cli.run())
    try:
        server = await asyncio.start_server(cli.client, "127.0.0.1", 9087)
        async with server:
            await server.serve_forever()
    finally:
        reconnect.cancel()
        await asyncio.gather(reconnect, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
