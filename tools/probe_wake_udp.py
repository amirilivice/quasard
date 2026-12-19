#!/usr/bin/env python3
"""Синтетический тест wake-цепочки: TTS-фраза отмены в UDP-поток станции.

Что доказывает: локальный TTS синтезирует фразу, Vosk распознаёт её офлайн
той же моделью, burst-инъекция в живой UDP-поток (:5999, поверх настоящего
аудио станции) распознаётся wake-слушателем и доходит до bridge _cancel.
Станция при этом в простое: ожидаемый журнальный след - предупреждение
«Не удалось прервать диалог: станция не подключена» (это успех цепочки:
распознано -> process -> bridge), либо «Диалог прерван», если станция была
подключена. Никакого звука на колонку тест не отправляет.

Запуск только вручную из корня репо:
  KOLONKA_LIVE_E2E=1 .venv/bin/python tools/probe_wake_udp.py
Без env-флага отказывается (rc=2). Не часть pytest.
"""
import json
import os
import socket
import sys
import time
import tomllib
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PHRASE = "Заткнись, пожалуйста"


def synth_pcm16k():
    import numpy as np

    cfg = ROOT / "config.toml"
    base = "http://127.0.0.1:8778/v1"
    voice = "kseniya"
    if cfg.is_file():
        tts = tomllib.load(open(cfg, "rb")).get("tts", {})
        base = str(tts.get("base_url", base)).rstrip("/")
        voice = str(tts.get("voice", voice))
    body = {"model": "", "voice": voice, "input": PHRASE, "response_format": "wav"}
    req = urllib.request.Request(base + "/audio/speech", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        wav_bytes = r.read()
    tmp = ROOT / "data" / ".wake_probe_tmp.wav"
    tmp.write_bytes(wav_bytes)
    try:
        with wave.open(str(tmp), "rb") as w:
            raw = w.readframes(w.getnframes())
            rate = w.getframerate()
            ch = w.getnchannels()
    finally:
        tmp.unlink(missing_ok=True)
    sig = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if ch > 1:
        sig = sig[::ch]
    if rate != 16000:
        n_new = int(round(len(sig) * 16000 / rate))
        sig = np.interp(np.linspace(0, len(sig) - 1, n_new), np.arange(len(sig)), sig)
    peak = np.max(np.abs(sig)) or 1.0
    return (sig * (28000.0 / peak)).astype(np.int16).tobytes()


def main():
    if os.environ.get("KOLONKA_LIVE_E2E") != "1":
        print("REFUSED: manual gated probe (injects synthetic audio into the live wake stream).")
        print("Run from repo root: KOLONKA_LIVE_E2E=1 .venv/bin/python tools/probe_wake_udp.py")
        return 2
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from vosk import KaldiRecognizer, Model, SetLogLevel

    SetLogLevel(-1)
    pcm = synth_pcm16k()
    print("synth pcm bytes:", len(pcm), "seconds:", len(pcm) / 32000.0)

    model = Model("/opt/kolonka/models/vosk-model-small-ru-0.22")
    rec = KaldiRecognizer(model, 16000)
    rec.AcceptWaveform(pcm)
    offline = (json.loads(rec.FinalResult()).get("text") or "").lower()
    ok = "заткнись" in offline
    print(("PASS" if ok else "FAIL") + " offline vosk recognized:", repr(offline))

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # Wake слушает только с префикса домашней подсети (WAKE_SENDER_PREFIX):
    # биндимся на LAN-адрес, иначе allowlist отрежет инъекцию как чужую.
    try:
        _probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _probe_sock.connect(("8.8.8.8", 80))
        sock.bind((_probe_sock.getsockname()[0], 0))
        _probe_sock.close()
    except OSError:
        pass

    def burst(data, pacing):
        for i in range(0, len(data), 512):
            chunk = data[i:i + 512]
            if len(chunk) < 512:
                chunk = chunk + bytes(512 - len(chunk))
            sock.sendto(chunk, ("127.0.0.1", 5999))
            if pacing:
                time.sleep(pacing)

    burst(pcm, 0.001)
    time.sleep(3)
    burst(pcm + bytes(16000) + pcm, 0.016)
    time.sleep(3)
    print("injection sent; check: journalctl -u kolonka-wake.service -n 10")
    print("(Диалог прерван = станция была подключена; Не удалось прервать "
          "со статусом станция не подключена = цепочка распознала и дошла до моста)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
