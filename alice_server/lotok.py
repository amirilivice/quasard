"""Очистка лотка через его штатный API и отдельную сервисную учётную запись."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
from .phrases import strip_wake_word


def match(text: str) -> bool:
    text = " ".join(re.sub(r"[^\w\s]", " ", strip_wake_word(text).lower().replace("ё", "е")).split())
    text = re.sub(r"^алиса\s+", "", text)
    return re.fullmatch(
        r"(?:убери|почисти|очисти)\s+лоток(?: пожалуйста)?|"
        r"(?:запусти|начни)\s+(?:уборку|очистку)\s+лотка(?: пожалуйста)?", text
    ) is not None


class Lotok:
    def __init__(self) -> None:
        self.account = Path(os.environ.get("LOTOK_ACCOUNT", "/opt/kolonka/home/lotok-account.json"))

    async def _request(self, method: str, path: str, body=None) -> dict:
        cfg = json.loads(self.account.read_text())
        async with httpx.AsyncClient(base_url=cfg["base_url"], timeout=20) as client:
            response = await client.request(
                method, path, json=body, headers={"Authorization": "Bearer " + cfg["token"]}
            )
            if response.status_code == 401:
                login = await client.post("/auth/login", json={
                    "username": cfg["username"], "password": cfg["password"],
                })
                login.raise_for_status()
                cfg["token"] = login.json()["token"]
                temporary = self.account.with_suffix(".new")
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as file:
                    json.dump(cfg, file)
                temporary.replace(self.account)
                response = await client.request(
                    method, path, json=body, headers={"Authorization": "Bearer " + cfg["token"]}
                )
            data = response.json()
            if response.is_error:
                raise RuntimeError(data.get("detail") or
                                   (data.get("error") or {}).get("message") or "Лоток не ответил.")
            return data

    async def clean(self) -> str:
        try:
            state = await self._request("GET", "/device")
            if state.get("state") == "cleaning":
                return "Лоток уже убирается."
            action = next((a for a in state.get("actions", []) if a.get("id") == "start_clean_up"), None)
            if not action or not action.get("enabled"):
                return (action or {}).get("reason") or "Сейчас очистка лотка недоступна."
            serial = state["serial"]
            result = await self._request(
                "POST", f"/devices/{serial}/actions", {"action": "start_clean_up"}
            )
            record = result["action"]
            deadline = time.monotonic() + 10
            while record.get("phase") == "sending" and time.monotonic() < deadline:
                await asyncio.sleep(0.25)
                record = await self._request("GET", f"/devices/{serial}/actions/{record['id']}")
            if record.get("phase") == "failed":
                return record.get("message") or "Не получилось запустить очистку лотка."
            if record.get("phase") in ("accepted", "running", "completed") and record.get("confirmed"):
                return "Начинаю очистку лотка."
            return "Команда отправлена, но лоток пока не подтвердил запуск."
        except RuntimeError as exc:
            return str(exc)
        except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
            return "Не удалось связаться с лотком. Попробуй ещё раз."
