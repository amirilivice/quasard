"""Эмуляция uniproxy: WebSocket /uni.ws (JSON-протокол SpeechKit, как в прошивке 1.56).

Сценарий голосового запроса (по HAR):
  -> System.SynchronizeState            <- System.SynchronizeStateResponse {SessionId}, System.Push(notify)
  -> System.Ack
  -> Vins.VoiceInput (streamId=1)       <- System.InputStartAck
  -> бинарные фреймы [streamId][Ogg/Opus 16k]
  -> streamcontrol action=2 (конец фразы-активации), не закрывает поток
                                        <- ASR.Result (партиалы), ASR.Result endOfUtt=true
                                        <- streamcontrol close stream 1
  -> streamcontrol close stream 1       <- Spotter.Validation, Vins.VinsResponse,
                                           TTS.Speak (streamId=чётный), [streamId][Ogg/Opus 48k], streamcontrol close
"""
from __future__ import annotations

import array
import asyncio
import json
import logging
import re
import time
import uuid
from collections import deque

from dataclasses import dataclass, field, asdict

import httpx
import numpy as np

from fastapi import WebSocket, WebSocketDisconnect

from . import aliceapi, command_plan, emby, intents, lotok, media_choices, music, overlap, protocol as P, timer_speech, vacuum, webtools
from .emby_commands import DENY_RE
from .phrases import tts_list_parts
from .asr import ASR_RATE, EndpointDetector, Recognizer, _is_russian
from .audio import OggOpusStreamEncoder, OpusStreamDecoder, frame_stream, parse_stream_frame, split_ogg_pages
from .config import Config
from .llm import Dialog
from .music_zgpd import Music, TrackInfo, say_track
from .tts import Synthesizer
from .voice_repairs import media_reply, timer_reply
from .voice_intent import interpret_voice, media_cancel, unhandled_device_request
from .phrases import strip_wake_word

_CONVERSATION_NOTICE_S = 3.0
log = logging.getLogger("uniproxy")

# streamcontrol.action (по прошивке: Close=0, SpotterEnd=2, LazyTTS=3 с полем size)
STREAM_CLOSE = 0
STREAM_SPOTTER_END = 2
# streamcontrol.reason для Close: OK=0, INTERNAL_ERROR=2, STOP_RECORDING=5, AUDIO_SOURCE_STOPPED=6,
# CANCEL=7, NO_SPEECH=8
REASON_CANCEL = 7
REASON_NO_SPEECH = 8


async def _check_track_request(recognizer, pcm, text, store, device, *, music_filtered=False):
    """Retry only a short, ambiguous transport request with two local readings."""
    skip = music_filtered and re.fullmatch(r"запусти (?:эту песню|этот трек)[.!]?", text, re.I)
    track = (re.fullmatch(r"следующий трик[.!]?", text, re.I) or
             music_filtered and re.fullmatch(r"следующий (?:клик|крик)[.!]?", text, re.I))
    if (not (skip or track) or not _is_russian(recognizer.cfg.language)
            or not ASR_RATE <= pcm.size <= 4 * ASR_RATE):
        return text
    context = store.context(device)
    if context.get("pending"):
        return text
    if skip:
        expected = r"пропусти (?:эту песню|этот трек)[.!]?"
        variants = ((pcm, .93, 2400), (pcm, 1.14, 2400))
    else:
        expected = r"следующий трек[.!]?"
        # The original reading includes the complete command. Vary only the
        # padding and tempo of the local rechecks, with a full-length vote too.
        short = pcm[3200:-3200]
        variants = ((short, .93, 0), (pcm, 1.16, 0), (short, 1.08, 0))
    try:
        votes = []
        for samples, speed, pad in variants:
            alt = await asyncio.to_thread(recognizer.local_variant, samples, speed=speed, pad=pad)
            if re.fullmatch(expected, alt, re.I):
                votes.append(alt)
            elif not track or not re.fullmatch(r"следующий (?:трик|клик|крик)[.!]?", alt, re.I):
                return text
            if len(votes) == 2:
                return votes[0] if store.context(device) == context else text
    except Exception as exc:
        log.warning("Пропускаю перепроверку трека (%s)", type(exc).__name__)
        return text
    return text


async def _check_pause_request(recognizer, pcm, text, store, device):
    """Distinguish a clipped «поставишь» from an uncertain imperative."""
    if (text.casefold() != "поставь фильм на паузу?" or not _is_russian(recognizer.cfg.language)
            or not ASR_RATE // 5 <= pcm.size <= ASR_RATE * 7):
        return text
    context = store.context(device)
    if context.get("pending") not in (None, "media_choice"):
        return text
    try:
        # Only accept a direct second-person request in both local readings.
        for settings in (dict(pad=320), dict(speed=1.08)):
            alt = await asyncio.to_thread(recognizer.local_variant, pcm, **settings)
            if not re.fullmatch(r"поставишь фильм на паузу[?.!]?", alt, re.I):
                return text
    except Exception as exc:
        log.warning("Пропускаю перепроверку паузы (%s)", type(exc).__name__)
        return text
    return alt if store.context(device) == context else text


def _speaker_female(pcm: bytes, threshold: float = 165.0) -> bool:
    """Женский голос по основному тону речи (автокорреляция по самому громкому окну).

    Тихий шум или неустойчивый тон дают False — тогда остаётся обычный стиль обращений.
    """
    data = pcm.tobytes() if hasattr(pcm, "tobytes") else bytes(pcm)
    if len(data) < 6400:
        return False
    samples = array.array("h")
    samples.frombytes(data[: len(data) - len(data) % 2])
    low = samples[::2]  # 8 кГц достаточно: тон речи до ~300 Гц
    if len(low) < 4096:
        return False
    win = 2048
    best_pos, best_energy = 0, -1.0
    for pos in range(0, len(low) - win, win // 2):
        energy = sum(x * x for x in low[pos:pos + win])
        if energy > best_energy:
            best_pos, best_energy = pos, energy
    if best_energy < 4e6:  # тихо — это не голос
        return False
    window = low[best_pos:best_pos + win]
    best_lag, best = 0, 0.0
    for lag in range(31, 101):  # 80..260 Гц при 8 кГц
        s = 0.0
        for i in range(win - lag):
            s += window[i] * window[i + lag]
        if s > best:
            best, best_lag = s, lag
    if not best_lag or best / best_energy < 0.3:
        return False
    return 8000 / best_lag >= threshold


@dataclass
class ReplyTiming:
    ref: str
    request_id: str
    started: float
    stats: dict


@dataclass
class SpeechPreview:
    marker: tuple[int, int]
    pcm: np.ndarray = field(repr=False)
    task: asyncio.Task[str] = field(repr=False)
    complete: bool = False

    def matches(self, pcm: np.ndarray, engine: str) -> bool:
        # Only a whitelisted question may come from a shorter recording.
        if self.complete:
            return engine == "gigaam" and np.array_equal(self.pcm, pcm)
        return np.array_equal(self.pcm, pcm[:self.pcm.size])


@dataclass
class VoiceRequest:
    ref: str  # messageId события VoiceInput
    stream_id: int
    request_id: str
    sequence_number: int
    spotter_validation: bool
    decoder: OpusStreamDecoder
    detector: EndpointDetector
    started: float = field(default_factory=time.monotonic)
    finalized: bool = False
    partial_no: int = 0
    wake_ack: bool = False
    interrupted: bool = False
    reference: np.ndarray | None = field(default=None, repr=False)
    preview: SpeechPreview | None = field(default=None, repr=False)
    preview_attempted: bool = False
    ended: float | None = None

    def discard_preview(self):
        if self.preview is not None:
            self.preview.task.cancel()
            self.preview = None


# Окно свежести телеметрии плеера: во время воспроизведения станция присылает
# audio_player_state примерно раз в 10 секунд (наблюдённая медиана 9 с, худший
# разрыв 125 с). Дальше окна «играет» не подтверждаем — честное «не могу
# подтвердить» лучше запоздавшего обещания.
WHAT_STATE_FRESH_S = 180.0


class Services:
    """Общие для всех соединений тяжёлые объекты."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.recognizer = Recognizer(cfg.asr, state_dir=cfg.data_path)
        self.dialog = Dialog(cfg.llm, cfg.device.timezone)
        self.tts = Synthesizer(cfg.tts, cfg.data_path)
        self.music = Music(cfg.music, cfg.data_path)
        self.vacuum = vacuum.Vacuum()
        self.lotok = lotok.Lotok()
        self.emby = emby.Emby()
        self.connections: dict[str, set["UniproxySession"]] = {}
        from .assistant import Assistant
        self.assistant = Assistant(self)
        self.dialog.assistant = self.assistant

    async def close_connections(self) -> None:
        """Закрывать соединения станций при остановке сервиса.

        Иначе graceful shutdown ждёт, пока станция сама оборвёт WebSocket,
        а systemd через несколько секунд добивает процесс SIGKILL-ом.
        """
        for sessions in list(self.connections.values()):
            for sess in list(sessions):
                try:
                    await sess.close()
                except Exception:  # noqa: BLE001
                    log.warning("Не удалось закрыть соединение %s при остановке", getattr(sess, "session_id", "?"), exc_info=True)


def _prune_traffic(d, keep_days=30.0, now=None):
    """Удаляет *.jsonl трафика старше keep_days; возвращает число удалённых."""
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    for p in d.glob("*.jsonl"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except Exception:
            continue
    return removed


def _traffic_day(ts=None):
    return time.strftime("%Y%m%d", time.localtime(time.time() if ts is None else ts))


def _traffic_path(d, device_id, ts=None):
    return d / f"{_traffic_day(ts)}_{device_id}.jsonl"


class UniproxySession:
    def __init__(self, ws: WebSocket, svc: Services) -> None:
        self.ws = ws
        self.svc = svc
        self.cfg = svc.cfg
        h = ws.headers
        self.device_id = h.get("x-uprx-device-id", "unknown")
        self.session_id = h.get("x-uprx-ssid") or str(uuid.uuid4())
        self.uuid = h.get("x-uprx-uuid", "")
        self.state: dict = {}
        self.proto = False  # станция прислала AAPI-кадр -> отвечаем protobuf-ом (прошивки 3.x)
        self._send_lock = asyncio.Lock()
        self._next_out_stream = 2  # серверные потоки — чётные
        self._voice: dict[int, VoiceRequest] = {}
        self._tasks: set[asyncio.Task] = set()
        self._current: asyncio.Task | None = None
        self._last_female = False
        # Последний audio_player_state этой станции с меткой времени — только он
        # подтверждает «играет»; устаревшая телеметрия текущим треком не считается.
        self._last_player_state: dict = {}
        self._last_player_state_at = 0.0
        self._answer_users: dict[tuple[str, str], str] = {}
        self._active_out: dict | None = None  # открытый output-поток ответа (для закрытия при перебое)
        self._traffic = None
        if self.cfg.server.log_traffic:
            d = self.cfg.data_path / "traffic"
            d.mkdir(parents=True, exist_ok=True)
            try:
                _prune_traffic(d)
            except Exception:
                pass
            self._traffic_date = _traffic_day()
            self._traffic = open(_traffic_path(d, self.device_id), "a", encoding="utf-8")

    # ------------------------------------------------------------ io

    def _log_traffic(self, direction: str, msg) -> None:
        if self._traffic is None:
            return
        _today = _traffic_day()
        if _today != getattr(self, "_traffic_date", _today):
            self._traffic_date = _today
            try:
                self._traffic.close()
            except Exception:
                pass
            _tdir = self.cfg.data_path / "traffic"
            self._traffic = open(_traffic_path(_tdir, self.device_id), "a", encoding="utf-8")
            try:
                _prune_traffic(_tdir)
            except Exception:
                pass
        assistant = getattr(self.svc, "assistant", None)
        if assistant and assistant.store.setting(self.device_id, "private", False):
            return
        rec = {"t": time.time(), "dir": direction, "ssid": self.session_id}
        rec["msg" if isinstance(msg, dict) else "bin"] = msg if isinstance(msg, dict) else len(msg)
        self._traffic.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._traffic.flush()

    async def send_json(self, msg: dict) -> None:
        """Отправка сообщения сервера. Внутри всё в JSON-формате 1.56; для прошивок 3.x — в proto."""
        self._log_traffic("out", msg)
        if self.proto:
            pm = aliceapi.server_to_proto(msg)
            if pm is None:
                return
            data = aliceapi.encode_server(pm)
            async with self._send_lock:
                await self.ws.send_bytes(data)
            return
        async with self._send_lock:
            await self.ws.send_text(json.dumps(msg, ensure_ascii=False))

    async def send_bytes(self, data: bytes) -> None:
        async with self._send_lock:
            await self.ws.send_bytes(data)

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        t.add_done_callback(_log_task_error)
        return t

    # ------------------------------------------------------------ main loop

    async def run(self) -> None:
        log.info("WS подключение: device=%s ssid=%s", self.device_id, self.session_id)
        self.svc.connections.setdefault(self.device_id, set()).add(self)
        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("text") is not None:
                    await self._on_text(msg["text"])
                elif msg.get("bytes") is not None:
                    await self._on_binary(msg["bytes"])
        except WebSocketDisconnect:
            pass
        finally:
            for t in list(self._tasks):
                t.cancel()
            self._forget_reference()
            sessions = self.svc.connections.get(self.device_id)
            if sessions is not None:
                sessions.discard(self)
                if not sessions:
                    del self.svc.connections[self.device_id]
            if self._traffic:
                self._traffic.close()
            log.info("WS отключение: device=%s ssid=%s", self.device_id, self.session_id)

    async def close(self) -> None:
        try:
            await self.ws.close()
        except Exception:  # noqa: BLE001
            pass

    async def _on_text(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            log.warning("Не JSON: %.200s", text)
            return
        await self._on_message(msg)

    def _playing_now(self) -> bool:
        # Roughly two status intervals. Do not infer playback from a queue.
        return (getattr(self, "_last_player_state", {}).get("PlayerState") == "Playing"
                and 0 <= time.time() - getattr(self, "_last_player_state_at", 0) <= 25)

    def _note_player_state(self, player_state: dict) -> None:
        if player_state:
            self._last_player_state = player_state
            self._last_player_state_at = time.time()

    async def _on_message(self, msg: dict) -> None:
        self._log_traffic("in", msg)
        if "streamcontrol" in msg:
            await self._on_stream_control(msg["streamcontrol"])
            return
        event = msg.get("event")
        if not event:
            log.info("Неизвестное сообщение: %.300s", json.dumps(msg, ensure_ascii=False))
            return
        header = event.get("header", {})
        name = f"{header.get('namespace')}.{header.get('name')}"
        payload = event.get("payload", {})
        player_state = payload.get("audio_player_state") or {}
        self.svc.music.observe_player_state(self.device_id, player_state)
        self._note_player_state(player_state)
        state_name = str(player_state.get("PlayerState") or "")
        if state_name == "Playing":
            self._speaker_busy(time.time() + 20, "music")
        elif state_name in ("Paused", "Stopped"):
            self._speaker_busy(time.time(), "music")
        req_event = (payload.get("request") or {}).get("event") or {}
        if header.get("namespace") == "Vins" and req_event.get("type") == "server_action":
            # колбэки плеера и @@mm_stack_engine_get_next — станция возвращает нам server_action-директивы
            await self._on_server_action(header, payload, req_event)
            return
        handler = {
            "System.SynchronizeState": self._on_sync_state,
            "System.Ack": None,
            "System.Ping": None,
            "System.EchoRequest": self._on_echo,
            "Vins.CancelRequest": self._on_cancel,
            "Log.Spotter": self._on_log_spotter,
            "Vins.VoiceInput": self._on_voice_input,
            "ASR.Recognize": self._on_voice_input,
            "Vins.TextInput": self._on_text_input,
            "Vins.VinsRequest": self._on_text_input,
            "Vins.CustomInput": self._on_text_input,
            "TTS.Generate": self._on_tts_generate,
        }.get(name, "unknown")
        if handler is None:
            return
        if handler == "unknown":
            if header.get("name") == "RequestStat":
                timestamps = payload.get("timestamps") or {}
                log.info("RequestStat: ref=%s sound_start=%s", payload.get("refMessageId", ""),
                         timestamps.get("onSoundPlayerBeginTime", "нет"))
                assistant = getattr(self.svc, "assistant", None)
                if assistant:
                    assistant.receipt(self.device_id, payload.get("refMessageId", ""), timestamps)
                # без подтверждения станция повторяет RequestStat
                await self.send_json(P.directive("Log", "RequestStatAck", {}, ref=header.get("messageId")))
                return
            if name.startswith("Log.") or name.startswith("Spotter."):
                return
            if name.startswith("Proto."):
                # фоновые protobuf-события станции (MatchedUser и т.п.) — не ошибки, не шумим
                log.debug("Пропущено Proto-событие: %s", name)
                return
            log.info("Необработанное событие %s: %.500s", name, json.dumps(payload, ensure_ascii=False))
            if header.get("namespace") == "Vins":
                await self._respond_empty(header.get("messageId", ""), payload)
            return
        await handler(header, payload)

    async def _on_binary(self, data: bytes) -> None:
        if len(data) < 4:
            return
        if data.startswith(aliceapi.MAGIC):
            # прошивка 3.x: события идут protobuf-ом — переключаем сессию и переводим в JSON-вид
            if not self.proto:
                log.info("Станция говорит protobuf-протоколом (AAPI)")
                self.proto = True
            try:
                msg = aliceapi.client_to_json(aliceapi.decode_client(data))
            except Exception:
                log.exception("Не удалось разобрать AAPI-сообщение")
                return
            if msg is not None:
                await self._on_message(msg)
            return
        stream_id, chunk = parse_stream_frame(data)
        req = self._voice.get(stream_id)
        if req is None or req.finalized:
            return
        try:
            req.detector.feed(req.decoder.feed(chunk))
        except Exception:
            log.exception("Ошибка обработки аудио")
            return
        if req.detector.is_end():
            await self._finalize_voice(req, reason="vad")
        elif self.cfg.asr.preview_questions:
            self._prepare_question(req)

    def _prepare_question(self, req: VoiceRequest) -> None:
        previous = req.preview
        if req.interrupted or req.reference is not None or self._playing_now():
            req.discard_preview()
            return
        if not req.detector.speech_started or (previous is None and req.preview_attempted):
            return
        marker = req.detector.pause_marker()
        if previous is not None:
            if marker != previous.marker:
                req.discard_preview()
                return
            # A local command already needs a second decode of the full clip.
            # Move it into the pause only once, without starting two decoders at once.
            if (previous.complete or self.cfg.asr.engine != "gigaam" or not previous.task.done()
                    or previous.task.cancelled() or previous.task.exception() or previous.task.result()):
                return
        if marker is None or not self.svc.recognizer.can_prepare():
            return
        complete = self.cfg.asr.engine == "gigaam" and req.detector.tail_complete(marker)
        if previous is not None and not complete:
            return
        pcm = req.detector.speech_only(req.decoder.pcm)
        if ASR_RATE // 2 <= pcm.size <= 7 * ASR_RATE:
            req.preview_attempted = True
            rec = self.svc.recognizer
            task = self._spawn(rec.prepare_local(pcm) if complete else rec.prepare_question(pcm))
            req.preview = SpeechPreview(marker, pcm, task, complete)

    # ------------------------------------------------------------ System

    def _speaker_busy(self, until: float, reason: str) -> None:
        """Состояние «колонка говорит/играет» для kolonka-wake: не ловить собственное эхо."""
        try:
            path = self.cfg.data_path / "speaker_state.json"
            current = {}
            try:
                current = json.loads(path.read_text())
            except (OSError, ValueError):
                pass
            if reason == "music" and current.get("reason") == "tts" and current.get("until", 0) > time.time():
                return
            path.write_text(json.dumps({"until": until, "reason": reason, "t": time.time()}))
        except OSError:
            pass

    async def _on_sync_state(self, header: dict, payload: dict) -> None:
        self.state = payload
        ref = header.get("messageId", "")
        await self.send_json(P.sync_state_response(ref, self.session_id))
        await self.send_json(P.push_notify(ref))

    async def _on_log_spotter(self, header: dict, payload: dict) -> None:
        # станция присылает запись фразы активации (отдельный поток PCM) и ждёт подтверждения
        await self.send_json(P.directive("Log", "Ack", {}, ref=header.get("messageId")))
        # Отдельный Log.Spotter может прийти по соседнему websocket соединению.
        # Сопоставляем только со свежим, ещё открытым голосовым запросом станции.
        candidates = [(req.started, session, req)
                      for session in self.svc.connections.get(self.device_id, ())
                      for req in session._voice.values()
                      if not req.finalized and 0 <= time.monotonic() - req.started < 2]
        if candidates:
            _, session, req = max(candidates, key=lambda x: x[0])
            session.mark_wake(req)

    async def _on_cancel(self, header: dict, payload: dict) -> None:
        await self.cancel_dialog()

    def _clear_offers(self, cancel=False) -> None:
        self._media_domain_offer = self._player_offer = self._song_offer = None
        self._timer_offer = self._track_offer = None
        self._command_offer = self._command_turn = self._search_offer = None
        assistant = getattr(getattr(self, "svc", None), "assistant", None)
        if not assistant:
            return
        ctx = assistant.store.context(self.device_id)
        pending = ctx.get("pending")
        if ctx.get("dialog") == self.session_id and (
                ctx.get("schedule_focus") or ctx.get("shopping_focus")
                or pending in ("schedule_time", "schedule_label", "alarm_confirm", "note_text", "media_choice", "emby_episode", "timer_choice", "job_choice", "vacuum_room")
                or (cancel and pending and pending != "scenario_draft")):
            assistant.store.set_context(self.device_id)
        series = assistant.media_dialogue.pending.get(self.device_id)
        if series and series.dialog == self.session_id:
            assistant.media_dialogue.pending.pop(self.device_id, None)

    async def cancel_dialog(self) -> None:
        """Прервать ASR/LLM/TTS и не открывать продолжение диалога."""
        for req in self._voice.values():
            req.finalized = True
        self._voice.clear()
        current = asyncio.current_task()
        tasks = {t for t in self._tasks if t is not current and not t.done()}
        if self._current and self._current is not current and not self._current.done():
            tasks.add(self._current)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._current = None
        self._speech_until = 0
        self._forget_reference()
        self._clear_offers(cancel=True)
        getattr(self, "_answer_users", {}).clear()
        self._close_interrupted_output()
        log.info("Диалог отменён на %s", self.device_id)

    def _forget_reference(self) -> None:
        handle = getattr(self, "_speech_expiry", None)
        if handle is not None:
            handle.cancel()
        self._speech_expiry = None
        self._speech_reference = None

    def _close_interrupted_output(self) -> None:
        """Закрыть оборванный на перебое output-поток, чтобы станция не играла хвост."""
        info = getattr(self, "_active_out", None)
        self._active_out = None
        if not info:
            return
        self._answer_users.pop((info["ref"], info["request_id"]), None)
        self._spawn(self._send_stream_close(info["sid"]))

    async def _send_stream_close(self, sid: int) -> None:
        try:
            await self.send_json(P.stream_control(sid))
        except Exception:  # noqa: BLE001
            pass

    async def _on_echo(self, header: dict, payload: dict) -> None:
        await self.send_json(P.directive("System", "EchoResponse", payload, ref=header.get("messageId")))

    # ------------------------------------------------------------ голос

    async def _on_voice_input(self, header: dict, payload: dict) -> None:
        ref = header["messageId"]
        stream_id = int(header.get("streamId", 1))
        hdr = payload.get("header") or {}
        req = VoiceRequest(
            ref=ref,
            stream_id=stream_id,
            request_id=hdr.get("request_id") or str(uuid.uuid4()),
            sequence_number=int(hdr.get("sequence_number") or 0),
            spotter_validation=bool(payload.get("enable_spotter_validation")),
            decoder=OpusStreamDecoder(),
            detector=EndpointDetector(self.cfg.asr),
        )
        # Remember the interruption before cancelling the producer. Some audio
        # can still be queued on the speaker after the last packet was sent.
        req.interrupted = bool(getattr(self, "_active_out", None)
                               or getattr(self, "_speech_until", 0) > time.monotonic()
                               or (self._current and not self._current.done()))
        if getattr(self, "_speech_until", 0) > time.monotonic():
            req.reference = getattr(self, "_speech_reference", None)
        self._forget_reference()
        self._speech_until = 0
        # новый запрос отменяет текущий ответ
        if self._current and not self._current.done():
            self._current.cancel()
        self._close_interrupted_output()
        for old in self._voice.values():
            old.finalized = True
            if isinstance(old, VoiceRequest):
                old.discard_preview()
        self._voice = {stream_id: req}
        log.info("Голосовой запрос: stream=%d ref=%s", stream_id, ref)
        await self.send_json(P.input_start_ack(ref))
        self._spawn(self._partials_loop(req))

    async def _partials_loop(self, req: VoiceRequest) -> None:
        """Пустые промежуточные ASR.Result + страховка по времени (как делает uniproxy)."""
        interval = self.cfg.asr.partial_interval_ms / 1000
        hard_limit = self.cfg.asr.max_utterance_ms / 1000 + 3
        while not req.finalized:
            await asyncio.sleep(interval)
            if req.finalized:
                return
            if time.monotonic() - req.started > hard_limit:
                await self._finalize_voice(req, reason="timeout")
                return
            await self.send_json(P.asr_result(req.ref, "", req.partial_no, False, req.detector.duration_ms))
            req.partial_no += 1

    def mark_wake(self, req: VoiceRequest) -> None:
        """Keep the original input open until the normal voice endpoint, even after a pause."""
        if not req.finalized and self._voice.get(req.stream_id) is req:
            req.wake_ack = True

    async def _on_stream_control(self, sc: dict) -> None:
        stream_id = sc.get("streamId")
        req = self._voice.get(stream_id)
        if req is None:
            return
        action = sc.get("action")
        if action == STREAM_SPOTTER_END and not req.finalized:
            if isinstance(req, VoiceRequest):
                req.discard_preview()
            req.detector.mark_spotter_end()
        elif action == STREAM_CLOSE:
            reason = sc.get("reason")
            if not req.finalized:
                if reason == REASON_CANCEL:
                    # станция отменила запрос (нажали кнопку, перебили) — не отвечаем
                    req.finalized = True
                    if isinstance(req, VoiceRequest):
                        req.discard_preview()
                    log.info("Запрос отменён станцией")
                elif reason == REASON_NO_SPEECH:
                    # Локальный детектор станции может не принять тихую речь.
                    # Уже найденную серверным VAD команду всё равно распознаём.
                    await self._finalize_voice(req, reason="client_no_speech")
                else:
                    # станция сама закончила запись (STOP_RECORDING и т.п.) — распознаём то, что есть
                    await self._finalize_voice(req, reason=f"client_close:{reason}")
            self._voice.pop(stream_id, None)

    async def _finalize_voice(self, req: VoiceRequest, reason: str) -> None:
        if req.finalized:
            return
        req.finalized = True
        req.ended = time.monotonic()
        log.info("Конец фразы (%s), %.1f c аудио, req=%s", reason, req.decoder.pcm.size / 16000, req.request_id[:8])
        prev = getattr(self, "_current", None)
        if prev is not None and not prev.done():
            prev.cancel()
            await asyncio.gather(prev, return_exceptions=True)
        self._current = self._spawn(self._process_voice(req, reason))

    async def _process_voice(self, req: VoiceRequest, reason: str = "") -> None:
        processing_started = getattr(req, "ended", None) or time.monotonic()
        raw = req.decoder.pcm
        detector = req.detector
        reference = getattr(req, "reference", None)
        playing = self._playing_now()
        music_filtered = False
        pcm = None
        if reference is not None or playing:
            # Work before VAD trimming so that playback delay stays constant.
            # Recheck the residual independently, excluding the wake buffer.
            try:
                fixed, matched = await asyncio.to_thread(overlap.clean, raw, reference, playing)
                if fixed is not None:
                    fresh = EndpointDetector(self.cfg.asr)
                    samples = fixed[detector._start_window * detector._win:]
                    if samples.size and matched:
                        samples = Recognizer._normalize(samples)
                    fresh.feed(samples)
                    trimmed = fresh.speech_only(samples)
                    if not matched and not fresh.has_speech() and samples.size and fresh._silero:
                        # Some quiet consonants only survive after gain. Require
                        # a voice decision from Silero, never energy alone.
                        fresh = EndpointDetector(self.cfg.asr)
                        samples = Recognizer._normalize(samples)
                        fresh.feed(samples)
                        trimmed = fresh.speech_only(samples)
                    if matched or fresh.has_speech():
                        pcm, detector = trimmed, fresh
                        music_filtered = playing
            except Exception:
                log.exception("Не удалось отделить фоновый звук")
        if pcm is None:
            pcm = detector.speech_only(raw)
        preview = getattr(req, "preview", None)
        if preview is not None:
            req.preview = None
            if (reason != "vad" or reference is not None or playing or req.interrupted
                    or preview.marker != detector.pause_marker()
                    or not preview.matches(pcm, self.cfg.asr.engine)):
                preview.task.cancel()
                preview = None
        quiet_speech = not detector.speech_started and detector.has_speech()
        stats = {}
        try:
            if detector.speech_started or quiet_speech:
                if music_filtered and pcm.size < 2 * ASR_RATE:
                    pcm = np.pad(pcm, (2400, 2400))
                recognizer = self.svc.recognizer
                options = {"stats": stats} if isinstance(recognizer, Recognizer) else {}
                if preview is not None:
                    options["prepared"] = preview.task
                text = await recognizer.transcribe(pcm, **options)
            else:
                text = ""
        except Exception:
            log.exception("Ошибка ASR")
            text = ""
        if req.wake_ack and req.decoder.pcm.size < 19200 and re.fullmatch(r"\s*(?:ну|но)[\s,.!?]*", text, re.I):
            text = ""
        text = _strip_wake_word(text)
        assistant = getattr(self.svc, "assistant", None)
        if text:
            self._last_female = await asyncio.to_thread(_speaker_female, pcm)
            if assistant and isinstance(self.svc.recognizer, Recognizer):
                text = await timer_speech.refine(self.svc.recognizer, pcm, text, assistant.store, self.device_id)
                text = await _check_pause_request(self.svc.recognizer, pcm, text, assistant.store, self.device_id)
                text = await _check_track_request(self.svc.recognizer, pcm, text, assistant.store,
                                                  self.device_id, music_filtered=music_filtered)
        if not (getattr(self.svc, "assistant", None) and self.svc.assistant.store.setting(self.device_id, "private", False)):
            if text:
                log.info("ASR: %r", text)
            elif req.detector.speech_started or quiet_speech:
                log.info("ASR: пусто — речь была, транскрипция пуста (%s)", reason or "без причины")
            else:
                log.info("ASR: пусто — речи не было (%s)", reason or "без причины")
        # An empty *final* ASR result can trigger the station's own error prompt.
        # The non-command status is protocol-only. No assistant turn, card or TTS.
        recognized = text or "Тишина"
        await self.send_json(P.asr_result(req.ref, recognized, req.partial_no, True, req.detector.duration_ms))
        await self.send_json(P.stream_control(req.stream_id))
        if req.spotter_validation:
            await self.send_json(P.spotter_validation(req.ref, self.device_id, True))
        if not text:
            if assistant:
                assistant.conversation_silence(self.device_id)
            self._clear_offers()
            await self.send_json(P.vins_response(req.ref, req.request_id, self.session_id,
                                                 req.sequence_number, "", speech="", should_listen=False))
            return
        if getattr(req, "interrupted", False) and intents.is_end_dialog(text):
            await self._end_speech()
            return
        _wl = None
        try:
            import wake_listener as _wl
        except Exception:  # noqa: BLE001
            pass
        if _wl is not None:
            _tokens = [t.strip(".,!?;:—-") for t in text.split()]
            if any(t.lower() in _wl.WAKE_WORDS for t in _tokens):
                _max = getattr(_wl, "MAX_WAKE_WORDS", 5)
                if (
                    len(_tokens) <= _max
                    and intents.match(text) is None
                    and intents.match_music(text) is None
                    and not intents.is_end_dialog(text)
                ):
                    # Обращение: wake-слово + короткая фраза + нет команды и не конец речи —
                    # не уводим в LLM, просто замолкаем со should_listen=False.
                    await self.send_json(P.vins_response(req.ref, req.request_id, self.session_id,
                                                         req.sequence_number, "", speech="", should_listen=False))
                    return
        timing = None
        if stats:
            if preview is not None and preview.complete and stats.get("prepared"):
                stats["full_clip"] = True
            if reason == "vad" and detector is req.detector and isinstance(detector, EndpointDetector):
                quiet_ms = detector.trailing_quiet_ms()
                if quiet_ms is not None:
                    stats["quiet_ms"] = quiet_ms
            timing = ReplyTiming(req.ref, req.request_id, processing_started, stats)
        self._voice_timing = timing
        try:
            await self._answer(req.ref, req.request_id, req.sequence_number, text)
        finally:
            if self._voice_timing is timing:
                self._voice_timing = None

    # ------------------------------------------------------------ текст

    async def _on_text_input(self, header: dict, payload: dict) -> None:
        self._last_female = False
        ref = header.get("messageId", "")
        request = payload.get("request") or {}
        event = request.get("event") or {}
        hdr = payload.get("header") or {}
        text = event.get("text") or payload.get("text") or ""
        if event.get("type") not in (None, "text_input") or not text:
            log.info("Vins-событие без текста (%s %s) — пустой ответ", event.get("type"), event.get("name"))
            await self._respond_empty(ref, payload)
            return
        if self._current and not self._current.done():
            self._current.cancel()
        self._current = self._spawn(self._answer(ref, hdr.get("request_id") or str(uuid.uuid4()),
                                                 int(hdr.get("sequence_number") or 0), text))

    # ------------------------------------------------------------ музыка

    async def _music_command(self, request_id: str, action: str,
                             query: str | TrackInfo) -> tuple[str, list[dict], tuple | None]:
        """Голосовая музыкальная команда -> (что сказать, директивы, данные подтверждения запуска)."""
        m = self.svc.music
        if action == "pause":
            log.info("Музыка: пауза по просьбе пользователя")
            # Штатная пауза сохраняет позицию текущего трека.
            return "", await m.pause_directives(self.device_id, request_id), None
        if action == "resume":
            return "", await m.resume_directives(self.device_id, request_id), None
        if not m.enabled:
            return "Музыка сейчас недоступна: нет токена доступа к ЗГПД.", [], None
        if action == "queue":
            return self._queue_preview(), [], None
        if action == "enqueue":
            try:
                return await m.enqueue(self.device_id, query), [], None
            except Exception:
                log.exception("Ошибка очереди (ЗГПД)")
                return "Не получилось поставить трек следующим.", [], None
        try:
            if action == "what":
                # Ответ — только по свежей телеметрии реального плеера этой станции;
                # очередь сервера — оптимистичная запись (принятый запрос не запуска).
                state = self._last_player_state or {}
                player_state = str(state.get("PlayerState") or "")
                fresh = time.time() - (self._last_player_state_at or 0.0) <= WHAT_STATE_FRESH_S
                current = state.get("CurrentlyPlaying") or {}
                stream_id = str(current.get("StreamId") or "")
                title = str(current.get("Title") or "").strip()
                artists = str(current.get("SubTitle") or "").strip()
                track = TrackInfo(stream_id, title, artists, 0, "") \
                    if stream_id and stream_id != "silence" and (title or artists) else None
                if player_state == "Playing" and fresh:
                    if track is None:
                        return "Сейчас ничего не играет.", [], None
                    session = m.sessions.get(self.device_id)
                    queued = session.current if session is not None else None
                    if queued is not None and queued.id != track.id:
                        # Два подходящих источника расходятся — короткий вопрос вместо угадывания.
                        return (f"Плеер сообщает: {say_track(track)} Очередь обещает: {say_track(queued)} "
                                f"Что считать текущим?"), [], None
                    spoken = say_track(track)
                    offset = int(state.get("OffsetMs") or 0)
                    total = int(state.get("DurationMs") or 0)
                    if offset >= 45000 and total > offset:
                        spoken += f" Прошло {offset // 60000} минут из {total // 60000}."
                    return spoken, [], None
                if player_state == "Paused":
                    return ("На паузе: " + say_track(track)) if track is not None else "Музыка на паузе.", [], None
                if player_state == "Stopped":
                    return "Сейчас ничего не играет.", [], None
                return "Сейчас нет свежих данных о плеере — не могу подтвердить, что играет.", [], None
            if action == "like":
                return ("Поставила лайк." if await m.rate(self.device_id, True) else "Сейчас ничего не играет."), [], None
            if action == "dislike":
                # как у Яндекса: дизлайк и сразу следующий трек
                if await m.rate(self.device_id, False) is None:
                    return "Сейчас ничего не играет.", [], None
                action = "next"
            if action == "song":
                track = query
                m.sessions[self.device_id] = music.Session("list", track.title, queue=[track], pos=0)
            elif action in ("next", "prev"):
                if self.device_id not in m.sessions:
                    await m.start_wave(self.device_id)
                track = await m.step(self.device_id, 1 if action == "next" else -1, skipped=action == "next")
            else:
                s = await (m.start_wave(self.device_id) if action == "wave" else m.start_search(self.device_id, query))
                if s is None:
                    return f"Не нашла «{query}» в ЗГПД.", [], None
                track = await m.step(self.device_id, 1)
            if track is None:
                return "Треки закончились.", [], None
            log.info("Музыка: %s — %s (%s)", track.artists, track.title, track.id)
            directives = await m.play_directives(self.device_id, request_id, track)
            if action in ("search", "wave", "song"):
                # приём команды не равен запуску: «Включила» — только после доказательства
                label = "Включила «Мою волну»." if action == "wave" else f"Включила: {say_track(track)}"
                return "", directives, (track, label)
            return "", directives, None
        except Exception:
            log.exception("Ошибка музыки (ЗГПД)")
            return "Не получилось включить музыку.", [], None

    def _queue_preview(self) -> str:
        """Read-only вопрос об очереди: реальный порядок и позиция текущей сессии.

        Без POST, без воспроизведения и без переключения: читаем queue/pos сессии
        и свежую телеметрию плеера этой же станции; без свежего контекста не угадываем.
        """
        m = self.svc.music
        s = m.sessions.get(self.device_id)
        if s is None:
            return "Сейчас ничего не играет — очереди ЗГПД нет."
        state = self._last_player_state or {}
        fresh = time.time() - (self._last_player_state_at or 0.0) <= WHAT_STATE_FRESH_S
        player = str(state.get("PlayerState") or "")
        if not fresh or player not in ("Playing", "Paused"):
            return "Нет свежих данных о плеере — очередь не подтверждаю."
        if s.current is None:
            return "Очередь пуста — сейчас ничего не играет."
        if s.kind == "radio" or s.current.id.startswith("radio:"):
            return "Сейчас волна или радио — порядок не гарантирован, следующий трек подберётся при воспроизведении."
        upcoming = s.queue[s.pos + 1:s.pos + 4]
        if not upcoming:
            return "Это последний трек в очереди — дальше пусто."
        names = "; ".join(say_track(t).rstrip(".") for t in upcoming)
        return f"Дальше в очереди: {names}."

    async def _confirm_playback(self, ref: str, request_id: str, seq: int, directives: list[dict],
                                attempt: tuple) -> None:
        """Директивы уходят сразу; «Включила» — только по доказанному запуску этого трека."""
        track, label = attempt
        since = time.time()
        await self.send_json(P.vins_response(ref, request_id, self.session_id, seq, "", speech="",
                                             directives=directives))
        started = await self.svc.music.wait_playback_started(self.device_id, request_id, track.id, since)
        await self.say_unsolicited(label if started else "Команда отправлена, запуск не подтверждён.")

    async def _on_server_action(self, header: dict, payload: dict, event: dict) -> None:
        ref = header.get("messageId", "")
        hdr = payload.get("header") or {}
        request_id = hdr.get("request_id") or str(uuid.uuid4())
        seq = int(hdr.get("sequence_number") or 0)
        name = event.get("name") or ""
        log.info("server_action от станции: %s", name)
        directives: list[dict] = []
        speech = ""
        m = self.svc.music
        try:
            if name == music.CB_PREFIX + "on_failed":
                s = m.sessions.get(self.device_id)
                if s is not None:
                    s.fail_streak += 1
                    log.warning("Станция не смогла проиграть трек %s (подряд: %d)",
                                (event.get("payload") or {}).get("track_id"), s.fail_streak)
                    if s.fail_streak >= 3:  # не «листаем пулемётом» — останавливаемся и говорим
                        m.sessions.pop(self.device_id, None)
                        await self._speak_sentences(ref, request_id, seq,
                                                    _aiter(["Музыка не грузится, станция не может скачать трек."]),
                                                    [], listen_on_question=False)
                        return
            if name == music.CB_PREFIX + "on_started":
                cb = event.get("payload") or {}
                m.note_playback_started(self.device_id, cb.get("@request_id") or "", cb.get("track_id") or "")
                await m.track_started(self.device_id)
            elif name in (music.GET_NEXT, "music_thin_client_recovery", music.CB_PREFIX + "on_failed") and m.enabled:
                if self.device_id in m.sessions:
                    track = await m.step(self.device_id, 1)
                    if track is not None:
                        log.info("Музыка (дальше): %s — %s", track.artists, track.title)
                        directives = await m.play_directives(self.device_id, request_id, track)
        except Exception:
            log.exception("Ошибка обработки server_action %s", name)
            if name in (music.GET_NEXT, "music_thin_client_recovery", music.CB_PREFIX + "on_failed"):
                speech = "Не получилось включить следующий трек."
        await self.send_json(P.vins_response(ref, request_id, self.session_id, seq, "", speech=speech,
                                             directives=directives))

    async def _respond_empty(self, ref: str, payload: dict) -> None:
        hdr = payload.get("header") or {}
        await self.send_json(P.vins_response(ref, hdr.get("request_id") or str(uuid.uuid4()), self.session_id,
                                             int(hdr.get("sequence_number") or 0), "", speech=""))

    # ------------------------------------------------------------ ответ

    async def _answer_music(self, ref, request_id, seq, music_cmd):
        assistant = getattr(self.svc, "assistant", None)
        tv = getattr(self.svc, "emby", None)
        if assistant:
            assistant.store.set_setting(self.device_id, "last_domain", "music")
        speech, directives, attempt = await self._music_command(request_id, *music_cmd)
        if tv and music_cmd[0] not in ("what", "like", "dislike", "enqueue", "queue"):
            tv.target(self.device_id, False)
        if attempt is not None and directives:
            # музыка уходит сразу, «Включила» — только после доказанного запуска
            await self._confirm_playback(ref, request_id, seq, directives, attempt)
            return
        await self._speak_sentences(ref, request_id, seq, _aiter([speech] if speech else []), directives,
                                    listen_on_question=bool(speech) and speech.rstrip().endswith("?"))

    async def _ask_song(self, ref, request_id, seq, tracks, explicit=False):
        self._song_offer = (self.session_id, time.monotonic() + 60, tracks, explicit)
        options = "; ".join(f"{i}: {say_track(t).rstrip('.')}" for i, t in enumerate(tracks, 1))
        prompt = "Скажи «включи» и номер. " if explicit else ""
        await self._speak_sentences(ref, request_id, seq,
            _aiter([f"Нашла несколько песен: {options}. {prompt}Какую включить?"]),
            [], listen_on_question=False, force_listen=True)

    @staticmethod
    def _song_selection(text, tracks, explicit):
        # Parse a single ordinal. Do not sum two numbers or treat a question as confirmation.
        if media_choices.uncertain(text):
            return None
        answer = emby.normal(text).removesuffix(" пожалуйста")
        if explicit and not re.match(r"^(?:включи|поставь|запусти) ", answer):
            return None
        ordinal = re.fullmatch(r"(?:(?:включи|поставь|запусти|выбери|давай) )?(?:номер |вариант )?"
                               r"(\w+)(?: песню| трек| вариант)?(?: давай)?", answer)
        if ordinal:
            number = emby.spoken_numbers(ordinal[1])
            if re.fullmatch(r"[1-9]", number) and int(number) <= len(tracks):
                return tracks[int(number) - 1]
        artist = re.sub(r"^(?:включи|поставь|запусти|выбери|давай) ", "", answer)
        matches = [t for t in tracks if t.artists and emby.normal(t.artists) == artist]
        return matches[0] if len(matches) == 1 else None

    async def _end_speech(self) -> None:
        """End this exchange without speaking, resuming listening or pausing a player."""
        from .station_cli import send as cli_send

        await self.cancel_dialog()
        assistant = getattr(self.svc, "assistant", None)
        if assistant:
            assistant.stop(self.device_id)
        await cli_send("cancel")

    def _remember_command(self, *events):
        # Record before the first await in the actual handler. A replay may
        # arrive while an adapter is still waiting for the device.
        if not hasattr(self, "_command_receipts"):
            self._command_receipts = deque(maxlen=64)
        self._command_receipts.extend((self.session_id, key) for key in events if key)

    async def _answer(self, ref: str, request_id: str, seq: int, text: str) -> None:
        assistant = getattr(self.svc, "assistant", None)
        event_id = ref or request_id
        receipts = getattr(self, "_command_receipts", None)
        if receipts and event_id and (self.session_id, event_id) in receipts:
            await self._speak_sentences(ref, request_id, seq, _aiter([]), [], False)
            return
        # A proposal belongs to one turn on this connection only. A newer
        # input or cancellation also invalidates a prediction still in flight.
        turn = self._command_turn = object()
        search = getattr(self, "_search_offer", None)
        if search and not (search[0] == self.session_id and time.monotonic() < search[1]):
            self._search_offer = None
            search = None
        offer = getattr(self, "_command_offer", None)
        if offer and not (offer[0] == self.session_id and time.monotonic() < offer[1]):
            self._command_offer = None
            offer = None
        if assistant:
            notification = await assistant.notification(self.device_id, text, ref, request_id)
            if notification is not None:
                await self._speak_sentences(ref, request_id, seq, _aiter([notification.text] if notification.text else []), [], False)
                return
        text = strip_wake_word(text)
        # GigaAM can spell the standalone command in Latin letters. Never
        # substitute inside a title, question or dictated sentence.
        if re.fullmatch(r"stop[.!]?", text.strip(), re.I) and not (
                assistant and assistant.store.context(self.device_id).get("pending") in ("note_text", "schedule_label")):
            text = "Стоп"
        # Handle explicit silence before questions, player routing and free chat.
        # Bare «стоп» still controls playback outside a conversation.
        if intents.is_end_dialog(text) and not re.fullmatch(r"stop[.!]?", text.strip(), re.I):
            if not media_choices.stop_reply(text):
                await self._end_speech()
                return
        if not text.strip():
            await self.send_json(P.vins_response(ref, request_id, self.session_id, seq, "", speech=""))
            return
        if not hasattr(self, "_answer_users"):
            self._answer_users = {}
        self._answer_users[(ref, request_id)] = text
        # A reply belongs to one question in this conversation. Consume it before any await.
        def take_offer(name):
            offer = getattr(self, name, None)
            setattr(self, name, None)
            if offer and offer[0] == self.session_id and time.monotonic() < offer[1]:
                return offer
            return None

        title = take_offer("_media_domain_offer")
        player = take_offer("_player_offer")
        timer = take_offer("_timer_offer")
        songs = take_offer("_song_offer")
        track_offer = take_offer("_track_offer")
        media_offer = bool(title or player or songs or track_offer)
        if offer and not (media_offer or timer):
            session, expires, source_event, plan = offer
            yes = re.fullmatch(r"(?:да|подтверждаю|да[ ,]+(?:выполни|давай))[.!]?", text.strip(), re.I)
            no = re.fullmatch(r"(?:нет|отмена|не надо|не делай|отмени)[.!]?", text.strip(), re.I)
            if yes or no:
                if (yes and event_id and turn is self._command_turn and session == self.session_id
                        and time.monotonic() < expires and event_id != source_event
                        and command_plan.bind(assistant, self.device_id, plan) == plan):
                    self._command_offer = None
                    self._remember_command(source_event, event_id)
                    return await self._dispatch(ref, request_id, seq, plan.command, None, resolved=True)
                if no:
                    self._command_offer = None
                    await self._speak_sentences(ref, request_id, seq, _aiter(["Ничего не меняю."]), [], False)
                else:
                    await self._speak_sentences(ref, request_id, seq, _aiter(["Сейчас не могу это выполнить."]), [], False)
                return
        if media_choices.stop_reply(text):
            stopped = (assistant.stop_pending_choice(self.device_id, self.session_id, media_offer)
                       if assistant else media_offer)
            talking = assistant and assistant.conversational(self.device_id)
            _state = (getattr(self.svc.music, "player_states", None) or {}).get(self.device_id) or {}
            _playing = _state.get("PlayerState") == "Playing"
            _emby = getattr(self.svc, "emby", None)
            _tv_active = bool(_emby and _emby.active_for(self.device_id))
            if stopped or talking or (not _playing and not _tv_active):
                self._clear_offers(cancel=True)
                if talking:
                    assistant.stop(self.device_id)
                await self._speak_sentences(ref, request_id, seq, _aiter([]), [], False)
                return
        if media_offer and media_cancel(text):
            self._clear_offers()
            await self._speak_sentences(ref, request_id, seq, _aiter(["Хорошо, ничего не меняю."]), [],
                                        listen_on_question=False)
            return
        if not (timer or media_offer) and webtools.prefer_search(assistant, self.device_id, text):
            if not webtools._search_plan(text)[1]:
                self._search_offer = (self.session_id, time.monotonic() + 30)
                await self._speak_sentences(ref, request_id, seq, _aiter(["Что поискать в интернете?"]),
                                            [], True, force_listen=True)
                return
            return await self._conversation(ref, request_id, seq, text)
        if title or player:
            domain = media_reply(text, players=bool(player))
            if media_choices.repeat(text) or (domain and media_choices.uncertain(text)):
                # Repeat the same choice without extending its deadline or touching either player.
                self._media_domain_offer, self._player_offer = title, player
                prompt = "Музыку или телевизор?" if player else "Что включить: фильм или музыку?"
                await self._speak_sentences(ref, request_id, seq, _aiter([prompt]), [], False, force_listen=True)
                return
            if player:
                if domain == "video":
                    text = {"pause": "пауза на телевизоре", "resume": "продолжи на телевизоре",
                            "next": "дальше на телевизоре", "back": "назад на телевизоре"}.get(
                                player[2], "продолжи на телевизоре")
                elif domain == "music":
                    text = {"pause": "останови музыку", "resume": "продолжи музыку",
                            "next": "музыку дальше", "prev": "предыдущий трек"}.get(
                                player[2], "продолжи музыку")
            elif domain == "video":
                text = f"включи видео {title[2]}"
            elif domain == "music":
                text = f"включи песню {title[2]}"
        if timer and media_choices.repeat(text):
            self._timer_offer = timer
            await self._speak_sentences(ref, request_id, seq,
                _aiter(["На какое время поставить таймер?"]), [], listen_on_question=False, force_listen=True)
            return
        interpreted = timer_reply(interpret_voice(text), bool(timer))
        if interpreted is None:
            self._clear_offers()
            self._timer_offer = (self.session_id, time.monotonic() + 60)
            await self._speak_sentences(ref, request_id, seq,
                _aiter(["На какое время поставить таймер?"]), [], listen_on_question=False, force_listen=True)
            return
        # Normalization can discard a question mark after «пожалуйста».
        # Keep uncertainty when selecting or changing a timer.
        question = text.rstrip().endswith("?")
        text = interpreted.text
        if question and "?" not in text and assistant and (
                re.search(r"\bтаймер\w*\b", text, re.I)
                or assistant.store.context(self.device_id).get("pending") == "timer_choice"):
            text += "?"
        if interpreted.declined or interpreted.multiple_actions:
            self._clear_offers()
            speech = ("Хорошо, ничего не меняю." if interpreted.declined
                      else "Я услышала несколько действий. Какое выполнить первым?")
            await self._speak_sentences(ref, request_id, seq, _aiter([speech]), [],
                                        listen_on_question=interpreted.multiple_actions)
            return
        track_command = None
        if track_offer:
            if media_choices.repeat(text) and len(track_offer) > 4:
                self._track_offer = track_offer
                await self._speak_sentences(ref, request_id, seq, _aiter(track_offer[4]), [], False, force_listen=True)
                return
            # Spoken numbers are additive. Two partial recognitions must not select a different track.
            words = emby.normal(text).removesuffix(" пожалуйста").split()
            numbered = " ".join(emby.spoken_numbers(token) for token in words)
            number = re.fullmatch(r"(?:(?:выбери|включи) )?(?:номер )?(\d+(?: \d+)*)(?: дорожку)?", numbered)
            if number:
                if media_choices.uncertain(text) or not re.fullmatch(r"[1-9]\d?", number[1]):
                    self._track_offer = track_offer
                    await self._speak_sentences(ref, request_id, seq,
                        _aiter(["Назови один номер дорожки."]), [], False, force_listen=True)
                    return
                track_command = emby.Command(track_offer[2], value=int(number[1]), item_id=track_offer[3])
            elif intents.route(text, self.cfg.device.timezone) is None and intents.match_music(text) is None and emby.match(text, active=True) is None:
                self._track_offer = track_offer
                await self._speak_sentences(ref, request_id, seq,
                    _aiter(["Назови номер дорожки из списка."]), [], False, force_listen=True)
                return
        if songs:
            if media_choices.repeat(text):
                await self._ask_song(ref, request_id, seq, songs[2], explicit=True)
                return
            song = self._song_selection(text, *songs[2:])
            if song:
                await self._answer_music(ref, request_id, seq, ("song", song))
                return
            # A correction or an invalid number must not become a fresh playback search.
            numbered = emby.spoken_numbers(emby.normal(text)).removesuffix(" пожалуйста")
            if re.fullmatch(r"(?:(?:включи|выбери|запусти|поставь|давай|только не|не|а) )?"
                            r"(?:номер |вариант )?\d+(?: песню| трек| вариант)?(?: давай| а \d+)?", numbered):
                await self._ask_song(ref, request_id, seq, songs[2], explicit=True)
                return
        # Never reinterpret a response to a numbered choice or a dictation.
        source = self._answer_users.get((ref, request_id)) if not (timer or media_offer) else None
        topic = bool(source and search and search[0] == self.session_id and time.monotonic() < search[1])
        if timer:
            self._timer_offer = timer
        if search:
            self._search_offer = None
        await self._dispatch(ref, request_id, seq, text, track_command, source=source, turn=turn, topic=topic)

    async def _dispatch(self, ref, request_id, seq, text, track_command, source=None, turn=None, resolved=False, topic=False):
        assistant = getattr(self.svc, "assistant", None)
        can_plan = source and turn is self._command_turn and command_plan.available(assistant, self.device_id)
        if assistant and track_command is None:
            # event — идентификатор доставки события (messageId) для дедупликации
            # повторов одной и той же доставки; при его отсутствии каждая команда независима.
            reply = await assistant.handle(self.device_id, text, dialog=self.session_id,
                                           event=ref or request_id)
            if reply is not None:
                await self._speak_sentences(ref, request_id, seq, _aiter([reply.text] if reply.text else []), [], False,
                                            force_listen=reply.listen or assistant.conversational(self.device_id))
                return
        if track_command is None and media_choices.selection_request(text):
            await self._speak_sentences(ref, request_id, seq,
                _aiter(["Сейчас нет списка для выбора. Назови фильм или песню."]), [],
                listen_on_question=False, force_listen=True)
            return
        music_cmd = intents.match_music(text)
        if music_cmd and music_cmd[0] == "search" and intents.named_song(text):
            finder = getattr(self.svc.music, "song_candidates", None)
            if finder and self.svc.music.enabled:
                self._clear_offers()
                try:
                    tracks = await asyncio.wait_for(finder(music_cmd[1]), 3)
                except (TimeoutError, OSError, ValueError, httpx.HTTPError):
                    await self._speak_sentences(ref, request_id, seq,
                        _aiter(["Не удалось проверить песни в ЗГПД."]), [], listen_on_question=False)
                    return
                if len(tracks) > 1:
                    await self._ask_song(ref, request_id, seq, tracks)
                elif tracks:
                    await self._answer_music(ref, request_id, seq, ("song", tracks[0]))
                else:
                    await self._speak_sentences(ref, request_id, seq,
                        _aiter([f"Не нашла песню «{music_cmd[1]}» в ЗГПД."]), [], listen_on_question=False)
                return
        if lotok.match(text):
            if assistant:
                assistant.store.set_setting(self.device_id, "last_domain", "lotok")
            speech = await self.svc.lotok.clean()
            await self._speak_sentences(ref, request_id, seq, _aiter([speech]), [],
                                        listen_on_question=False)
            return
        vacuum_command = vacuum.match(text)
        if vacuum_command is not None:
            if assistant:
                assistant.store.set_setting(self.device_id, "last_domain", "vacuum")
            speech = await self.svc.vacuum.execute(vacuum_command)
            if assistant and self.svc.vacuum.last_ok and vacuum_command.action == "clean":
                # последняя успешная команда — подсказка для «а теперь помой», «отправь его…»
                assistant.store.set_setting(self.device_id, "vacuum_last",
                                            {"room": vacuum_command.room, "mode": vacuum_command.mode, "ts": time.time()})
            await self._speak_sentences(ref, request_id, seq, _aiter([speech]), [],
                                        listen_on_question=False)
            return
        tv = getattr(self.svc, "emby", None)
        tv_active = bool(tv and tv.active_for(self.device_id))
        if intents.resume_after_return(text):
            state = getattr(self, "_last_player_state", {})
            stream = str((state.get("CurrentlyPlaying") or {}).get("StreamId") or "")
            current = self.svc.music.sessions.get(self.device_id)
            fresh = 0 <= time.time() - getattr(self, "_last_player_state_at", 0) <= WHAT_STATE_FRESH_S
            player = self.svc.music.player_states.get(self.device_id) or {}
            if (not tv_active and fresh and state.get("PlayerState") == player.get("PlayerState") == "Paused"
                    and stream.isdigit() and str((player.get("CurrentlyPlaying") or {}).get("StreamId")) == stream
                    and current and current.current and current.current.id == stream):
                music_cmd = ("resume", "")
            else:
                await self._speak_sentences(ref, request_id, seq,
                    _aiter(["Что продолжить? Скажи, например, «продолжи музыку»."]),
                    [], listen_on_question=False, force_listen=True)
                return
        tv_command = track_command or emby.match(text, active=tv_active)
        # Emby also recognizes a bare "что играет" when a screen is active.
        # Explicit video questions never match the music status intent.
        if (tv_command and tv_command.action == "what" and music_cmd == ("what", "")
                and self._playing_now() and re.fullmatch(r"что (?:сейчас )?играет[?.!]?", text.strip(), re.I)):
            tv_command = None
        # The TV parser can treat an arbitrary «поставь ...» as a video when TV is active.
        if tv_command and tv_command.action == "play" and intents.volume_request(text):
            tv_command = None
        lookup = getattr(tv, "exact_playback_titles", None)
        if lookup and track_command is None and music_cmd and music_cmd[0] == "search" and emby.match(text) is None:
            bare = emby.match(text, active=True)
            if bare and bare.action == "play":
                try:
                    candidates = await asyncio.wait_for(lookup(bare.title), 3)
                except (TimeoutError, OSError, ValueError, httpx.HTTPError):
                    candidates = []
                if candidates:
                    music_catalogue = getattr(self.svc.music, "has_exact_catalog_title", None)
                    also_music = False
                    if getattr(self.svc.music, "enabled", False) and music_catalogue:
                        try:
                            also_music = await asyncio.wait_for(music_catalogue(bare.title), 2)
                        except (TimeoutError, OSError, ValueError, httpx.HTTPError):
                            also_music = True
                    if also_music:
                        self._media_domain_offer = (self.session_id, time.monotonic() + 60, bare.title)
                        await self._speak_sentences(ref, request_id, seq,
                            _aiter(["Что включить: видео в Эмби или музыку в ЗГПД? "
                                    "Можно ответить: фильм или музыка."]), [],
                            listen_on_question=False, force_listen=True)
                        return
                    if len(candidates) > 1:
                        picks = [{k: item[k] for k in ("Id", "Name", "Type", "ProductionYear") if k in item}
                                 for item in candidates[:4]]
                        if assistant:
                            assistant.store.set_context(self.device_id, pending="media_choice", choices=picks,
                                media_command={"action": "find"}, dialog=self.session_id)
                        choices = "; ".join(f"{i}: {item['Name']} {item.get('ProductionYear') or ''}".rstrip()
                                            for i, item in enumerate(picks, 1))
                        await self._speak_sentences(ref, request_id, seq,
                            _aiter([f"Нашла несколько вариантов: {choices}. Какой включить?"]), [],
                            listen_on_question=True)
                        return
                    item = candidates[0]
                    tv_command = emby.Command("play", item["Name"], item["Type"], item_id=item["Id"])
                else:
                    # No exact video match: keep normal music search, even if the TV was used earlier.
                    tv_command = None

        _amb_pair = {"pause": "pause", "resume": "resume", "next": "next", "back": "prev"}
        if (tv is not None and tv_command is not None and music_cmd is not None and _amb_pair.get(tv_command.action) == music_cmd[0]
                and (self.svc.music.player_states.get(self.device_id) or {}).get("PlayerState")
                    in (("Playing", "Paused") if music_cmd[0] == "resume" else ("Playing",))
                and not re.search(r"музык\w*|музыч\w*|песн\w*|трек\w*|волн\w*|эмби|emby|телевизор\w*|\bтв\b|фильм\w*|сериал\w*",
                                  text.lower())):
            action = tv_command.action
            self._player_offer = (self.session_id, time.monotonic() + 60, action)
            verb = {"pause": "остановить", "resume": "продолжить", "next": "дальше", "back": "назад"}[action]
            await self._speak_sentences(ref, request_id, seq,
                                        _aiter([f"Что {verb}: музыку или телевизор?"]),
                                        [], listen_on_question=True)
            return
        if resolved and tv_command and tv is None:
            await self._speak_sentences(ref, request_id, seq, _aiter(["Телевизор недоступен."]), [], False)
            return
        if tv_command is not None and tv is not None:
            if assistant:
                assistant.store.set_setting(self.device_id, "last_domain", "tv")
            if isinstance(tv, emby.Emby) and tv_command.action in ("play", "episode", "season"):
                # Close the station's initial request promptly on a slow start.
                # As with music, deliver the final result under a fresh request id.
                async def waiting():
                    nonlocal ref, request_id, seq
                    original = self._answer_users.pop((ref, request_id), None)
                    await self._speak_sentences(ref, request_id, seq,
                        _aiter(["Жду, пока телевизор откроет Эмби."]), [], False)
                    ref, request_id, seq = "", str(uuid.uuid4()), 0
                    if original:
                        self._answer_users[(ref, request_id)] = original

                try:
                    speech = await tv.execute(tv_command, self.device_id, on_wait=waiting)
                except BaseException:
                    self._answer_users.pop((ref, request_id), None)
                    raise
            else:
                speech = await tv.execute(tv_command, self.device_id)
            if tv_command.action in ("audio_list", "sub_list") and getattr(tv, "last_track_item", None):
                index_action = "audio_index" if tv_command.action == "audio_list" else "subtitle_index"
                _track_lines = speech.splitlines()
                self._track_offer = (self.session_id, time.monotonic() + 60, index_action, tv.last_track_item, _track_lines)
                await self._speak_sentences(ref, request_id, seq, _aiter(_track_lines), [],
                                            listen_on_question=False, force_listen=True)
                return
            if assistant:
                assistant.media_dialogue.remember(self.device_id, self.session_id,
                                                  getattr(tv, "last_series", None), tv_command,
                                                  bool(DENY_RE.search(text.lower())))
            choices = getattr(tv, "last_choices", [])
            if assistant and choices and tv_command.action in ("play", "episode", "season", "find"):
                assistant.store.set_context(self.device_id, pending="media_choice", choices=choices,
                                            media_command=asdict(tv_command), dialog=self.session_id,
                                            require_explicit_play=bool(DENY_RE.search(text.lower())
                                                                       or re.search(r"[?…]|\.{2,}", text)))
                if tv_command.action == "play" and len(choices) > 1:
                    items = "; ".join(media_choices.describe(choices, i) for i in range(1, len(choices) + 1))
                    speech = f"Нашла несколько вариантов: {items}. Какой включить?"
                elif tv_command.action != "find":
                    speech += " Какой вариант включить?"
            await self._speak_sentences(ref, request_id, seq, _aiter([speech]), [],
                                        listen_on_question=True)
            return
        intent = intents.match(text, timezone=self.cfg.device.timezone)
        if intent is not None and not (music_cmd and music_cmd[0] in ("pause", "resume")):
            if intent.end_dialog:
                await self._end_speech()
                return
            if intent.reset_dialog:
                if assistant:
                    assistant.media_dialogue.references.pop(self.device_id, None)
                    assistant.media_dialogue.pending.pop(self.device_id, None)
                self.svc.dialog.reset(self.device_id)
            directives = list(intent.directives)
            if any(d.get("name") == "player_pause" for d in directives):
                # «стоп/хватит» — глушим реальный плеер через локальный CLI станции
                from .station_cli import send as cli_send

                if await cli_send("pause"):
                    directives = [d for d in directives if d.get("name") != "player_pause"]
            await self._speak_sentences(ref, request_id, seq, _aiter([intent.text] if intent.text else []),
                                        directives, listen_on_question=False)
            return
        if music_cmd and music_cmd[0] in ("like", "dislike") and self.device_id not in self.svc.music.sessions:
            music_cmd = None  # «мне нравится» без играющей музыки — обычный разговор
        if music_cmd is not None:
            await self._answer_music(ref, request_id, seq, music_cmd)
            return

        if topic and turn is self._command_turn and webtools.topic_reply(source):
            return await self._conversation(ref, request_id, seq, "Поищи в интернете " + source)
        if (can_plan and turn is self._command_turn and command_plan.domains(source)
                and command_plan.available(assistant, self.device_id)):
            session = self.session_id
            plan = await command_plan.propose(source, assistant.svc.cfg.llm)
            if turn is not self._command_turn or session != self.session_id:
                return
            if plan and (plan := command_plan.bind(assistant, self.device_id, plan)):
                if not plan.confirm:
                    if plan.action:
                        self._remember_command(ref or request_id)
                    return await self._dispatch(ref, request_id, seq, plan.command, None, resolved=True)
                self._command_offer = (self.session_id, time.monotonic() + 45, ref or request_id, plan)
                await self._speak_sentences(ref, request_id, seq,
                    _aiter([f"Я поняла так: «{plan.command}». Выполнить?"]), [], True, force_listen=True)
                return

        if resolved or unhandled_device_request(text):
            await self._speak_sentences(ref, request_id, seq,
                _aiter(["Не поняла, что выполнить. Скажи, какое действие нужно и с чем?"]), [],
                listen_on_question=True)
            return

        await self._conversation(ref, request_id, seq, text)

    async def _conversation(self, ref, request_id, seq, text):
        assistant = getattr(self.svc, "assistant", None)

        async def llm_sentences():
            if assistant:
                assistant.media_dialogue.references.pop(self.device_id, None)
                assistant.media_dialogue.pending.pop(self.device_id, None)
                assistant.store.set_setting(self.device_id, "last_domain", "conversation")
            spoken = False
            try:
                async for s in self.svc.dialog.stream(self.device_id, text,
                                                     speaker="f" if self._last_female else None):
                    spoken = True
                    yield s
            except Exception:
                log.exception("Ошибка LLM")
            if not spoken:
                if webtools._search_plan(text)[0]:
                    yield "Не получилось подготовить ответ по результатам поиска. Попробуй ещё раз."
                    return
                # модель недоступна — хотя бы озвучим данные из интернета, если они есть
                try:
                    from .webtools import context_for

                    ctx = await context_for(text)
                except Exception:  # noqa: BLE001
                    ctx = None
                yield ctx or "Мозг сейчас недоступен, попробуй через минуту."

        # Свободная беседа продолжается после любого содержательного ответа, а
        # не только если модель закончила его вопросительным знаком.
        if assistant:
            assistant.continue_conversation(self.device_id)
        # В режиме беседы не ждём всю модель: первая фраза озвучивается сразу,
        # а слушать дальше гарантирует режим беседы (force_listen).
        conversing = bool(assistant and assistant.conversational(self.device_id))
        await self._speak_sentences(ref, request_id, seq, llm_sentences(), [],
                                    listen_on_question=self.cfg.llm.listen_after_question,
                                    force_listen=conversing,
                                    wait_for_complete=not conversing,
                                    notice_after=_CONVERSATION_NOTICE_S if conversing else None)

    async def _speak_sentences(self, ref: str, request_id: str, seq: int, sentences, directives: list[dict],
                               listen_on_question: bool, force_listen: bool = False,
                               wait_for_complete: bool = False, notice_after: float | None = None) -> None:
        """Конвейер: фразы (из LLM) -> TTS -> один непрерывный Ogg/Opus поток к станции.

        Vins.VinsResponse уходит, когда готов звук первой фразы; если LLM к этому моменту
        ещё пишет, ждём её не дольше hold_response_ms, чтобы в ответе был полный текст
        и правильный should_listen. В беседе решение слушать уже принято."""
        queue: asyncio.Queue = asyncio.Queue()
        collected: list[str] = []
        llm_done = asyncio.Event()
        t_resp = time.monotonic()
        first_audio = False
        self._speaker_busy(time.time() + 10, "tts")

        async def producer():
            try:
                async for s in sentences:
                    # Модель любит начинать фразу с «бля» — зачин вырезается до озвучки.
                    s = _strip_leading_mat(s)
                    collected.append(s)
                    for part in tts_list_parts(s):
                        await queue.put(part)
            finally:
                llm_done.set()
                await queue.put(None)

        prod = self._spawn(producer())
        enc = None
        sid = 0
        try:
            while True:
                # Только в свободном диалоге. Подсказка звучит в том же потоке,
                # но не входит в историю ответа и не отменяет генерацию.
                notice = False
                if notice_after is not None:
                    try:
                        s = await asyncio.wait_for(queue.get(), notice_after)
                    except TimeoutError:
                        notice = True
                        s = "Секунду."
                    notice_after = None
                else:
                    s = await queue.get()
                if s is None:
                    break
                if not s.strip(" .,!?—"):
                    continue
                try:
                    pcm, rate = await self.svc.tts.synth_pcm(s)
                except Exception:
                    log.exception("Ошибка TTS")
                    continue
                if not pcm.size or (notice and not queue.empty()):
                    continue
                if enc is None:
                    if wait_for_complete:
                        await llm_done.wait()
                    elif not notice and not force_listen:
                        try:
                            await asyncio.wait_for(llm_done.wait(), self.cfg.llm.hold_response_ms / 1000)
                        except asyncio.TimeoutError:
                            pass
                    text = s if notice else " ".join(collected)
                    assistant = getattr(self.svc, "assistant", None)
                    is_dialog_answer = bool(getattr(self, "_answer_users", {}).get((ref, request_id)))
                    in_conversation = bool(assistant and is_dialog_answer and assistant.conversational(self.device_id))
                    listen = force_listen or in_conversation or (listen_on_question and llm_done.is_set() and text.rstrip().endswith("?"))
                    await self.send_json(P.vins_response(ref, request_id, self.session_id, seq, text, speech=text,
                                                         directives=directives, should_listen=listen))
                    sid = self._next_out_stream
                    self._next_out_stream += 2
                    await self.send_json(P.tts_speak(ref, sid))
                    enc = OggOpusStreamEncoder()
                    self._active_out = {"sid": sid, "ref": ref, "request_id": request_id}
                else:
                    await self._send_audio(sid, enc.silence(0.08))
                data = enc.add(pcm, rate)
                await self._send_audio(sid, data)
                timing = getattr(self, "_voice_timing", None)
                if (not notice and data and timing and (timing.ref, timing.request_id) == (ref, request_id)
                        and (b"OpusHead" not in data or data.count(b"OggS") > 2)):
                    timing.stats["reply_ms"] = round((time.monotonic() - timing.started) * 1000)
                    self._voice_timing = None
                    self.svc.recognizer.note_reply(timing.stats["reply_ms"], timing.stats.get("quiet_ms"))
                previous = getattr(self, "_speech_reference", None) if first_audio else None
                self._forget_reference()
                self._speech_reference = overlap.append_speech(previous, pcm, rate)
                if not first_audio:
                    first_audio = True
                    log.info("Первый звук через %.2fс после начала ответа", time.monotonic() - t_resp)
                self._speech_until = max(time.monotonic(), getattr(self, "_speech_until", 0)) + len(pcm) / max(rate, 1)
                self._speech_expiry = asyncio.get_running_loop().call_later(
                    max(0, self._speech_until - time.monotonic()), self._forget_reference)
                self._speaker_busy(time.time() + len(pcm) / max(rate, 1) + 0.5, "tts")
        finally:
            prod.cancel()
            self._speaker_busy(time.time(), "tts")
        if enc is None:  # нечего озвучивать (например, команда громкости)
            await self.send_json(P.vins_response(ref, request_id, self.session_id, seq, " ".join(collected),
                                                 speech="", directives=directives))
            getattr(self, "_answer_users", {}).pop((ref, request_id), None)
            return
        await self._send_audio(sid, enc.close())
        await self.send_json(P.stream_control(sid))
        self._active_out = None
        original = getattr(self, "_answer_users", {}).pop((ref, request_id), None)
        assistant = getattr(self.svc, "assistant", None)
        if original and assistant and collected:
            assistant.record(self.device_id, original, " ".join(collected))

    async def _send_audio(self, sid: int, data: bytes) -> None:
        for chunk in split_ogg_pages(data):
            await self.send_bytes(frame_stream(sid, chunk))

    async def _on_tts_generate(self, header: dict, payload: dict) -> None:
        ogg = await self.svc.tts.synth(payload.get("text") or "")
        await self.stream_tts(header.get("messageId", ""), ogg)

    async def speak_directives(self, directives: list[dict], text: str = "") -> None:
        """Отправить станции директивы штатным путём (VinsResponse + TTS при наличии текста)."""
        if not text:
            # Команда вне голосового запроса не имеет refMessageId. Прошивка
            # игнорирует такую AliceResponse; независимые команды идут Push.
            await self.send_json(P.directive("System", "Push", {"directives": directives},
                                             ack=int(time.time() * 1000)))
            return
        await self._speak_sentences("", str(uuid.uuid4()), 0, _aiter([text] if text else []), directives, False)

    async def say_unsolicited(self, text: str) -> None:
        """Озвучить текст без запроса станции: VinsResponse + TTS (для /_say и своего wake-word)."""
        request_id = str(uuid.uuid4())
        await self._speak_sentences("", request_id, 0, _aiter([text]), [], listen_on_question=False)

    async def stream_tts(self, ref: str, ogg: bytes) -> None:
        sid = self._next_out_stream
        self._next_out_stream += 2
        await self.send_json(P.tts_speak(ref, sid))
        await self._send_audio(sid, ogg)
        await self.send_json(P.stream_control(sid))


async def _aiter(items):
    for x in items:
        yield x


def _strip_wake_word(text: str) -> str:
    """Яндекс не включает фразу активации в результат ASR — убираем, если ASR её услышал."""
    rest = strip_wake_word(text)
    return rest[:1].upper() + rest[1:] if rest else ""


# модель любит начинать фразу с «бля» — вырезаем этот зачин перед озвучкой
_LEADING_MAT = re.compile(
    r"^\s*(?:ну\s+)?(?:бля(?:дь)?|блин|нахуй|твою\s+мать|ёб\s+твою\s+мать|ёпта|эх\s+ты)"
    r"\s*[,.\-—!?]*\s*",
    re.I,
)


def _strip_leading_mat(text: str) -> str:
    prev = None
    while prev != text:
        prev = text
        text = _LEADING_MAT.sub("", text, count=1)
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    return text


def _log_task_error(t: asyncio.Task) -> None:
    if not t.cancelled() and t.exception() is not None:
        log.error("Ошибка в задаче", exc_info=t.exception())
