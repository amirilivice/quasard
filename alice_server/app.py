from __future__ import annotations

import asyncio
import uuid
import logging

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse

from .config import Config
from .http_api import HostPrefixMiddleware, build_router, fallback
from .store import Store
from .uniproxy import Services, UniproxySession

log = logging.getLogger("app")


def create_app(cfg: Config) -> HostPrefixMiddleware:
    store = Store(cfg)
    svc = Services(cfg)
    app = FastAPI(title="Alice backend emulator", docs_url="/_docs", redoc_url=None, openapi_url="/_openapi.json")
    app.state.svc = svc
    app.state.store = store

    _INTERNAL = ("/_status", "/_say", "/_directive", "/_listen", "/_cancel", "/_music")

    @app.middleware("http")
    async def loopback_only(request: Request, call_next):
        # Служебные эндпоинты (wake, отладка) доступны только с локальной машины.
        if request.url.path.startswith(_INTERNAL):
            host = request.client.host if request.client else ""
            proxied = bool(request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for"))
            if proxied or host not in ("127.0.0.1", "::1", "testclient"):
                return JSONResponse({"status": "error", "error": "эндпоинт только локальный"}, status_code=403)
        return await call_next(request)

    class _QuietSubscribe(logging.Filter):
        """Станция каждые ~25 с повторяет /v2/subscribe/websocket — не топим журнал.
        Печатают uvicorn.error (отказ handshake), uvicorn.access и websockets.server
        («connection rejected (403 ...)» — без пути, только отказные строки глушим)."""

        def filter(self, record: logging.LogRecord) -> bool:
            message = record.getMessage()
            return ("/v2/subscribe/websocket" not in message
                    and not message.startswith("connection rejected (403"))

    for logger_name in ("uvicorn.access", "uvicorn.error", "websockets.server"):
        logger = logging.getLogger(logger_name)
        if not any(isinstance(f, _QuietSubscribe) for f in logger.filters):
            logger.addFilter(_QuietSubscribe())

    @app.on_event("startup")
    async def _warmup() -> None:
        # модели ASR и TTS грузятся в фоне, чтобы HTTP поднялся сразу.
        # startup срабатывает на каждый uvicorn-сервер (80 и 443) — грузим один раз
        if getattr(app.state, "warmed", False):
            return
        app.state.warmed = True
        svc.assistant.start()
        loop = asyncio.get_running_loop()
        for name, fn in (("ASR", svc.recognizer.load), ("TTS", svc.tts.load)):
            fut = loop.run_in_executor(None, fn)
            fut.add_done_callback(lambda f, n=name: f.exception() and log.error(
                "Не удалось загрузить %s: %r", n, f.exception(), exc_info=f.exception()))

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        await svc.close_connections()
        await svc.assistant.close()

    @app.websocket("/uni.ws")
    async def uni_ws(ws: WebSocket) -> None:
        await ws.accept()
        await UniproxySession(ws, svc).run()

    # --- служебное API для отладки
    @app.get("/_status")
    async def status():
        return {
            "devices": [{k: d[k] for k in ("id", "name", "platform") if k in d} for d in store.known_devices()],
            "connections": {k: len(v) for k, v in svc.connections.items()},
        }

    @app.post("/_say/{device_id}")
    async def say(device_id: str, body: dict):
        """Поставить объявление в очередь с подтверждением воспроизведения от станции."""
        conns = svc.connections.get(device_id) or set()
        if not conns:
            return {"status": "error", "error": "станция не подключена"}
        text = str(body.get("text", "")).strip()
        if not 1 <= len(text) <= 2000:
            return {"status": "error", "error": "текст должен содержать от 1 до 2000 символов"}
        token = svc.assistant.store.enqueue(device_id, text)
        return {"status": "queued", "delivery_id": token}

    @app.post("/_directive/{device_id}")
    async def directive(device_id: str, body: dict):
        """Отправить станции произвольную client_action-директиву (отладка плеера)."""
        conns = svc.connections.get(device_id) or set()
        if not conns:
            return {"status": "error", "error": "станция не подключена"}
        sess = next(iter(conns))
        name = body.get("name", "")
        payload = body.get("payload") or {}
        sub = body.get("sub_name")
        d = {"name": name, "type": "client_action", "payload": payload, "is_led_silent": True}
        if sub:
            d["sub_name"] = sub
        await sess.speak_directives([d])
        return {"status": "ok", "sent": d}

    @app.post("/_listen/{device_id}")
    async def start_listening(device_id: str):
        """Открыть диалог на станции без «Алисы» (для своего wake-word)."""
        from .station_cli import send as cli_send

        conns = svc.connections.get(device_id) or set()
        if not conns:
            return {"status": "error", "error": "станция не подключена"}
        previous = {req.ref for sess in conns for req in sess._voice.values()}
        if not await cli_send("listen"):
            return {"status": "error", "error": "команда CLI не выполнена"}
        # Код 0 у CLI не подтверждает открытый микрофон: ждём новый запрос
        # и декодированные аудиокадры именно от этой станции.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3
        while loop.time() < deadline:
            for sess in svc.connections.get(device_id) or ():
                for req in sess._voice.values():
                    if req.ref not in previous and not req.finalized and req.decoder.pcm.size:
                        sess.mark_wake(req)
                        return {"status": "ok", "request_id": req.request_id}
            await asyncio.sleep(0.05)
        return {"status": "error", "error": "станция не начала передачу аудио"}

    @app.post("/_cancel/{device_id}")
    async def cancel_listening(device_id: str):
        """Остановить ответ и закрыть микрофон до следующей активации."""
        from .station_cli import send as cli_send
        svc.assistant.stop(device_id)

        conns = tuple(svc.connections.get(device_id) or ())
        if not conns:
            return {"status": "error", "error": "станция не подключена"}
        await asyncio.gather(*(sess.cancel_dialog() for sess in conns))
        if not await cli_send("cancel"):
            return {"status": "error", "error": "команда отмены CLI не выполнена"}
        return {"status": "ok"}

    @app.post("/_music/{device_id}")
    async def music_now(device_id: str, body: dict):
        """Запустить музыку на станции без голоса (отладка)."""
        conns = svc.connections.get(device_id) or set()
        if not conns:
            return {"status": "error", "error": "станция не подключена"}
        try:
            sess = next(iter(conns))
            action = body.get("action")
            if action == "status":
                return {"status": "ok", "player": svc.music.player_states.get(device_id) or {}}
            if action in ("pause", "resume"):
                method = svc.music.pause_directives if action == "pause" else svc.music.resume_directives
                directives = await method(device_id, str(uuid.uuid4()))
                if directives:
                    await sess.speak_directives(directives)
                return {"status": "ok", "action": action}
            if action is not None:
                return {"status": "error", "error": "неизвестное действие"}
            q = body.get("q", "")
            session = await (svc.music.start_wave(device_id) if q in ("", "волна")
                             else svc.music.start_search(device_id, q))
            if session is None:
                return {"status": "error", "error": "ничего не нашлось"}
            track = await svc.music.step(device_id, 1)
            if track is None:
                return {"status": "error", "error": "пустая очередь"}
            rid = str(uuid.uuid4())
            directives = await svc.music.play_directives(device_id, rid, track)
            await sess.speak_directives(directives)
            return {"status": "ok", "track": f"{track.artists} — {track.title}", "queue": len(session.queue)}
        except Exception as exc:
            return {"status": "error", "error": "ошибка музыки: " + type(exc).__name__}

    from .assistant_panel import router as assistant_router
    app.include_router(assistant_router(svc.assistant))
    app.include_router(build_router(cfg, store))
    app.add_api_route("/{path:path}", fallback, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    return HostPrefixMiddleware(app)
