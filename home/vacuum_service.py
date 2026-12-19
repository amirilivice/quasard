"""Roborock на localhost:9086, в отдельном окружении от голосового моста."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from roborock.data.containers import UserData
from roborock.devices.device_manager import UserParams, create_device_manager

log = logging.getLogger("kolonka.vacuum")
ACCOUNT = Path(os.environ.get("ROBOROCK_ACCOUNT", "/opt/kolonka/home/roborock-account.json"))
MODEL = "roborock.vacuum.a144"
ALIASES = {
    "коридор": "коридор", "кабинет": "кабинет", "прихожая": "прихожая",
    "прихожую": "прихожая", "кухня": "кухня", "кухню": "кухня",
    "спальня": "спальня", "спальню": "спальня", "гостиная": "гостиная", "гостиную": "гостиная",
}


def room_name(name: str) -> str | None:
    normalized = re.sub(r"\d+$", "", name.strip().lower().replace("ё", "е")).strip()
    return ALIASES.get(normalized)


class CleanRequest(BaseModel):
    room: Literal["коридор", "кабинет", "прихожая", "кухня", "спальня", "гостиная", "все"]
    mode: Literal["vacuum", "mop"]


class Controller:
    def __init__(self) -> None:
        self.manager = None
        self.device = None
        self.rooms: dict[str, int] = {}
        self.map_id = None
        self.lock = asyncio.Lock()

    async def connect(self) -> None:
        cfg = json.loads(ACCOUNT.read_text())
        self.manager = await create_device_manager(UserParams(
            username=cfg["username"], user_data=UserData.from_dict(cfg["user_data"]),
            base_url=cfg.get("base_url"),
        ))
        devices = [d for d in await self.manager.get_devices()
                   if d.product.model == MODEL and (not cfg.get("duid") or d.duid == cfg["duid"])]
        if len(devices) != 1:
            raise RuntimeError("Нужно однозначно выбрать Roborock Saros 10R в настройках.")
        self.device = devices[0]
        await self.refresh_rooms()
        log.info("Подключён %s; комнаты: %s", self.device.name, self.rooms)

    async def refresh_rooms(self) -> None:
        properties = self.device.v1_properties
        await properties.maps.refresh()
        await properties.rooms.refresh()
        mapped = {}
        for room in properties.rooms.rooms:
            name = room_name(room.raw_name or "")
            if name is None:
                continue
            if name in mapped:
                raise ValueError(f"На карте несколько комнат с именем «{name}».")
            mapped[name] = room.segment_id
        if not mapped:
            raise ValueError("Пылесос пока не отдал карту комнат. Повтори команду после завершения подготовки.")
        self.rooms = mapped
        self.map_id = properties.maps.current_map

    async def status(self) -> dict:
        await self.device.v1_properties.status.refresh()
        state = self.device.v1_properties.status
        return {
            "name": self.device.name, "model": self.device.product.model,
            "local": self.device.is_local_connected, "battery": state.battery,
            "state": state.state_name, "mode": state.current_cleaning_mode_name,
            "map": self.map_id, "rooms": self.rooms,
        }

    async def clean(self, request: CleanRequest) -> dict:
        async with self.lock:
            # Карта и имена читаются с устройства. Не используем угаданные номера
            # сегментов и не подменяем неизвестную комнату уборкой всей квартиры.
            await self.refresh_rooms()
            segment = self.rooms.get(request.room)
            if segment is None and request.room != "все":
                raise ValueError(f"Комната «{request.room}» не найдена на текущей карте пылесоса.")
            properties = self.device.v1_properties
            await properties.status.set_cleaning_mode(request.mode)
            await properties.status.refresh()
            if properties.status.current_cleaning_mode_name != request.mode:
                raise ValueError("Пылесос не подтвердил выбранный режим уборки. Уборка не запущена.")
            if request.room == "все":
                await properties.command.send("app_start")
            else:
                await properties.rooms.clean_segments([segment])
            log.info("Уборка: комната=%s segment=%s режим=%s", request.room, segment, request.mode)
            return {"status": "ok", "room": request.room, "segment_id": segment,
                    "map": self.map_id, "mode": request.mode}

    async def close(self) -> None:
        if self.manager is not None:
            await self.manager.close()

    async def control(self, action: str) -> dict:
        command = {"pause": "app_pause", "stop": "app_stop", "resume": "app_start", "dock": "app_charge"}[action]
        async with self.lock:
            if action == "resume":
                await self.device.v1_properties.status.refresh()
                if self.device.v1_properties.status.state_name != "paused":
                    raise ValueError("У пылесоса нет приостановленной уборки. Назови комнату для новой уборки.")
            await self.device.v1_properties.command.send(command)
            log.info("Управление пылесосом: %s", command)
        return {"status": "ok", "action": action}


controller = Controller()


@asynccontextmanager
async def lifespan(app):
    try:
        await controller.connect()
        yield
    finally:
        await controller.close()


app = FastAPI(lifespan=lifespan)


@app.get("/status")
async def status():
    return await controller.status()


@app.post("/clean")
async def clean(request: CleanRequest):
    try:
        return await controller.clean(request)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        log.exception("Ошибка команды уборки")
        raise HTTPException(503, "Пылесос не ответил. Уборку подтвердить не удалось.") from exc


@app.post("/pause")
async def pause():
    return await control("pause")


async def control(action: str):
    try:
        return await controller.control(action)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        log.exception("Ошибка управления пылесосом: %s", action)
        raise HTTPException(503, "Пылесос не подтвердил команду. Попробуй ещё раз.") from exc


@app.post("/stop")
async def stop():
    return await control("stop")


@app.post("/resume")
async def resume():
    return await control("resume")


@app.post("/dock")
async def dock():
    return await control("dock")
