#!/usr/bin/env python3
"""Manual live checks with an isolated login and no writes to shared household data.

Mutating commands are exercised by tests/test_assistant_panel.py on a temporary DB.
"""
import io
from contextlib import closing
from panel_probe_account import probe_account
import http.cookiejar
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, "/opt/kolonka")
from alice_server import intents  # noqa: E402

BASE = "http://127.0.0.1:9080"
DB = "/opt/kolonka/data/assistant.sqlite3"
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ((" :: " + detail) if detail else ""))


def call(opener, method, path, body=None, origin=True, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = BASE
    url = path if path.startswith(("http://", "https://")) else BASE + path
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw or "{}")
        except Exception:
            return e.code, {}


def main():
    if os.environ.get("KOLONKA_LIVE_E2E") != "1":
        print("REFUSED: manual prod probe, touches the prod DB (creates+deletes a throwaway account).")
        print("Run from repo root: KOLONKA_LIVE_E2E=1 .venv/bin/python tools/live_panel_e2e.py (venv needed for the plan-chain import). Not a pytest test.")
        return 2
    with closing(sqlite3.connect(DB, timeout=10)) as con, probe_account(con) as credentials:
        check("probe account created", True)
        run_checks(*credentials)
    check("probe account and session removed", True)
    print("RESULT " + ("ALL_PASS" if all(results) else "HAS_FAILURES") + " checks=" + str(len(results)))
    return 0 if all(results) else 1


def run_checks(username, password):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    plain = urllib.request.build_opener()

    try:
        # unauth control: routed question without a session must not answer
        st, _ = call(plain, "POST", "/assistant/ask", {"text": "что дальше в очереди ЗГПД?"}, origin=False)
        check("unauth ask rejected", st == 401, "status=" + str(st))

        st, body = call(opener, "POST", "/assistant/login", {"username": username, "password": password})
        check("live login", st == 200 and body.get("ok") is True, "status=" + str(st))
        check("session cookie issued", any(c.name == "assistant_session" and c.value for c in jar))

        phrase_music = "включи мою волну"
        routed = intents.route(phrase_music)
        check("music phrase routes kind=music", routed is not None and routed.kind == "music",
              "kind=" + (routed.kind if routed else "None"))
        st, body = call(opener, "POST", "/assistant/ask", {"text": phrase_music})
        check("live ask music 200", st == 200, "status=" + str(st))
        check("live ask music answer == routed text", body.get("answer") == (routed.text if routed else None))
        check("live ask music panel does not play", "панель плеером не управляет" in (body.get("answer") or ""))
        check("live ask music not spoken", body.get("spoken") is False)

        try:
            t0 = time.time()
            st, body = call(opener, "POST", "/assistant/ask", {"text": "привет как дела"}, timeout=90)
            dt = time.time() - t0
            ans_g = body.get("answer") or ""
            degraded = "Модель сейчас молчит" in ans_g
            check("live ask general 200", st == 200, "status=" + str(st) + " dt=" + format(dt, ".1f") + "s")
            check("live ask general answered not degraded", bool(ans_g) and not degraded)
            check("live ask general within 45s", dt < 45)
        except Exception as e:
            check("live ask general question", False, type(e).__name__)

        try:
            st, body = call(opener, "POST", "/assistant/ask", {"text": "сколько будет 123 умножить на 456"}, timeout=45)
            ans_m = body.get("answer") or ""
            check("live arithmetic via chat", st == 200 and "56088" in ans_m,
                  "status=" + str(st) + " ans=" + ans_m[:60])
        except Exception as e:
            check("live arithmetic via chat", False, type(e).__name__)
        try:
            import asyncio
            from alice_server import command_plan
            from alice_server.config import load_config

            cfg = load_config("/opt/kolonka/config.toml")
            t0 = time.time()
            plan = asyncio.run(command_plan.propose("приглуши звук", cfg.llm))
            dt = time.time() - t0
            check("live plan propose paraphrase", plan is not None and plan.command == "сделай тише",
                  "dt=" + format(dt, ".1f") + "s")
        except Exception as e:
            check("live plan propose paraphrase", False, type(e).__name__)

        pcm = None
        try:
            import wave as _wave

            import numpy as _np
            from alice_server.asr import Recognizer
            from alice_server.config import load_config

            os.environ.setdefault("TORCH_HOME", "/opt/kolonka/.cache/torch")
            cfg2 = load_config("/opt/kolonka/config.toml")
            tts = cfg2.tts
            body = {"model": "", "voice": tts.voice, "input": "Привет, как дела?", "response_format": "wav"}
            st = raw_wav = None
            for _attempt in range(2):
                try:
                    _req = urllib.request.Request(str(tts.base_url).rstrip("/") + "/audio/speech", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(_req, timeout=60) as _resp:
                        st, raw_wav = _resp.status, _resp.read()
                    break
                except Exception:
                    if _attempt == 1:
                        raise
                    time.sleep(1)
            if st != 200:
                raise RuntimeError("tts status " + str(st))
            with _wave.open(io.BytesIO(raw_wav), "rb") as w:
                frames = w.readframes(w.getnframes())
                rate = w.getframerate()
                ch = w.getnchannels()
            sig = _np.frombuffer(frames, dtype=_np.int16).astype(_np.float32) / 32768.0
            if ch > 1:
                sig = sig[::ch]
            if rate != 16000:
                n_new = int(round(len(sig) * 16000 / rate))
                sig = _np.interp(_np.linspace(0, len(sig) - 1, n_new), _np.arange(len(sig)), sig)
            pcm = _np.concatenate([_np.zeros(8000, dtype=_np.float32), sig, _np.zeros(8000, dtype=_np.float32)])
            rec = Recognizer(cfg2.asr, state_dir=str(cfg2.data_path))
            t0 = time.time()
            text_local = rec.local_variant(pcm)
            dt = time.time() - t0
            check("live GigaAM speech recognition", "привет" in (text_local or "").lower(),
                  "dt=" + format(dt, ".1f") + "s")
        except Exception as e:
            check("live GigaAM speech recognition", False, type(e).__name__)
        try:
            from alice_server.asr import EndpointDetector

            det = EndpointDetector(cfg2.asr)
            for i in range(0, len(pcm), 320):
                det.feed(pcm[i:i + 320])
            heard = det.has_speech()
            silence = _np.zeros(32000, dtype=_np.float32)
            for i in range(0, len(silence), 320):
                det.feed(silence[i:i + 320])
            check("live endpoint detector", bool(heard and det.is_end()))
        except Exception as e:
            check("live endpoint detector", False, type(e).__name__)

        phrase_queue = "что дальше в очереди ЗГПД?"
        routed_q = intents.route(phrase_queue)
        check("queue phrase routes kind=queue", routed_q is not None and routed_q.kind == "queue")
        st, body = call(opener, "POST", "/assistant/ask", {"text": phrase_queue})
        ans = body.get("answer") or ""
        check("live ask queue 200", st == 200, "status=" + str(st))
        branch = "unavailable" if any(m in ans for m in ("недоступна", "Не удалось", "Нет свежих")) else "preview"
        check("live ask queue answered (branch only)", bool(ans), "branch=" + branch + " len=" + str(len(ans)))
        check("live ask queue not spoken", body.get("spoken") is False)
    finally:
        try:
            status, _ = call(opener, "POST", "/assistant/logout", {})
            check("live logout", status == 200)
        except Exception as exc:
            check("live logout", False, type(exc).__name__)


if __name__ == "__main__":
    sys.exit(main())
