#!/usr/bin/env python3
"""Read-only пробы живых интеграций: TTS, vacuum, ZGPD-прокси, Emby.

Ничего не запускает на устройствах и не меняет состояние:
- TTS: крошечный синтез «Привет» в Никуда (байты отбрасываются), замер dt.
- Vacuum: GET /status локального сервиса (battery/state).
- ZGPD-прокси: GET / - любой HTTP-ответ значит процесс жив (роута корня нет).
- Emby на ТВ: GET /System/Info/Public без авторизации; недоступность ТВ -
  WARN (standby в простое норма), не FAIL.

Запуск: .venv/bin/python tools/probe_integrations.py (lotok-проба импортирует клиент моста)
Exit 0 - все обязательные пробы живы; 1 - есть FAIL.
"""
import json
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
results = []


def report(name, level, detail=""):
    results.append(level)
    print(level + " " + name + ((" :: " + detail) if detail else ""))


def http(method, url, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"}, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), time.time() - t0
    except urllib.error.HTTPError as e:
        return e.code, e.read(), time.time() - t0
    except Exception as e:
        return type(e).__name__, b"", time.time() - t0


def tts_probe():
    cfg_path = ROOT / "config.toml"
    base = "http://127.0.0.1:8778/v1"
    voice = "kseniya"
    if cfg_path.is_file():
        tts = tomllib.load(open(cfg_path, "rb")).get("tts", {})
        base = str(tts.get("base_url", base)).rstrip("/")
        voice = str(tts.get("voice", voice))
    st, raw, dt = http("POST", base + "/audio/speech",
                       {"model": "", "voice": voice, "input": "Привет", "response_format": "wav"},
                       timeout=60)
    ok = st == 200 and len(raw) > 1000
    report("tts synth", "PASS" if ok else "FAIL",
           "status=" + str(st) + " dt=%.2fs" % dt + " bytes=" + str(len(raw)))


def vacuum_probe():
    st, raw, dt = http("GET", "http://127.0.0.1:9086/status", timeout=10)
    detail = "status=" + str(st) + " dt=%.2fs" % dt
    ok = st == 200
    if ok:
        try:
            d = json.loads(raw.decode())
            safe = {k: d[k] for k in ("battery", "state", "charging") if k in d}
            if safe:
                detail += " " + str(safe)
        except Exception:
            pass
    report("vacuum status", "PASS" if ok else "FAIL", detail)


def zgpd_probe():
    st, raw, dt = http("GET", "http://127.0.0.1:8085/", timeout=10)
    ok = isinstance(st, int)  # любой HTTP-ответ = uvicorn жив; корня у прокси нет
    report("zgpd proxy alive", "PASS" if ok else "FAIL",
           "status=" + str(st) + " dt=%.2fs" % dt)


def emby_probe():
    st, raw, dt = http("GET", "http://192.168.200.33:8096/System/Info/Public", timeout=8)
    if st == 200:
        try:
            ver = json.loads(raw.decode()).get("Version", "?")
        except Exception:
            ver = "?"
        report("emby tv public", "PASS", "version=" + str(ver))
    else:
        report("emby tv public", "WARN", "unreachable status=" + str(st) + " (standby?) dt=%.2fs" % dt)


def wake_probe():
    found = 0
    for name in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            rows = open(name).read().splitlines()[1:]
        except Exception:
            continue
        for ln in rows:
            parts = ln.split()
            if len(parts) < 4:
                continue
            try:
                lport = int(parts[1].rsplit(":", 1)[1], 16)
            except Exception:
                continue
            if lport == 5999 and parts[3] == "07":
                found += 1
    report("wake udp listener", "PASS" if found else "FAIL", "sockets=" + str(found))


def lotok_probe():
    try:
        import asyncio
        from alice_server.lotok import Lotok

        state = asyncio.run(Lotok()._request("GET", "/device"))
        enabled = [a.get("id") for a in state.get("actions", []) if a.get("enabled")]
        report("lotok device", "PASS", "state=" + str(state.get("state")) + " enabled=" + ",".join(enabled))
    except Exception as e:
        report("lotok device", "FAIL", type(e).__name__)


def asr_probe():
    try:
        import asyncio
        import wave

        import numpy as np
        from alice_server.asr import Recognizer
        from alice_server.config import load_config

        cfg = load_config(str(ROOT / "config.toml"))
        tts = cfg.tts
        body = {"model": "", "voice": tts.voice, "input": "Привет, как дела?", "response_format": "wav"}
        st, raw, _dt = http("POST", str(tts.base_url).rstrip("/") + "/audio/speech", body, timeout=60)
        if st != 200:
            report("asr cloud synth", "FAIL", "tts status=" + str(st))
            return
        tmp = ROOT / "data" / ".asr_probe_tmp.wav"
        tmp.write_bytes(raw)
        try:
            with wave.open(str(tmp), "rb") as w:
                frames = w.readframes(w.getnframes())
                rate = w.getframerate()
                ch = w.getnchannels()
        finally:
            tmp.unlink(missing_ok=True)
        sig = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        if ch > 1:
            sig = sig[::ch]
        if rate != 16000:
            n_new = int(round(len(sig) * 16000 / rate))
            sig = np.interp(np.linspace(0, len(sig) - 1, n_new), np.arange(len(sig)), sig)
        pcm = np.concatenate([np.zeros(8000, dtype=np.float32), sig, np.zeros(8000, dtype=np.float32)])
        rec = Recognizer(cfg.asr, state_dir=str(cfg.data_path))
        t0 = time.time()
        text = asyncio.run(rec.transcribe(pcm))
        ok = "привет" in (text or "").lower()
        report("asr cloud synth", "PASS" if ok else "FAIL",
               "dt=%.1fs" % (time.time() - t0) + " text=" + repr((text or "")[:40]))
        import copy as _copy
        import tempfile as _tempfile

        dead = _copy.deepcopy(cfg.asr)
        dead.base_url = "http://127.0.0.1:8799/v1beta"
        rec_dead = Recognizer(dead, state_dir=_tempfile.mkdtemp())
        t0 = time.time()
        text_fb = asyncio.run(rec_dead.transcribe(pcm))
        ok_fb = "привет" in (text_fb or "").lower()
        report("asr local fallback (dead cloud)", "PASS" if ok_fb else "FAIL",
               "dt=%.1fs" % (time.time() - t0) + " text=" + repr((text_fb or "")[:40]))
    except Exception as e:
        report("asr cloud synth", "FAIL", type(e).__name__)


def zgpd_chain_probe():
    try:
        import asyncio
        import os

        os.environ.setdefault("ZGPD_BASE", "http://127.0.0.1:8001")
        os.environ.setdefault("ZGPD_PUBLIC_BASE", "http://192.168.200.2:8085")
        os.environ.setdefault("ZGPD_TOKEN_FILE", str(ROOT / "data" / "zgpd_token.txt"))
        from alice_server.config import load_config
        from alice_server.music_zgpd import Music

        cfg = load_config(str(ROOT / "config.toml"))
        music = Music(cfg.music, cfg.data_path)
        if not music.enabled:
            report("zgpd search+stream", "FAIL", "no token")
            return

        async def go():
            cands = await music.song_candidates("Feeder Guillotine")
            if not cands:
                return None
            url, _br = await music.stream_url(cands[0])
            return url

        t0 = time.time()
        url = asyncio.run(go())
        if not url:
            report("zgpd search+stream", "FAIL", "no candidates")
            return
        req = urllib.request.Request(url, headers={"Range": "bytes=0-2047"}, method="GET")
        with urllib.request.urlopen(req, timeout=30) as r:
            chunk = r.read(2048)
            ok = r.status in (200, 206) and len(chunk) > 0
            report("zgpd search+stream", "PASS" if ok else "FAIL",
                   "dt=%.1fs" % (time.time() - t0) + " status=" + str(r.status)
                   + " range=" + str(r.headers.get("Content-Range")))
    except Exception as e:
        report("zgpd search+stream", "FAIL", type(e).__name__)


def main():
    tts_probe()
    asr_probe()
    vacuum_probe()
    zgpd_chain_probe()
    zgpd_probe()
    wake_probe()
    lotok_probe()
    emby_probe()
    failed = results.count("FAIL")
    print("RESULT " + ("ALL_PASS" if failed == 0 else "HAS_FAILURES") + " checks=" + str(len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
