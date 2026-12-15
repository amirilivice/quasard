#!/usr/bin/env python3
"""Live panel E2E (round 9): real HTTP session against the deployed bridge.

Creates a throwaway non-admin account, logs in over HTTP to 127.0.0.1:9080,
exercises routed panel asks (music + queue) and an unauth control, then in
finally: logout, delete probe rows everywhere, restore settings snapshot,
delete the account. Prints only PASS/FAIL classes - never password, token
or queue titles. Read-only wrt playback: no say_out is sent (spoken must
stay False), routed kinds answer directly without the player.
"""
import hashlib
import http.cookiejar
import json
import os
import secrets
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
    username = "probe_r9_" + secrets.token_hex(4)
    password = secrets.token_urlsafe(24)
    device = "acc:" + username
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()

    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    settings_before = con.execute("SELECT device, name, value FROM settings").fetchall()
    accounts_before = con.execute("SELECT count(*) FROM accounts").fetchone()[0]
    token_holder = {}

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    plain = urllib.request.build_opener()

    try:
        with con:
            con.execute(
                "INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                (username, salt + "$" + digest, "user", "", time.time()),
            )
        check("probe account inserted (role user)", True, "accounts=" + str(accounts_before + 1))

        # unauth control: routed question without a session must not answer
        st, _ = call(plain, "POST", "/assistant/ask", {"text": "что дальше в очереди ЗГПД?"}, origin=False)
        check("unauth ask rejected", st == 401, "status=" + str(st))

        st, body = call(opener, "POST", "/assistant/login", {"username": username, "password": password})
        check("live login", st == 200 and body.get("ok") is True, "status=" + str(st))
        for c in jar:
            if c.name == "assistant_session":
                token_holder["token"] = c.value
        check("session cookie issued", bool(token_holder.get("token")))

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
            st, body = call(opener, "POST", "/assistant/ask", {"text": "привет как дела"}, timeout=45)
            dt = time.time() - t0
            ans_g = body.get("answer") or ""
            degraded = "Модель сейчас молчит" in ans_g
            check("live ask general 200", st == 200, "status=" + str(st) + " dt=" + format(dt, ".1f") + "s")
            check("live ask general answered not degraded", bool(ans_g) and not degraded)
            check("live ask general within 45s", dt < 45)
        except Exception as e:
            check("live ask general question", False, type(e).__name__)

        jobs_before = set()
        try:
            jobs_before = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "поставь таймер на 30 минут"}, timeout=45)
            ans_t = body.get("answer") or ""
            jobs_created = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()} - jobs_before
            check("live timer set via chat", st == 200 and len(jobs_created) >= 1,
                  "status=" + str(st) + " new_jobs=" + str(len(jobs_created)) + " ans=" + ans_t[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "отмени таймер"}, timeout=45)
            ans_sc = body.get("answer") or ""
            statuses_sc = []
            for jid in jobs_created:
                row_s = con.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
                if row_s:
                    statuses_sc.append(row_s[0])
            check("live timer singular cancel via chat",
                  st == 200 and bool(statuses_sc) and all(s == "cancelled" for s in statuses_sc),
                  "status=" + str(st) + " ans=" + ans_sc[:60] + " statuses=" + ",".join(statuses_sc))
            st, body = call(opener, "POST", "/assistant/ask", {"text": "отмени все таймеры"}, timeout=45)
            ans_c = body.get("answer") or ""
            jobs_after_cancel = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            statuses = []
            for jid in jobs_created:
                row = con.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
                if row:
                    statuses.append(row[0])
            check("live timer cancel via chat",
                  st == 200 and bool(statuses) and all(s == "cancelled" for s in statuses),
                  "status=" + str(st) + " ans=" + ans_c[:60] + " statuses=" + ",".join(statuses))
            leftover = jobs_after_cancel - jobs_before
            if leftover:
                marks = ",".join(str(int(i)) for i in leftover)
                with con:
                    con.execute("DELETE FROM outbox WHERE job_id IN (" + marks + ")")
                    con.execute("DELETE FROM jobs WHERE id IN (" + marks + ")")
            jobs_final = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            check("timer jobs cleaned to snapshot", jobs_final == jobs_before)
        except Exception as e:
            check("live timer via chat", False, type(e).__name__)
            try:
                if jobs_before:
                    now_jobs = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
                    extra = now_jobs - jobs_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM outbox WHERE job_id IN (" + marks + ")")
                            con.execute("DELETE FROM jobs WHERE id IN (" + marks + ")")
            except Exception:
                pass
        items_before = set()
        try:
            items_before = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "добавь в покупки r55probe молоко"}, timeout=45)
            ans_i = body.get("answer") or ""
            items_created = {r[0] for r in con.execute("SELECT id FROM items").fetchall()} - items_before
            check("live shopping add via chat", st == 200 and len(items_created) >= 1,
                  "status=" + str(st) + " new_items=" + str(len(items_created)) + " ans=" + ans_i[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "список покупок"}, timeout=45)
            ans_l = body.get("answer") or ""
            check("live shopping list read-back", st == 200 and "r55probe" in ans_l.lower(),
                  "status=" + str(st) + " ans=" + ans_l[:80])
            if items_created:
                marks = ",".join(str(int(i)) for i in items_created)
                with con:
                    con.execute("DELETE FROM items WHERE id IN (" + marks + ")")
            items_final = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
            check("shopping items cleaned to snapshot", items_final == items_before)
        except Exception as e:
            check("live shopping via chat", False, type(e).__name__)
            try:
                if items_before:
                    now_items = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
                    extra = now_items - items_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM items WHERE id IN (" + marks + ")")
            except Exception:
                pass
        notes_before = set()
        try:
            notes_before = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "запиши заметку r56probe купить хлеб"}, timeout=45)
            ans_n = body.get("answer") or ""
            notes_created = {r[0] for r in con.execute("SELECT id FROM items").fetchall()} - notes_before
            check("live note add via chat", st == 200 and len(notes_created) >= 1,
                  "status=" + str(st) + " new_items=" + str(len(notes_created)) + " ans=" + ans_n[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "мои заметки"}, timeout=45)
            ans_nl = body.get("answer") or ""
            check("live note list read-back", st == 200 and "r56probe" in ans_nl.lower(),
                  "status=" + str(st) + " ans=" + ans_nl[:80])
            if notes_created:
                marks = ",".join(str(int(i)) for i in notes_created)
                with con:
                    con.execute("DELETE FROM items WHERE id IN (" + marks + ")")
            notes_final = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
            check("note items cleaned to snapshot", notes_final == notes_before)
        except Exception as e:
            check("live note via chat", False, type(e).__name__)
            try:
                if notes_before:
                    now_notes = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
                    extra = now_notes - notes_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM items WHERE id IN (" + marks + ")")
            except Exception:
                pass
        todo_before = set()
        try:
            todo_before = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "добавь дело r57probe купить хлеб"}, timeout=45)
            ans_td = body.get("answer") or ""
            todo_created = {r[0] for r in con.execute("SELECT id FROM items").fetchall()} - todo_before
            check("live todo add via chat", st == 200 and len(todo_created) >= 1,
                  "status=" + str(st) + " new_items=" + str(len(todo_created)) + " ans=" + ans_td[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "мои дела"}, timeout=45)
            ans_tl = body.get("answer") or ""
            check("live todo list read-back", st == 200 and "r57probe" in ans_tl.lower(),
                  "status=" + str(st) + " ans=" + ans_tl[:80])
            if todo_created:
                marks = ",".join(str(int(i)) for i in todo_created)
                with con:
                    con.execute("DELETE FROM items WHERE id IN (" + marks + ")")
            todo_final = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
            check("todo items cleaned to snapshot", todo_final == todo_before)
        except Exception as e:
            check("live todo via chat", False, type(e).__name__)
            try:
                if todo_before:
                    now_todo = {r[0] for r in con.execute("SELECT id FROM items").fetchall()}
                    extra = now_todo - todo_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM items WHERE id IN (" + marks + ")")
            except Exception:
                pass
        rem_before = set()
        try:
            rem_before = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "напомни мне через 30 минут r58probe купить хлеб"}, timeout=45)
            ans_r = body.get("answer") or ""
            rem_created = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()} - rem_before
            rem_kinds = []
            for jid in rem_created:
                row_k = con.execute("SELECT kind FROM jobs WHERE id=?", (jid,)).fetchone()
                if row_k:
                    rem_kinds.append(row_k[0])
            check("live reminder set via chat", st == 200 and "reminder" in rem_kinds,
                  "status=" + str(st) + " new_jobs=" + str(len(rem_created)) + " ans=" + ans_r[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "покажи напоминания"}, timeout=45)
            ans_rl = body.get("answer") or ""
            check("live reminder list read-back", st == 200 and "r58probe" in ans_rl.lower(),
                  "status=" + str(st) + " ans=" + ans_rl[:80])
            if rem_created:
                marks = ",".join(str(int(i)) for i in rem_created)
                with con:
                    con.execute("DELETE FROM outbox WHERE job_id IN (" + marks + ")")
                    con.execute("DELETE FROM jobs WHERE id IN (" + marks + ")")
            rem_final = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            check("reminder jobs cleaned to snapshot", rem_final == rem_before)
        except Exception as e:
            check("live reminder via chat", False, type(e).__name__)
            try:
                if rem_before:
                    now_rem = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
                    extra = now_rem - rem_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM outbox WHERE job_id IN (" + marks + ")")
                            con.execute("DELETE FROM jobs WHERE id IN (" + marks + ")")
            except Exception:
                pass
        alm_before = set()
        try:
            alm_before = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "поставь будильник на завтра в 7:30"}, timeout=45)
            ans_a = body.get("answer") or ""
            alm_created = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()} - alm_before
            alm_kinds = []
            for jid in alm_created:
                row_k = con.execute("SELECT kind FROM jobs WHERE id=?", (jid,)).fetchone()
                if row_k:
                    alm_kinds.append(row_k[0])
            check("live alarm set via chat", st == 200 and "alarm" in alm_kinds,
                  "status=" + str(st) + " new_jobs=" + str(len(alm_created)) + " ans=" + ans_a[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "покажи будильники"}, timeout=45)
            ans_al = body.get("answer") or ""
            check("live alarm list read-back", st == 200 and ("7:30" in ans_al or "семь" in ans_al.lower()),
                  "status=" + str(st) + " ans=" + ans_al[:80])
            if alm_created:
                marks = ",".join(str(int(i)) for i in alm_created)
                with con:
                    con.execute("DELETE FROM outbox WHERE job_id IN (" + marks + ")")
                    con.execute("DELETE FROM jobs WHERE id IN (" + marks + ")")
            alm_final = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
            check("alarm jobs cleaned to snapshot", alm_final == alm_before)
        except Exception as e:
            check("live alarm via chat", False, type(e).__name__)
            try:
                if alm_before:
                    now_alm = {r[0] for r in con.execute("SELECT id FROM jobs").fetchall()}
                    extra = now_alm - alm_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM outbox WHERE job_id IN (" + marks + ")")
                            con.execute("DELETE FROM jobs WHERE id IN (" + marks + ")")
            except Exception:
                pass
        try:
            st, body = call(opener, "POST", "/assistant/ask", {"text": "сколько будет 123 умножить на 456"}, timeout=45)
            ans_m = body.get("answer") or ""
            check("live arithmetic via chat", st == 200 and "56088" in ans_m,
                  "status=" + str(st) + " ans=" + ans_m[:60])
        except Exception as e:
            check("live arithmetic via chat", False, type(e).__name__)
        mem_before = set()
        try:
            mem_before = {r[0] for r in con.execute("SELECT id FROM memory").fetchall()}
            st, body = call(opener, "POST", "/assistant/ask", {"text": "запомни: r60probe любит чай"}, timeout=45)
            ans_mem = body.get("answer") or ""
            mem_created = {r[0] for r in con.execute("SELECT id FROM memory").fetchall()} - mem_before
            check("live memory set via chat", st == 200 and len(mem_created) >= 1,
                  "status=" + str(st) + " new_memory=" + str(len(mem_created)) + " ans=" + ans_mem[:60])
            st, body = call(opener, "POST", "/assistant/ask", {"text": "что ты помнишь про r60probe?"}, timeout=45)
            ans_rec = body.get("answer") or ""
            check("live memory recall read-back", st == 200 and "r60probe" in ans_rec.lower(),
                  "status=" + str(st) + " ans=" + ans_rec[:80])
            if mem_created:
                marks = ",".join(str(int(i)) for i in mem_created)
                with con:
                    con.execute("DELETE FROM memory_vec WHERE id IN (" + marks + ")")
                    con.execute("DELETE FROM memory WHERE id IN (" + marks + ")")
            mem_final = {r[0] for r in con.execute("SELECT id FROM memory").fetchall()}
            check("memory cleaned to snapshot", mem_final == mem_before)
        except Exception as e:
            check("live memory via chat", False, type(e).__name__)
            try:
                if mem_before:
                    now_mem = {r[0] for r in con.execute("SELECT id FROM memory").fetchall()}
                    extra = now_mem - mem_before
                    if extra:
                        marks = ",".join(str(int(i)) for i in extra)
                        with con:
                            con.execute("DELETE FROM memory_vec WHERE id IN (" + marks + ")")
                            con.execute("DELETE FROM memory WHERE id IN (" + marks + ")")
            except Exception:
                pass
        try:
            st, data0 = call(opener, "GET", "/assistant/data")
            orig_scen = data0.get("custom_scenarios") or []
            st, body = call(opener, "POST", "/assistant/settings",
                            {"custom_scenarios": orig_scen + [{"label": "r61probe", "actions": ["tv_on"]}]})
            st2, data1 = call(opener, "GET", "/assistant/data")
            now_scen = data1.get("custom_scenarios") or []
            check("live scenario create via settings",
                  st == 200 and st2 == 200 and any(x.get("label") == "r61probe" for x in now_scen if isinstance(x, dict)),
                  "status=" + str(st) + "/" + str(st2) + " count=" + str(len(now_scen)))
            call(opener, "POST", "/assistant/settings", {"custom_scenarios": orig_scen})
            st3, data2 = call(opener, "GET", "/assistant/data")
            rest_scen = data2.get("custom_scenarios") or []
            check("live scenario restored to snapshot", rest_scen == orig_scen)
        except Exception as e:
            check("live scenario via settings", False, type(e).__name__)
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
            with open("/tmp/.live_asr_probe.wav", "wb") as fh:
                fh.write(raw_wav)
            try:
                with _wave.open("/tmp/.live_asr_probe.wav", "rb") as w:
                    frames = w.readframes(w.getnframes())
                    rate = w.getframerate()
                    ch = w.getnchannels()
            finally:
                os.unlink("/tmp/.live_asr_probe.wav")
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
            check("live asr local reserve", "привет" in (text_local or "").lower(),
                  "dt=" + format(dt, ".1f") + "s")
        except Exception as e:
            check("live asr local reserve", False, type(e).__name__)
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
        # logout + full cleanup, best effort but verified below
        try:
            call(opener, "POST", "/assistant/logout", {})
        except Exception:
            pass
        try:
            with con:
                tok = token_holder.get("token")
                if tok:
                    con.execute("DELETE FROM panel_sessions WHERE token=?", (tok,))
                    con.execute("DELETE FROM settings WHERE device='panel' AND name=?", (tok,))
                con.execute(
                    "DELETE FROM plan_steps WHERE plan_id IN (SELECT id FROM plans WHERE device=?)",
                    (device,),
                )
                for table in ("context", "events", "history", "items", "jobs", "memory",
                              "outbox", "pet_log", "plans"):
                    con.execute("DELETE FROM " + table + " WHERE device=?", (device,))
                con.execute("DELETE FROM settings WHERE device=?", (device,))
                con.execute("DELETE FROM settings WHERE device='panel' AND value=?", (device,))
                # restore any settings rows the probe asks overwrote (e.g. last_answer)
                for row in settings_before:
                    con.execute(
                        "INSERT OR REPLACE INTO settings (device, name, value) VALUES (?,?,?)",
                        (row["device"], row["name"], row["value"]),
                    )
                con.execute("DELETE FROM accounts WHERE username=?", (username,))
        except Exception as e:
            check("cleanup transaction", False, type(e).__name__)
        # verification of cleanliness
        left_accounts = con.execute(
            "SELECT count(*) FROM accounts WHERE username=?", (username,)).fetchone()[0]
        check("probe account removed", left_accounts == 0)
        left_rows = 0
        for table in ("context", "events", "history", "items", "jobs", "memory", "outbox", "pet_log", "plans"):
            left_rows += con.execute(
                "SELECT count(*) FROM " + table + " WHERE device=?", (device,)).fetchone()[0]
        left_settings = con.execute(
            "SELECT count(*) FROM settings WHERE device=? OR value=?", (device, device)).fetchone()[0]
        check("no probe device rows left", left_rows == 0 and left_settings == 0,
              "device_rows=" + str(left_rows) + " settings=" + str(left_settings))
        accounts_after = con.execute("SELECT count(*) FROM accounts").fetchone()[0]
        check("accounts count restored", accounts_after == accounts_before,
              "before=" + str(accounts_before) + " after=" + str(accounts_after))
        con.close()

    print("RESULT " + ("ALL_PASS" if all(results) else "HAS_FAILURES") + " checks=" + str(len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
