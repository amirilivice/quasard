"""Распознавание речи (локальный GigaAM или совместимый HTTP-сервер) и детектор конца фразы (Silero VAD).

Настоящий uniproxy сам решает, когда пользователь договорил: шлёт ASR.Result c
endOfUtt=true и закрывает входной поток. Станция до этого продолжает слать микрофон,
поэтому VAD на нашей стороне обязателен.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import threading
import time
import unicodedata
import wave

from collections import deque
from pathlib import Path
from statistics import median

import numpy as np

from .audio import ASR_RATE
from .config import AsrCfg
from .quiet_speech import QuietSpeech, continuous_tone

log = logging.getLogger("asr")


# ---------------------------------------------------------------- VAD

class _SileroVad:
    """Silero VAD v6 (assets/silero_vad.onnx, MIT, github.com/snakers4/silero-vad) через onnxruntime,
    окна по 512 сэмплов.

    Модель рекуррентная: состояние (h, c) и 64 сэмпла контекста переносим между вызовами,
    иначе на коротких кусках она «не успевает разогреться» и пропускает речь.
    """

    WINDOW = 512
    CONTEXT = 64
    MODEL = Path(__file__).parent / "assets" / "silero_vad.onnx"

    def __init__(self) -> None:
        import onnxruntime  # type: ignore

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = opts.intra_op_num_threads = 1
        opts.log_severity_level = 4
        self._session = onnxruntime.InferenceSession(str(self.MODEL), providers=["CPUExecutionProvider"],
                                                     sess_options=opts)
        self._lock = threading.Lock()

    def new_state(self) -> dict:
        return {"h": np.zeros((1, 1, 128), dtype=np.float32), "c": np.zeros((1, 1, 128), dtype=np.float32),
                "ctx": np.zeros(self.CONTEXT, dtype=np.float32)}

    def probs(self, pcm: np.ndarray, state: dict) -> np.ndarray:
        n = len(pcm) // self.WINDOW
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        windows = np.asarray(pcm[: n * self.WINDOW], dtype=np.float32).reshape(n, self.WINDOW)
        prev = np.concatenate([state["ctx"][None, :], windows[:-1, -self.CONTEXT:]], axis=0)
        batch = np.concatenate([prev, windows], axis=1)
        with self._lock:
            out, state["h"], state["c"] = self._session.run(None, {"input": batch, "h": state["h"], "c": state["c"]})
        state["ctx"] = windows[-1, -self.CONTEXT:].copy()
        return np.asarray(out, dtype=np.float32).reshape(-1)[:n]


_silero: _SileroVad | None = None
_silero_failed = False


def _get_silero() -> _SileroVad | None:
    global _silero, _silero_failed
    if _silero is None and not _silero_failed:
        try:
            _silero = _SileroVad()
        except Exception as e:  # noqa: BLE001
            log.warning("Silero VAD недоступен (%s), использую энергетический VAD", e)
            _silero_failed = True
    return _silero


class EndpointDetector:
    """Решает, закончилась ли фраза, по накопленному PCM 16 кГц."""

    def __init__(self, cfg: AsrCfg) -> None:
        self.cfg = cfg
        self._silero = _get_silero()
        self._flags: list[bool] = []  # речь/не речь по окнам
        self._win = _SileroVad.WINDOW
        self._audio = np.zeros(0, dtype=np.float32)  # всё полученное аудио
        self._done = 0  # сколько сэмплов уже размечено
        self._vad_state = self._silero.new_state() if self._silero else None
        self.speech_started = False
        self._realigned = False
        self._quiet = QuietSpeech(self._silero, self.cfg.vad_threshold) if self._silero else None

    def feed(self, chunk: np.ndarray) -> None:
        if chunk.size == 0:
            return
        self._audio = np.concatenate([self._audio, chunk])
        n = (len(self._audio) - self._done) // self._win
        if n == 0:
            return
        block = self._audio[self._done: self._done + n * self._win]
        if self._silero is not None:
            flags = (self._silero.probs(block, self._vad_state) >= self.cfg.vad_threshold).tolist()
            # Do not let the activation buffer count towards a quiet command.
            skip = max(0, self._start_window - len(self._flags))
            if skip < n:
                extra = self._quiet.detect(block[skip * self._win:])
                for i, heard in enumerate(extra, skip):
                    flags[i] |= heard
        else:
            w = block.reshape(n, self._win)
            rms = np.sqrt(np.mean(w * w, axis=1) + 1e-12)
            flags = (20 * np.log10(rms) > self.cfg.vad_energy_db).tolist()
        self._done += n * self._win
        self._flags.extend(flags)
        # речь считается начавшейся после ~100 мс подряд (не считая фразы активации)
        if not self.speech_started:
            run = 0
            for f in self._flags[self._start_window:]:
                run = run + 1 if f else 0
                if run >= 3:
                    self.speech_started = True
                    break

    _start_window = 0  # с какого окна ищем речь команды
    SPOTTER_TAIL = 10  # ~320 мс: «Алиса» обычно заходит за маркер конца активации

    def mark_spotter_end(self) -> None:
        """Станция прислала streamcontrol action=2: до этого шёл 2-секундный буфер с «Алиса»."""
        self._start_window = -(-len(self._audio) // self._win) + self.SPOTTER_TAIL
        self.speech_started = False
        self._realigned = False
        self._quiet = QuietSpeech(self._silero, self.cfg.vad_threshold) if self._silero else None

    def has_speech(self) -> bool:
        """Есть ли хоть какие-то окна речи — тихая речь ниже порога не потеряется."""
        return any(self._flags[self._start_window:])

    @property
    def duration_ms(self) -> int:
        return max(0, len(self._flags) - self._start_window) * self._win * 1000 // ASR_RATE

    def _last_voice(self) -> int | None:
        if not self.speech_started:
            return None
        hints = self._quiet.hints if self._quiet else ()
        for index in range(len(self._flags) - 1, self._start_window - 1, -1):
            if self._flags[index] or (hints and hints[index - self._start_window]):
                return index
        return None

    def trailing_quiet_ms(self) -> int | None:
        """Длительность тишины по разметке звука, без сетевой задержки."""
        last = self._last_voice()
        if last is not None:
            return (len(self._flags) - last - 1) * self._win * 1000 // ASR_RATE
        return None

    def pause_marker(self) -> tuple[int, int] | None:
        """Граница уверенной речи с учётом тихих слогов. Не завершает запись."""
        last = self._last_voice()
        if last is not None and self.duration_ms < self.cfg.max_utterance_ms:
            if (len(self._flags) - last - 1) * self._win * 1000 >= 320 * ASR_RATE:
                return self._start_window, last
        return None

    def is_end(self) -> bool:
        ms_per = self._win * 1000 / ASR_RATE
        if self.duration_ms >= self.cfg.max_utterance_ms:
            return True
        if not self.speech_started:
            return self.duration_ms >= self.cfg.no_speech_timeout_ms
        need = int(self.cfg.vad_silence_ms / ms_per)
        tail = self._flags[-need:]
        return len(tail) >= need and not any(tail)

    def _recover_quiet_speech(self) -> None:
        """At finalization only, recheck weak evidence between 32 ms boundaries."""
        if not self._quiet or self.has_speech() or sum(self._quiet.hints) < 2:
            return
        start = self._start_window
        n = len(self._flags) - start - 1
        if n < 3:
            return
        # A vowel split across frames can lose its acoustic support before
        # the probability peaks. Retry once with fresh state after the wake
        # tail, moving the boundaries 16 ms. Same PCM, gain and thresholds.
        offset = start * self._win + self._win // 2
        retry = QuietSpeech(self._silero, self.cfg.vad_threshold)
        matches = retry.detect(self._audio[offset:offset + n * self._win])
        if not any(matches):
            return
        self._realigned = True
        # Each shifted frame overlaps two originals. Preserve both edges,
        # including a quiet negation before a verb, for the existing trimmer.
        for i, (hit, hint) in enumerate(zip(matches, retry.hints)):
            if hit:
                self._flags[start + i:start + i + 2] = [True, True]
            if hint:
                self._quiet.hints[i:i + 2] = [True, True]

    PAD_MS = 480
    MAX_GAP_MS = 300

    def _windows(self, ms: int) -> int:
        return max(1, ms * ASR_RATE // 1000 // self._win)

    def tail_complete(self, marker: tuple[int, int]) -> bool:
        """Further silence won't lengthen speech_only. Still compare all samples at the endpoint."""
        pad = self._windows(self.PAD_MS)
        gap = self._windows(self.MAX_GAP_MS)
        return len(self._flags) - marker[1] - 1 >= pad + gap

    def speech_only(self, pcm: np.ndarray, pad_ms: int = PAD_MS, max_gap_ms: int = MAX_GAP_MS) -> np.ndarray:
        """Вырезает тишину по разметке VAD: обрезает края и сжимает длинные паузы.

        Модели меньше работы, а в паузах не появляются «призрачные» слова."""
        self._recover_quiet_speech()
        # A stray positive on a continuous electronic tone is insufficient.
        # Never override a sustained detection or include the wake buffer.
        if self._quiet and not self.speech_started and self.has_speech():
            samples = self._audio[self._start_window * self._win:self._done]
            if continuous_tone(samples.reshape(-1, self._win)):
                self._flags[self._start_window:] = [False] * (len(samples) // self._win)
        # Short replies recovered only by the shifted detector can lose
        # consonants when trimmed. Keep the original short clip intact, but
        # never bypass trimming of the station's wake buffer or long silence.
        if self._realigned and not self._start_window and len(pcm) <= 3 * ASR_RATE:
            return pcm
        # At low volume, the first confident vowel can follow an entire
        # short word («не»). Keep its lead-in and soft syllables in pauses.
        flags = np.array(self._flags, dtype=bool)
        if not flags.any():
            return pcm
        if self._quiet and self._quiet.hints and self.has_speech():
            # A quiet first word (especially a negation) must survive even when
            # only the second half of a sentence was strong enough to trigger VAD.
            flags[self._start_window:] |= self._quiet.hints
        win, pad = self._win, self._windows(pad_ms)
        keep = flags.copy()
        for shift in range(1, pad + 1):  # расширяем речь на pad окон в обе стороны
            keep[shift:] |= flags[:-shift]
            keep[:-shift] |= flags[shift:]
        max_gap = self._windows(max_gap_ms)
        out, gap = [], 0
        for i, k in enumerate(keep):
            gap = 0 if k else gap + 1
            if k or gap <= max_gap:
                out.append(pcm[i * win:(i + 1) * win])
        out.append(pcm[len(flags) * win:] if keep[-1] else pcm[:0])
        return np.concatenate(out) if out else pcm


# ---------------------------------------------------------------- ASR

class Recognizer:
    """GigaAM локально либо совместимый /audio/transcriptions с локальным резервом."""

    def __init__(self, cfg: AsrCfg, state_dir: str | None = None) -> None:
        self.cfg = cfg
        self._model = None
        self._local_ready = False
        self.last_decode = None
        self._reply_times: deque[tuple[int, int | None]] = deque(maxlen=20)
        self._model_load_lock = threading.Lock()
        self._lock = threading.Lock()
        self._cloud_down_until = 0.0
        self._cloud_429s = 0
        self._cloud_slow = 0
        self._state_path = os.path.join(state_dir, "asr_cloud.json") if state_dir and cfg.engine == "openai" else None
        self._load_cloud_state()

    def _load_cloud_state(self) -> None:
        """Пауза облачного ASR переживает рестарт: иначе после каждого деплоя
        первая же фраза снова долбит выключенный облачный тариф."""
        if not self._state_path:
            return
        try:
            with open(self._state_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        remain = float(data.get("until", 0) or 0) - time.time()
        if remain <= 0:
            return
        self._cloud_down_until = time.monotonic() + remain
        self._cloud_429s = int(data.get("n429", 0) or 0)
        self._cloud_slow = int(data.get("nslow", 0) or 0)

    def _save_cloud_state(self) -> None:
        if not self._state_path:
            return
        data = {"until": time.time() + (self._cloud_down_until - time.monotonic()),
                "n429": self._cloud_429s, "nslow": self._cloud_slow}
        tmp = self._state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self._state_path)
        except OSError as exc:
            log.warning("Состояние облачного ASR не записано: %s", exc)

    def load(self) -> None:
        _get_silero()
        if self.cfg.engine == "openai" and not self.cfg.preload_local:
            return
        self._ensure_gigaam()

    def _ensure_gigaam(self) -> None:
        with self._model_load_lock:
            if self._model is not None:
                return
            import gigaam  # type: ignore
            import torch

            name = self.cfg.model if self.cfg.engine == "gigaam" else self.cfg.local_model
            device = self.cfg.device if self.cfg.device != "auto" else ("cuda" if torch.cuda.is_available() else "cpu")
            log.info("Загрузка GigaAM '%s' (device=%s)...", name, device)
            self._model = gigaam.load_model(name, device=device)
            try:
                self._transcribe_gigaam(np.zeros(ASR_RATE, dtype=np.float32))
            except Exception:
                self._model = None
                raise
            self._local_ready = True
            log.info("GigaAM загружен")

    def _transcribe_gigaam(self, pcm: np.ndarray) -> str:
        import torch

        m = self._model
        with self._lock, torch.inference_mode():
            wav = torch.from_numpy(np.ascontiguousarray(pcm, dtype=np.float32)).to(m._device).to(m._dtype).unsqueeze(0)
            length = torch.full([1], wav.shape[-1], device=m._device)
            encoded, encoded_len = m.forward(wav, length)
            return m._decode(encoded, encoded_len, length)[0][0].strip()

    def _transcribe_local(self, pcm: np.ndarray) -> str:
        self._ensure_gigaam()
        return self._transcribe_gigaam(pcm[: 24 * ASR_RATE])  # .transcribe GigaAM — до 25 с

    def _transcribe_openai(self, pcm: np.ndarray) -> str:
        import httpx

        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(ASR_RATE)
            w.writeframes((np.clip(pcm, -1, 1) * 32767).astype(np.int16).tobytes())
        r = httpx.post(
            self.cfg.base_url.rstrip("/") + "/audio/transcriptions",
            headers={"Authorization": f"Bearer {self.cfg.api_key}"},
            files={"file": ("speech.wav", buf.getvalue(), "audio/wav")},
            data={"model": self.cfg.model, "language": self.cfg.language},
            timeout=httpx.Timeout(self.cfg.cloud_timeout_s,
                                  connect=min(self.cfg.cloud_timeout_s, self.cfg.cloud_connect_timeout_s)),
        )
        r.raise_for_status()
        return r.json().get("text", "").strip()

    @staticmethod
    def _normalize(pcm: np.ndarray) -> np.ndarray:
        # станция отдаёт очень тихий сигнал после VQE (пик ~ -40 дБ) — нормализуем
        peak = float(np.abs(pcm).max())
        if peak > 1e-5:
            pcm = pcm * min(0.5 / peak, 300.0)
        return pcm

    def local_variant(self, pcm: np.ndarray, *, pad: int = 0, speed: float = 1.) -> str:
        """One local decode of the same recording. No cloud requests or shared state changes."""
        if pad:
            pcm = np.pad(pcm, (pad, pad))
        if speed != 1.:
            pcm = np.interp(np.arange(0, pcm.size, speed), np.arange(pcm.size), pcm).astype(np.float32)
        return _usable_transcript(self._transcribe_local(self._normalize(pcm)), self.cfg.language)

    def note_reply(self, reply_ms: int, quiet_ms: int | None) -> None:
        # Only the first real audio packet counts. Never retain the request here.
        self._reply_times.append((reply_ms, quiet_ms))

    def _recent_replies(self) -> dict:
        samples = list(self._reply_times)
        if not samples:
            return {"count": 0}
        after = [ms for ms, _ in samples]
        result = {"count": len(after), "within_2s": sum(ms <= 2000 for ms in after),
                  "median_ms": round(median(after)), "max_ms": max(after)}
        total = [ms + quiet for ms, quiet in samples if quiet is not None]
        if total:
            result["with_pause"] = {"count": len(total), "median_ms": round(median(total)),
                                    "within_2s": sum(ms <= 2000 for ms in total)}
        return result

    def diagnostics(self) -> dict:
        return {"local_ready": self._local_ready, "last": self.last_decode, "recent": self._recent_replies(),
                "cooldown_s": max(0, int(self._cloud_down_until - time.monotonic()))}

    def _result(self, start, backend, text, *, prepared=False, stats=None):
        # The calling session owns this dict, even when two worker threads finish together.
        if stats is None:
            stats = {}
        stats.update(backend=backend, ms=round((time.monotonic() - start) * 1000), recognized=bool(text))
        if prepared:
            stats["prepared"] = True
        self.last_decode = stats
        return text

    def _remote_text(self, pcm):
        # Отмена ожидания в asyncio не останавливает синхронный HTTP-запрос.
        # Запоздавший результат не должен менять паузу после более нового вызова.
        self._remote_attempt = attempt = object()
        try:
            text = self._transcribe_openai(pcm)
        except Exception as exc:
            if self._remote_attempt is attempt:
                self._note_cloud_failure(exc)
            return ""
        if self._remote_attempt is attempt:
            self._cloud_429s = 0
            self._cloud_slow = 0
            self._cloud_down_until = 0.0
        text = _usable_transcript(text, self.cfg.language)
        if not text:
            log.info("Облачное ASR: непригодная транскрипция, пробую GigaAM на этой записи")
        return text

    def transcribe_sync(self, pcm: np.ndarray, *, stats=None, start=None) -> str:
        if start is None:
            start = time.monotonic()
        if pcm.size < ASR_RATE // 5:
            return ""
        pcm = self._normalize(pcm)
        engine = self.cfg.engine
        if engine == "openai" and time.monotonic() >= self._cloud_down_until:
            if text := self._remote_text(pcm):
                return self._result(start, engine, text, stats=stats)
        try:
            local = _usable_transcript(self._transcribe_local(pcm), self.cfg.language)
        except Exception:
            self._result(start, "gigaam", "", stats=stats)
            raise
        return self._result(start, "gigaam", local, stats=stats)

    def _note_cloud_failure(self, exc: Exception) -> None:
        # Облако выключается на время, а не ретраится внутри фразы: 429 на бесплатном тарифе
        # держится часами, а зависший вызов стоит cloud_timeout_s на каждой фразе.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 429:
            self._cloud_429s += 1
            wait = min(3600, 300 * self._cloud_429s)
        else:
            self._cloud_slow += 1
            wait = min(600, 60 * self._cloud_slow)
        self._cloud_down_until = time.monotonic() + wait
        self._save_cloud_state()
        log.warning("Облачное ASR: %s — локальный резерв GigaAM на %d с",
                    "429" if status == 429 else type(exc).__name__, wait)

    def can_prepare(self) -> bool:
        return (self.cfg.quick_questions and self.cfg.preview_questions and self.cfg.engine in ("openai", "gigaam")
                and self._local_ready and _is_russian(self.cfg.language) and not self._lock.locked())

    async def prepare_local(self, pcm: np.ndarray) -> str:
        """Одно локальное чтение в паузе, без облака, действий и изменений диагностики."""
        try:
            return await asyncio.to_thread(self.local_variant, pcm)
        except Exception as exc:
            log.debug("Предварительное распознавание пропущено (%s)", type(exc).__name__)
            return ""

    async def prepare_question(self, pcm: np.ndarray) -> str:
        text = await self.prepare_local(pcm)
        return text if _quick_question(text) else ""

    async def transcribe(self, pcm: np.ndarray, *, prepared: asyncio.Task[str] | None = None,
                         stats: dict | None = None) -> str:
        start = time.monotonic()
        if not (self.cfg.quick_questions and self.cfg.engine in ("openai", "gigaam") and self._local_ready
                and _is_russian(self.cfg.language) and ASR_RATE // 2 <= pcm.size <= 7 * ASR_RATE):
            return await asyncio.to_thread(self.transcribe_sync, pcm, stats=stats, start=start)

        if prepared is not None and (not self.cfg.preview_questions or prepared.cancelled()):
            prepared = None
        offline = self.cfg.engine == "gigaam" or start < self._cloud_down_until
        if prepared is not None and (prepared.done() or offline):
            if text := await prepared:
                return self._result(start, "gigaam", text, prepared=True, stats=stats)
            # Для команды или сомнительного текста всегда нужна полная запись.
            return await asyncio.to_thread(self.transcribe_sync, pcm, stats=stats, start=start)
        if offline:
            return await asyncio.to_thread(self.transcribe_sync, pcm, stats=stats, start=start)

        audio = self._normalize(pcm)
        cloud = asyncio.create_task(asyncio.to_thread(self._remote_text, audio))
        local = prepared or asyncio.create_task(asyncio.to_thread(self._transcribe_local, audio))
        try:
            done, _ = await asyncio.wait((cloud, local), return_when=asyncio.FIRST_COMPLETED)
            if cloud not in done and not local.exception():
                if prepared is not None:
                    if text := local.result():
                        return self._result(start, "gigaam", text, prepared=True, stats=stats)
                else:
                    text = _usable_transcript(local.result(), self.cfg.language)
                    if _quick_question(text):
                        return self._result(start, "gigaam", text, stats=stats)
            if text := await cloud:
                return self._result(start, "openai", text, stats=stats)
            try:
                if prepared is not None:
                    if text := await prepared:
                        return self._result(start, "gigaam", text, prepared=True, stats=stats)
                    local = asyncio.create_task(asyncio.to_thread(self._transcribe_local, audio))
                return self._result(start, "gigaam", _usable_transcript(await local, self.cfg.language), stats=stats)
            except Exception:
                self._result(start, "gigaam", "", stats=stats)
                raise
        finally:
            cloud.cancel()
            local.cancel()
            await asyncio.gather(cloud, local, return_exceptions=True)


def _quick_question(text: str) -> bool:
    """Узкие формы справочных вопросов. Не ускоряем диктовку, действия и составные фразы."""
    phrase = text.lower().replace("ё", "е").strip(" ?.!")
    if re.fullmatch(
        r"(?:который (?:сейчас )?час|сколько (?:сейчас )?врем(?:я|ени)|"
        r"какое (?:сегодня )?число|какая (?:сегодня )?дата|какой сегодня день(?: недели)?|"
        r"какая (?:сейчас |сегодня |завтра )?погода(?: сейчас| сегодня| завтра| на завтра)?|"
        r"(?:привет[!,.]? +)?как (?:у тебя )?дела(?: сегодня)?|привет|доброе утро|добрый (?:день|вечер))", phrase
    ):
        return True
    if phrase.startswith("кто написал "):
        phrase = re.sub(r'«([а-я -]+)»$', r"\1", phrase)
    if not re.fullmatch(r"[а-я -]{6,100}", phrase):
        return False
    if re.search(r"\b(?:не|нет|или|потом|затем|а еще|отмен\w*|включ\w*|выключ\w*|"
                 r"убер\w*|помой|постав\w*|запусти|сделай|прибав\w*|отправ\w*|"
                 r"перемота\w*|продолж\w*|останов\w*|хватит|стоп|пауза|напомн\w*|"
                 r"запомн\w*|запиш\w*|удал\w*|добав\w*|таймер\w*|будильник\w*|"
                 r"пылесос\w*|лоток|телевизор\w*|музык\w*|эмби|фильм\w*|сериал\w*)\b", phrase):
        return False
    return bool(re.match(
        r"^(?:почему|зачем|кто (?:такой|такая|написал|изобрел|открыл|был|придумал)|"
        r"как (?:называется|работает|устроен\w*|выглядит|образуется)|что такое|"
        r"какого цвета|какой прибор|какая (?:столица|планета|река|страна)|"
        r"из чего (?:состо\w+|сделан\w*)|чем отлича\w+|в чем разница) [а-я]", phrase))


_HALLUCINATIONS = (
    "продолжение следует",
    "редактор субтитров",
    "спасибо за просмотр",
    "подписывайтесь на канал",
)


def _clean_hallucinations(text: str) -> str:
    low = text.lower().strip(" .!…")
    # Whole non-speech markers only. Keep ordinary sentences and dictated text.
    if low in {"[тишина]", "(тишина)", "[шум]", "[музыка]", "[silence]", "[no speech]",
               "речь не обнаружена", "нет распознанной речи", "вас не слышно"}:
        return ""
    if any(low.startswith(h) for h in _HALLUCINATIONS) or re.match(r"^субтитры (?:сделал|сделала|создал|создала)\b", low):
        return ""
    return text


def _is_russian(language: str) -> bool:
    return language.lower().replace("_", "-").split("-", 1)[0] == "ru"


def _usable_transcript(text: str, language: str) -> str:
    text = _clean_hallucinations(text.strip())
    if not any(ch.isalnum() for ch in text):
        return ""
    if _is_russian(language):
        letters = [unicodedata.name(ch, "") for ch in text if ch.isalpha()]
        unsupported = sum(not name.startswith(("CYRILLIC", "LATIN")) for name in letters)
        # English titles and a numeric reply are legitimate. Reject a result that
        # mostly uses a script outside the configured voice dialogue.
        if letters and unsupported * 2 >= len(letters):
            return ""
    return text
