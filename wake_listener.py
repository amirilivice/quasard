"""Прерывание ответа через Vosk. Активацией «Алиса» управляет сама станция."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import time
import urllib.request

from alice_server.intents import is_end_dialog

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wake")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

MODEL_DIR = os.environ.get("VOSK_MODEL", "/opt/kolonka/models/vosk-model-small-ru-0.22")
BRIDGE = os.environ.get("BRIDGE_URL", "http://127.0.0.1:9080")
PORT = int(os.environ.get("WAKE_PORT", "5999"))
CANCEL_COOLDOWN_S = 1.0
# В гипотезах Vosk иногда встречается латиница вместо кириллицы.
_LATIN = str.maketrans("aceoxpkmthy", "\u0430\u0441\u0435\u043e\u0445\u0440\u043a\u043c\u0442\u043d\u0443")
_LATIN["o"] = "\u043e"  # латинская o -> кириллическая о в гипотезах Vosk


def fix_hypothesis(text: str) -> str:
    return " ".join(w if w.strip(".,!?") == "stop" else w.translate(_LATIN) for w in text.split())


WAKE_WORDS = [w.strip().lower() for w in os.environ.get("WAKE_WORDS", "говно,гавно,говна,говне,гoвно").split(",") if w.strip()]
MAX_WAKE_WORDS = int(os.environ.get("MAX_WAKE_WORDS", "5"))
SPEAKER_STATE = os.environ.get("SPEAKER_STATE", "/opt/kolonka/data/speaker_state.json")


def _token(word: str) -> str:
    return word.strip(".,!?;:—-")


def wake_allowed(text: str) -> bool:
    """Короткая речь с wake-словом — активация; длинная (фон) — нет."""
    t = fix_hypothesis(text.lower())
    if len(t.split()) > MAX_WAKE_WORDS:
        return False
    return any(_token(w) in WAKE_WORDS for w in t.split())


def speaker_active() -> bool:
    """Колонка говорит: состояние из файла (until/reason), сломанное = свободна."""
    try:
        if not SPEAKER_STATE:
            return False
        data = json.load(open(SPEAKER_STATE, encoding="utf-8"))
        return time.time() < data.get("until", 0)
    except Exception:  # noqa: BLE001
        return False


def control_for(text: str, *, final: bool = True) -> str | None:
    t = fix_hypothesis(text.lower())
    words = t.split()
    # «заткнись»/конец — отмена, даже если слово встретилось не первым.
    if final and ("заткнись" in words or is_end_dialog(t)):
        return "cancel"
    if not words:
        return None
    first = _token(words[0])
    if first in WAKE_WORDS:
        return "listen"
    if first in ("эй", "ну", "слушай", "да") and len(words) > 1 and _token(words[1]) in WAKE_WORDS:
        return "listen"
    return None




def foreground(pcm: bytes, text: str) -> bytes | None:
    """Retry a masked short command only if quieter speech surrounds it."""
    import numpy as np

    if not 9600 <= len(pcm) <= 6 * 32000 or len(pcm) % 2:
        return None
    words = fix_hypothesis(text.lower()).split()
    if "заткнись" not in words or len(words) > 12 or any(
        w in {"не", "ни", "сказал", "сказала", "скажи", "песня", "песню", "фильм",
              "произнеси", "слово", "фраза", "включи", "запиши", "заметку", "дело",
              "добавь", "переведи", "означает", "значит", "повтори", "называется"}
        for w in words
    ):
        return None
    # Use 20 ms frames, keeping consonants at either edge. A single loud
    # transient must not decide the gain or create a synthetic word.
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    frames = samples[:len(samples) // 320 * 320].reshape(-1, 320)
    level = np.sqrt(np.mean(frames * frames, axis=1))
    strong = np.flatnonzero(level > np.partition(level, -4)[-4] * 0.30)
    if len(strong) < 6:
        return None
    start, end = max(0, strong[0] - 4), min(len(level), strong[-1] + 8)
    if end - start > 120 or (start == 0 and end == len(level)):
        return None
    return bytes(6400) + pcm[start * 640:end * 640] + bytes(9600)


def recover_interruption(pcm: bytes, text: str, model) -> str:
    """Only a second complete recognition can turn mixed speech into a stop."""
    if "заткнись" not in text or control_for(text):
        return text
    clip = foreground(pcm, text)
    if clip:
        from vosk import KaldiRecognizer
        check = KaldiRecognizer(model, 16000)
        check.AcceptWaveform(clip)
        heard = json.loads(check.FinalResult()).get("text") or ""
        if "заткнись" in heard.split() and control_for(heard):
            return heard
    return text


def send_cancel(device_id: str) -> None:
    try:
        req = urllib.request.Request(f"{BRIDGE}/_cancel/{device_id}", data=b"{}",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as response:
            result = json.load(response)
        if result.get("status") != "ok":
            raise RuntimeError(result.get("error") or "команда не выполнена")
        log.info("Диалог прерван")
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось прервать диалог: %r", e)


def device_id() -> str:
    try:
        with urllib.request.urlopen(f"{BRIDGE}/_status", timeout=5) as r:
            st = json.loads(r.read())
        devs = st.get("devices") or []
        if devs:
            return devs[0]["id"]
    except Exception:  # noqa: BLE001
        pass
    return os.environ.get("DEVICE_ID", "")


async def main() -> None:
    from vosk import KaldiRecognizer, Model, SetLogLevel

    SetLogLevel(-1)
    log.info("загружаю Vosk из %s", MODEL_DIR)
    model = Model(MODEL_DIR)
    rec = KaldiRecognizer(model, 16000)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
    sock.bind(("0.0.0.0", PORT))
    sock.setblocking(False)
    log.info("Слушаю UDP :%d только для прерывания ответа", PORT)

    loop = asyncio.get_running_loop()
    dev = os.environ.get("DEVICE_ID") or await asyncio.to_thread(device_id)
    last_fire = -CANCEL_COOLDOWN_S
    jobs: set[asyncio.Task] = set()
    last_packet = loop.time()
    gap_reported = False
    flushed = False

    # Bounded in-memory audio, cleared on every Vosk endpoint. Never
    # reinterpret a cropped tail of a long utterance as a separate command.
    segment = bytearray()
    max_bytes = 6 * 32000

    async def process(text: str) -> None:
        nonlocal dev, last_fire
        if "заткнись" in text and not control_for(text):
            try:
                text = await asyncio.to_thread(recover_interruption, bytes(segment), text, model)
            except Exception:
                log.warning("Не удалось перепроверить команду прерывания")
        segment.clear()
        if not control_for(text) or time.monotonic() - last_fire < CANCEL_COOLDOWN_S:
            return
        if not dev:
            dev = await asyncio.to_thread(device_id)
        if not dev:
            log.warning("ID устройства неизвестен, отмена пропущена")
            return
        last_fire = time.monotonic()
        job = asyncio.create_task(asyncio.to_thread(send_cancel, dev))
        jobs.add(job)
        job.add_done_callback(jobs.discard)

    while True:
        try:
            data = await asyncio.wait_for(loop.sock_recv(sock, 65536), timeout=0.25)
        except TimeoutError:
            idle = loop.time() - last_packet
            # Тап станции обрывается вместе с речью — хвоста тишины нет и конечная
            # точка Vosk не наступает; без финализации теряется команда.
            if idle > 0.8 and not flushed:
                flushed = True
                text = (json.loads(rec.FinalResult()).get("text") or "").lower()
                rec.Reset()
                await process(text)
            if not gap_reported and idle > 30:
                gap_reported = True
                log.warning("Нет аудио с колонки уже %.0f с — проверь mictap и сеть", idle)
            continue
        except Exception:  # noqa: BLE001
            await asyncio.sleep(0.05)
            continue
        now = loop.time()
        gap_reported = False
        flushed = False
        if now - last_packet > 1:
            log.warning("перерыв поступления микрофона: %.2f с", now - last_packet)
        last_packet = now
        if len(segment) <= max_bytes:
            segment.extend(data[:max_bytes + 1 - len(segment)])
        if rec.AcceptWaveform(data):
            await process(json.loads(rec.Result()).get("text") or "")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
