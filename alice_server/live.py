"""Голосовой режим GPT-Live. У каждой станции своя сессия WebSocket."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

import av
import numpy as np

from .audio import ASR_RATE
from .config import Config, LiveCfg

log = logging.getLogger("live")
# Отладочный журнал WebSocket содержит заголовок Authorization.
wire_log = logging.Logger("live.websocket", level=logging.CRITICAL + 1)
SESSION_URL = "wss://api.openai.com/v1/live/sessions"
RATE = 24000
TIME_BASE = Fraction(1, RATE)
SILENCE_INTERVAL = 0.1
SILENCE = bytes(int(RATE * 2 * SILENCE_INTERVAL))

MUSIC_THINKING = "Сервер выполняет музыкальную команду. Ничего не говори."
NO_TOOLS_PROMPT = ("Инструменты недоступны. Если для запроса нужен инструмент, "
                   "скажи, что сейчас не можешь выполнить действие.")
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


class LiveVoiceFx:
    """Фильтры и лимитер сохраняют состояние между фрагментами ответа."""

    def __init__(self, cfg: LiveCfg) -> None:
        self._graph: av.filter.Graph | None = None
        self._pts = 0
        if not cfg.fx:
            return
        try:
            graph = av.filter.Graph()
            node = graph.add_abuffer(sample_rate=RATE, format="s16", layout="mono", time_base=TIME_BASE)
            limit = 10 ** (cfg.fx_limit_db / 20)
            filters = (
                ("aformat", "sample_fmts=dbl"),
                ("highpass", f"f={cfg.fx_hp_hz}"),
                ("highshelf", f"f={cfg.fx_shelf_hz}:g={cfg.fx_shelf_db}"),
                ("equalizer", f"f={cfg.fx_presence_hz}:t=q:w=1:g={cfg.fx_presence_db}"),
                ("volume", f"{cfg.fx_gain_db}dB"),
                ("alimiter", f"limit={limit}:attack=5:release=50:level=disabled:latency=1"),
                ("aformat", f"sample_fmts=s16:sample_rates={RATE}:channel_layouts=mono"),
                ("abuffersink", None),
            )
            for name, args in filters:
                next_node = graph.add(name, args)
                node.link_to(next_node)
                node = next_node
            graph.configure()
            self._graph = graph
        except (av.error.FFmpegError, ValueError) as exc:
            log.warning("Live: голосовые фильтры недоступны, воспроизводим исходный PCM: %s", exc)

    def process(self, pcm: np.ndarray) -> np.ndarray:
        if self._graph is None or not pcm.size:
            return pcm
        frame = av.AudioFrame.from_ndarray(pcm.astype(np.int16, copy=False).reshape(1, -1),
                                          format="s16", layout="mono")
        frame.sample_rate = RATE
        frame.time_base = TIME_BASE
        frame.pts = self._pts
        self._pts += frame.samples
        self._graph.push(frame)
        return self._pull()

    def flush(self) -> np.ndarray:
        if self._graph is None or not self._pts:
            return np.empty(0, dtype=np.int16)
        self._graph.push(None)
        pcm = self._pull()
        self._graph = None
        return pcm

    def _pull(self) -> np.ndarray:
        chunks = []
        while True:
            try:
                chunks.append(self._graph.pull().to_ndarray().reshape(-1))
            except (av.error.BlockingIOError, av.error.EOFError):
                return np.concatenate(chunks) if chunks else np.empty(0, dtype=np.int16)


@dataclass(frozen=True)
class AudioDelta:
    pcm: np.ndarray
    speech: bool
    received_at: float


@dataclass(frozen=True)
class LiveDelegation:
    id: str
    received_at: float


@dataclass(eq=False)
class LiveTurn:
    session: LiveSession
    events: asyncio.Queue[AudioDelta | LiveDelegation | None] = field(
        default_factory=asyncio.Queue)
    delegations: set[str] = field(default_factory=set)
    input_parts: list[str] = field(default_factory=list)
    output_parts: list[str] = field(default_factory=list)
    input_start_ms: int | None = None
    has_speech: bool = False
    input_resampler: av.AudioResampler = field(
        default_factory=lambda: av.AudioResampler(format="s16", layout="mono", rate=RATE))

    @property
    def input_text(self) -> str:
        return "".join(self.input_parts).strip()

    @property
    def output_text(self) -> str:
        return "".join(self.output_parts).strip()


class LiveHistory:
    def __init__(self, limit: int) -> None:
        self.limit = max(0, limit)
        self._turns: dict[str, list[tuple[float, str, str]]] = {}

    def reset(self, device_id: str) -> None:
        self._turns.pop(device_id, None)

    def _recent(self, device_id: str) -> list[tuple[float, str, str]]:
        since = time.monotonic() - 300
        return [turn for turn in self._turns.get(device_id, ()) if turn[0] >= since]

    def remember(self, device_id: str, question: str, answer: str) -> None:
        if self.limit and question and answer:
            turns = self._recent(device_id)
            turns.append((time.monotonic(), question, answer))
            self._turns[device_id] = turns[-self.limit:]

    def input(self, device_id: str) -> list[dict]:
        messages = []
        for _, question, answer in self._recent(device_id):
            messages.append({"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": question}]})
            messages.append({"type": "message", "role": "assistant",
                             "content": [{"type": "output_text", "text": answer}]})
        return messages


class LiveSession:
    def __init__(self, manager: LiveManager, device_id: str) -> None:
        self.manager = manager
        self.cfg = manager.cfg.live
        self.device_id = device_id
        self.loop = asyncio.get_running_loop()
        self.started_at = self.loop.time()
        self.deadline = self.started_at + self.cfg.max_session_s
        self.usage_seconds = 0.0
        self.reason = ""
        self.turn: LiveTurn | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._pending: deque[bytes] = deque()
        self._silence = False
        self._sent_samples = 0
        self._speech_power = (32768 * 10 ** (self.cfg.speech_dbfs / 20)) ** 2
        self._opening: asyncio.Task | None = None
        self._ws = None
        self._send_lock = asyncio.Lock()
        self._idle: asyncio.TimerHandle | None = None
        self._task = asyncio.create_task(self._run())

    @property
    def alive(self) -> bool:
        return not self._stop.is_set()

    def begin_turn(self) -> LiveTurn:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self.stop_silence()
        self.turn = LiveTurn(self)
        return self.turn

    def append(self, pcm16_bytes: bytes) -> None:
        if self.alive and pcm16_bytes:
            self._pending.append(pcm16_bytes)
            self._wakeup.set()

    def append_float(self, pcm: np.ndarray) -> None:
        if not self.alive or self.turn is None or not pcm.size:
            return
        samples = (np.clip(pcm, -1.0, 1.0) * 32767).astype(np.int16)
        try:
            self.append(self._resample_input(self.turn, samples))
        except (ValueError, av.error.FFmpegError):
            self.request_close("input_audio_error")

    @staticmethod
    def _resample_input(turn: LiveTurn, samples: np.ndarray) -> bytes:
        frame = av.AudioFrame.from_ndarray(samples.astype(np.int16, copy=False).reshape(1, -1),
                                          format="s16", layout="mono")
        frame.sample_rate = ASR_RATE
        return b"".join(f.to_ndarray().astype("<i2", copy=False).tobytes()
                        for f in turn.input_resampler.resample(frame))

    def finish_input(self, turn: LiveTurn) -> None:
        if self.alive and self.turn is turn:
            try:
                frames = turn.input_resampler.resample(None)
            except (ValueError, av.error.FFmpegError):
                self.request_close("input_audio_error")
                return
            for frame in frames:
                self.append(frame.to_ndarray().astype("<i2", copy=False).tobytes())
            self.start_silence()

    def start_silence(self) -> None:
        self._silence = True
        self._wakeup.set()

    def stop_silence(self) -> None:
        self._silence = False
        self._wakeup.set()

    def finish_turn(self, turn: LiveTurn) -> None:
        if self.turn is not turn:
            return
        self.turn = None
        if self.alive:
            self.start_silence()
            self._idle = self.loop.call_later(self.cfg.idle_close_s, self.request_close, "idle")

    def request_close(self, reason: str) -> None:
        if not self.alive:
            return
        self.reason = reason
        self._stop.set()
        self._ready.set()
        if reason == "max_session":
            self.manager.expired.add(self.device_id)
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self._pending.clear()
        if self.turn is not None:
            self.turn.events.put_nowait(None)
        if self._opening is not None and not self._opening.done():
            self._opening.cancel()

    async def close(self, reason: str = "requested") -> None:
        self.request_close(reason)
        await asyncio.shield(self._task)

    async def _send(self, event: dict, *, closing: bool = False) -> bool:
        async with self._send_lock:
            if not closing and not self.alive:
                return False
            await self._ws.send(json.dumps(event, ensure_ascii=False))
            return True

    async def commentary(self, delegation_id: str, text: str) -> float | None:
        return await self._append_context("commentary", delegation_id, text)

    async def thinking(self, delegation_id: str, text: str) -> float | None:
        return await self._append_context("thinking", delegation_id, text)

    async def _append_context(self, kind: str, delegation_id: str, text: str) -> float | None:
        try:
            sent = await self._send({"type": f"session.{kind}.append", "event_id": str(uuid.uuid4()),
                                     "delegation_id": delegation_id, "content": text[:1500]})
        except Exception as exc:
            log.warning("Live: ошибка отправки %s device=%s (%s)", kind, self.device_id, type(exc).__name__)
            self.request_close("send_error")
            return None
        if sent:
            log.info("Live: %s отправлен device=%s id=%s", kind, self.device_id, delegation_id)
            return self.loop.time()
        return None

    async def _run(self) -> None:
        sender = receiver = None
        try:
            async with asyncio.timeout_at(self.deadline):
                if not self.alive:
                    return
                await self.manager.load_usage()
                if not self.alive:
                    return
                if self.manager.limit_reached():
                    self.request_close("daily_limit")
                    return
                self._opening = asyncio.create_task(self._connect())
                try:
                    key, start = await self._opening
                except asyncio.CancelledError:
                    if self.alive:
                        raise
                    return
                finally:
                    self._opening = None
                receiver = asyncio.create_task(self._receive(self._ws, key))
                await self._send(start)
                await self._ready.wait()
                if self.alive:
                    sender = asyncio.create_task(self._send_audio())
                    await self._stop.wait()
        except TimeoutError:
            if self.loop.time() >= self.deadline:
                self.request_close("max_session")
            else:
                log.warning("Live: истекло время подключения device=%s", self.device_id)
                self.request_close("connect_timeout")
        except Exception as exc:
            log.warning("Live: ошибка сессии device=%s (%s)", self.device_id, type(exc).__name__)
            self.request_close("connection_error")
        finally:
            self.request_close("shutdown")
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            try:
                if receiver is not None and not receiver.done():
                    async with asyncio.timeout(3):
                        await self._send({"type": "session.close"}, closing=True)
                        if not await asyncio.shield(receiver):
                            log.warning("Live: сокет закрыт без session.closed device=%s", self.device_id)
            except (TimeoutError, OSError):
                log.warning("Live: нет подтверждения закрытия device=%s", self.device_id)
            except Exception as exc:
                log.warning("Live: ошибка закрытия device=%s (%s)", self.device_id, type(exc).__name__)
            finally:
                if receiver is not None:
                    receiver.cancel()
                    await asyncio.gather(receiver, return_exceptions=True)
                try:
                    if self._ws is not None:
                        await self._ws.close()
                except Exception as exc:
                    log.warning("Live: ошибка закрытия сокета device=%s (%s)", self.device_id, type(exc).__name__)
                finally:
                    await self.manager.session_closed(self)

    async def _connect(self) -> tuple[str, dict]:
        from websockets.asyncio.client import connect

        key, prompt = await asyncio.to_thread(self.manager.read_credentials)
        now = datetime.now(self.manager.timezone)
        date_line = f"Сейчас: {WEEKDAYS[now.weekday()]} {now:%d.%m.%Y %H:%M}, часовой пояс {self.manager.timezone}."
        start = {
            "type": "session.start",
            "session": {
                "model": self.cfg.model,
                "instructions": f"{prompt}\n\n{date_line}",
                "audio": {"format": {"type": "audio/pcm", "rate": RATE},
                          "output": {"voice": {"id": self.cfg.voice_id} if self.cfg.voice_id else self.cfg.voice_name}},
                "store": False,
                "input": self.manager.history.input(self.device_id),
            },
        }
        if self.manager.tools:
            start["session"]["delegation"] = {
                "type": "client", "acknowledgement_delay_ms": max(0, min(800, self.cfg.ack_delay_ms)),
            }
        self._ws = await connect(SESSION_URL, additional_headers={"Authorization": f"Bearer {key}"},
                                 proxy=None, max_size=None, close_timeout=1, logger=wire_log)
        return key, start

    async def _send_audio(self) -> None:
        next_silence = 0.0
        try:
            while self.alive:
                self._wakeup.clear()
                if self._pending:
                    pcm = self._pending.popleft()
                    if self.turn is not None and self.turn.input_start_ms is None:
                        self.turn.input_start_ms = self._sent_samples * 1000 // RATE
                else:
                    if not self._silence:
                        await self._wakeup.wait()
                        continue
                    try:
                        async with asyncio.timeout_at(next_silence):
                            await self._wakeup.wait()
                        continue
                    except TimeoutError:
                        if self._pending or not self._silence or not self.alive:
                            continue
                        pcm = SILENCE
                self._sent_samples += len(pcm) // 2
                await self._send({"type": "session.input_audio.append", "audio": base64.b64encode(pcm).decode("ascii")})
                next_silence = self.loop.time() + SILENCE_INTERVAL
        except Exception as exc:
            log.warning("Live: ошибка отправки аудио device=%s (%s)", self.device_id, type(exc).__name__)
            self.request_close("send_error")

    async def _receive(self, ws, key: str) -> bool:
        reason = "socket_closed"
        try:
            async for raw in ws:
                event = json.loads(raw)
                kind = event.get("type")
                if kind in ("session.usage.updated", "session.closed"):
                    self.manager.update_usage(self, (event.get("usage") or {}).get("seconds"))
                if kind == "session.started":
                    log.info("Live: сессия открыта device=%s за %.0f мс",
                             self.device_id, (self.loop.time() - self.started_at) * 1000)
                    self._ready.set()
                elif kind == "session.closed":
                    reason = str(event.get("reason") or "server_closed").replace(key, "[REDACTED]")
                    return True
                elif kind == "error":
                    error = event.get("error") or {}
                    detail = " / ".join(str(error.get(name, "")) for name in ("code", "message"))
                    log.warning("Live: ошибка API device=%s: %.400s", self.device_id, detail.replace(key, "[REDACTED]"))
                    if not self._ready.is_set():
                        reason = "start_rejected"
                        return False
                elif self.alive and kind == "session.delegation.created" and self.manager.tools:
                    await self._receive_delegation(event.get("delegation") or {})
                elif self.alive:
                    self._receive_delta(kind, event)
        except Exception as exc:
            reason = "receive_error"
            log.warning("Live: ошибка приёма device=%s (%s)", self.device_id, type(exc).__name__)
        finally:
            self.request_close(reason)
        return False

    async def _receive_delegation(self, delegation: dict) -> None:
        if delegation.get("target") != "client" or not delegation.get("id"):
            return
        delegation_id = delegation["id"]
        turn = self.turn
        if turn is None:
            log.warning("Live: делегирование без активного хода device=%s id=%s", self.device_id, delegation_id)
            await self.thinking(delegation_id, "Запрос завершён. Ничего не говори.")
        elif delegation_id not in turn.delegations:
            turn.delegations.add(delegation_id)
            turn.events.put_nowait(LiveDelegation(delegation_id, self.loop.time()))

    def _receive_delta(self, kind: str | None, event: dict) -> None:
        turn = self.turn
        if turn is None or turn.input_start_ms is None:
            return
        if kind == "session.output_audio.delta":
            pcm = np.frombuffer(base64.b64decode(event["delta"], validate=True), dtype="<i2")
            if not pcm.size:
                return
            samples = pcm.astype(np.float32)
            speech = float(np.mean(samples * samples)) > self._speech_power
            if speech or turn.has_speech:
                turn.has_speech = True
                turn.events.put_nowait(AudioDelta(pcm, speech, self.loop.time()))
        elif kind == "session.input_transcript.delta" and event.get("end_ms", math.inf) > turn.input_start_ms:
            turn.input_parts.append(event["delta"])
        elif kind == "session.output_transcript.delta":
            turn.output_parts.append(event["delta"])


class LiveManager:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.tools = cfg.live.tools and (cfg.agent.enabled or cfg.spotify.enabled)
        self.timezone = ZoneInfo(cfg.device.timezone)
        self.history = LiveHistory(cfg.live.history_turns)
        self.expired: set[str] = set()
        self._sessions: dict[str, LiveSession] = {}
        self._usage_path = cfg.data_path / "live_usage.json"
        self._usage: dict[str, float] = {}
        self._usage_loaded = False
        self._usage_lock = asyncio.Lock()

    def get_or_open(self, device_id: str) -> LiveSession | None:
        session = self._sessions.get(device_id)
        if session is not None and session.alive and session.loop.time() >= session.deadline:
            session.request_close("max_session")
        if device_id in self.expired:
            self.expired.discard(device_id)
            return None
        if self.limit_reached():
            return None
        if session is not None and session.turn is not None:
            session.request_close("new_request")
        if session is None or not session.alive:
            session = self._sessions[device_id] = LiveSession(self, device_id)
        return session

    def read_credentials(self) -> tuple[str, str]:
        live = self.cfg.live
        key = live.api_key.strip() or os.environ.get("OPENAI_API_KEY", "").strip()
        if not key and live.key_file:
            key = self.cfg.resolve(str(Path(live.key_file).expanduser())).read_text(encoding="utf-8-sig").strip()
        if not key:
            raise ValueError("Требуется ключ OpenAI")
        prompt = self.cfg.resolve(live.prompt_file).read_text(encoding="utf-8-sig").strip()
        instructions = (
            "Передавай запрос серверу, если пользователь просит выполнить действие или получить сведения "
            "с помощью инструментов. После делегирования дождись результата и ответь на его основе. "
            "Соблюдай указание молчать, если сервер его прислал."
            if self.tools else NO_TOOLS_PROMPT
        )
        return key, f"{prompt}\n\n{instructions}"

    def _today(self) -> str:
        return datetime.now(self.timezone).date().isoformat()

    def limit_reached(self) -> bool:
        return self._usage.get(self._today(), 0.0) >= self.cfg.live.daily_limit_s

    async def load_usage(self) -> None:
        if self._usage_loaded:
            return
        async with self._usage_lock:
            if not self._usage_loaded:
                self._usage = await asyncio.to_thread(self._read_usage)
                self._usage_loaded = True

    def _read_usage(self) -> dict[str, float]:
        try:
            data = json.loads(self._usage_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not all(
                type(seconds) in (float, int) and math.isfinite(seconds) and seconds >= 0
                for seconds in data.values()
            ):
                raise ValueError("invalid usage")
            return data
        except FileNotFoundError:
            return {}

    def update_usage(self, session: LiveSession, seconds) -> None:
        if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds <= session.usage_seconds:
            return
        day = self._today()
        self._usage[day] = self._usage.get(day, 0.0) + seconds - session.usage_seconds
        session.usage_seconds = seconds
        if self.limit_reached():
            for active in self._sessions.values():
                active.request_close("daily_limit")

    async def session_closed(self, session: LiveSession) -> None:
        if self._sessions.get(session.device_id) is session:
            del self._sessions[session.device_id]
        try:
            if self._usage_loaded:
                async with self._usage_lock:
                    await asyncio.to_thread(self._write_usage, self._usage.copy())
        except OSError as exc:
            log.warning("Live: ошибка записи расхода (%s)", type(exc).__name__)
        finally:
            log.info("Live: сессия закрыта device=%s usage.seconds=%.2f причина=%s за сутки=%.2f с",
                     session.device_id, session.usage_seconds, session.reason, self._usage.get(self._today(), 0.0))

    def _write_usage(self, usage: dict[str, float]) -> None:
        self._usage_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._usage_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(usage, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self._usage_path)
