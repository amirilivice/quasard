"""Локальные данные помощника. Сроки и очередь озвучивания коммитятся атомарно."""
from __future__ import annotations

import json
import logging
import math
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("store")


def next_due(due: float, recurrence: dict, now: float, tz: str) -> float:
    local = datetime.fromtimestamp(due, ZoneInfo(tz))
    days = recurrence.get("days", list(range(7)))
    # Календарное прибавление дней сохраняет местный час, в том числе при DST.
    for _ in range(370):
        local += timedelta(days=1)
        if local.weekday() in days and local.timestamp() > now:
            return local.timestamp()
    raise ValueError("invalid recurrence")


class AssistantStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY, device TEXT NOT NULL, kind TEXT NOT NULL,
                label TEXT NOT NULL, due REAL NOT NULL, status TEXT NOT NULL DEFAULT 'active',
                remaining REAL NOT NULL DEFAULT 0, recurrence TEXT NOT NULL DEFAULT '{}',
                payload TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS due_jobs ON jobs(status,due);
            CREATE TABLE IF NOT EXISTS outbox (
                token TEXT PRIMARY KEY, job_id INTEGER, device TEXT NOT NULL, text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                created REAL NOT NULL, next_try REAL NOT NULL, spoken REAL,
                FOREIGN KEY(job_id) REFERENCES jobs(id));
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY, device TEXT NOT NULL, kind TEXT NOT NULL,
                title TEXT NOT NULL, value TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0,
                created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS settings (device TEXT, name TEXT, value TEXT,
                PRIMARY KEY(device,name));
            CREATE TABLE IF NOT EXISTS context (device TEXT PRIMARY KEY, value TEXT, updated REAL);
            CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, device TEXT,
                role TEXT, content TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS panel_sessions (token TEXT PRIMARY KEY, expires REAL);
            CREATE TABLE IF NOT EXISTS accounts (
                username TEXT PRIMARY KEY, pass_hash TEXT NOT NULL, role TEXT NOT NULL,
                email TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS recovery (
                token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS plans (
                id INTEGER PRIMARY KEY, device TEXT NOT NULL, label TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'planned', due REAL NOT NULL DEFAULT 0,
                created REAL NOT NULL, updated REAL NOT NULL, source TEXT NOT NULL DEFAULT 'voice');
            CREATE INDEX IF NOT EXISTS due_plans ON plans(status,due);
            CREATE TABLE IF NOT EXISTS plan_steps (
                id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL, ord INTEGER NOT NULL,
                kind TEXT NOT NULL, params TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0,
                wait_after INTEGER NOT NULL DEFAULT 0, deps TEXT NOT NULL DEFAULT '[]',
                started REAL, finished REAL, result TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(plan_id) REFERENCES plans(id));
            CREATE INDEX IF NOT EXISTS plan_steps_status ON plan_steps(plan_id,status);
            CREATE TABLE IF NOT EXISTS memory (
                id INTEGER PRIMARY KEY, device TEXT NOT NULL, kind TEXT NOT NULL,
                title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'explicit', provenance TEXT NOT NULL DEFAULT 'explicit',
                status TEXT NOT NULL DEFAULT 'active', superseded_by INTEGER,
                created REAL NOT NULL, updated REAL NOT NULL, meta TEXT NOT NULL DEFAULT '{}');
            CREATE INDEX IF NOT EXISTS memory_device ON memory(device,status,kind);
            CREATE TABLE IF NOT EXISTS memory_vec (
                id INTEGER PRIMARY KEY, model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, device TEXT NOT NULL, kind TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '', ts REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS events_device_ts ON events(device, ts);
            CREATE TABLE IF NOT EXISTS pet_log (
                device TEXT NOT NULL, day TEXT NOT NULL, visits INTEGER NOT NULL DEFAULT 0,
                cleanings INTEGER NOT NULL DEFAULT 0, cat TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
                PRIMARY KEY (device, day));
        """)
        self.db.commit()
        with self.db:
            self.db.execute("""UPDATE jobs SET status='notifying' WHERE kind='reminder' AND status='done'
                AND EXISTS (SELECT 1 FROM outbox o WHERE o.job_id=jobs.id AND o.status IN ('pending','sent'))""")
            # Явная память переехала из items в отдельную таблицу с поиском; списки и заметки на месте.
            for row in self.db.execute("SELECT id,device,title,value,created FROM items WHERE kind='fact'").fetchall():
                if not self.db.execute("SELECT 1 FROM memory WHERE device=? AND title=? AND created=?",
                                       (row["device"], row["title"], row["created"])).fetchone():
                    self.db.execute("INSERT INTO memory(device,kind,title,body,source,provenance,created,updated,meta) "
                                    "VALUES(?,?,?,?,?,?,?,?,?)",
                                    (row["device"], "fact", row["title"], row["value"], "explicit", "explicit",
                                     row["created"], row["created"],
                                     json.dumps({"migrated_from_item": row["id"]}, ensure_ascii=False)))
                self.db.execute("DELETE FROM items WHERE id=?", (row["id"],))

        try:
            with self.db:
                _cutoff = time.time() - 90 * 86400
                self.db.execute(
                    "DELETE FROM outbox WHERE status IN ('spoken','dismissed','cancelled') AND created<?",
                    (_cutoff,))
                self.db.execute(
                    "DELETE FROM jobs WHERE status IN ('done','cancelled') AND due<? "
                    "AND NOT EXISTS (SELECT 1 FROM outbox WHERE outbox.job_id=jobs.id "
                    "AND outbox.status IN ('pending','sent'))",
                    (_cutoff,))
        except Exception:
            pass

    def setting(self, device: str, name: str, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE device=? AND name=?", (device, name)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, device, name, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?,?)", (device, name, json.dumps(value, ensure_ascii=False)))

    def context(self, device, ttl=600):
        row = self.db.execute("SELECT * FROM context WHERE device=?", (device,)).fetchone()
        return json.loads(row["value"]) if row and row["updated"] > time.time() - ttl else {}

    def set_context(self, device, **value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO context VALUES (?,?,?)", (device, json.dumps(value, ensure_ascii=False), time.time()))

    # The bridge supplies station IDs. A client cannot select a different home.
    connected = staticmethod(lambda: ())
    _HOUSE = "(device=? OR (? AND device IN (SELECT 'acc:' || username FROM accounts)))"

    _last_station = None

    def remember_station(self):
        # The scheduler observes connections, not panel navigation. Keep the
        # last single station available while the bridge is reconnecting.
        live = set(self.connected())
        if len(live) != 1:
            return
        station = live.pop()
        if not station or station == "unknown" or station.startswith("acc:") or station == self._last_station:
            return
        if self.setting("household", "station") != station:
            self.set_setting("household", "station", station)
        self._last_station = station

    def household(self, device):
        """One station and its registered accounts. Never guess between stations.

        The second value enables reading pre-existing rows in place. New records
        use the station ID so removing a login cannot remove shared new records.
        Authentication, pending dialogue, history and undo remain session scoped.
        """
        account = device.startswith("acc:")
        if account and not self.db.execute("SELECT 1 FROM accounts WHERE username=?", (device[4:],)).fetchone():
            return device, False
        stations = {key for key in self.connected() if key and not key.startswith("acc:")}
        if not stations:
            saved = self._last_station or self.setting("household", "station")
            if saved:
                stations.add(saved)
        if not stations:
            stations = {r[0] for r in self.db.execute(
                "SELECT DISTINCT device FROM jobs WHERE device NOT LIKE 'acc:%' LIMIT 2")}
        if len(stations) == 1 and "unknown" not in stations and (account or device in stations):
            return next(iter(stations)), True
        return device, False

    def add_job(self, device, kind, label, due, recurrence=None, payload=None):
        device, _ = self.household(device)
        if not isinstance(due, (int, float)) or not math.isfinite(due):
            raise ValueError("invalid deadline")
        with self.db:
            cur = self.db.execute("INSERT INTO jobs(device,kind,label,due,recurrence,payload,created) VALUES(?,?,?,?,?,?,?)",
                (device, kind, label[:500], due, json.dumps(recurrence or {}), json.dumps(payload or {}, ensure_ascii=False), time.time()))
        return cur.lastrowid

    def recover_inflight(self):
        with self.db:
            for row in self.db.execute("SELECT id,device,label FROM jobs WHERE status='executing'").fetchall():
                self.db.execute("UPDATE jobs SET status='failed' WHERE id=?", (row["id"],))
                self.db.execute("INSERT INTO outbox(token,device,text,created,next_try) VALUES(?,?,?,?,?)",
                                (secrets.token_urlsafe(24), row["device"], "Сервер перезапустился во время задания: " + row["label"] + ". Результат неизвестен, проверь устройство.", time.time(), time.time()))

    def mark_missed(self, now: float) -> int:
        """Отложенные шаги, чей срок наступил до старта планировщика: не выполняются задним
        числом, помечаются как пропущенные с причиной (одна запись в журнале)."""
        count = 0
        with self.db:
            rows = self.db.execute("SELECT * FROM jobs WHERE kind='action' AND status IN ('active','paused') AND due<?", (now,)).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                except (TypeError, ValueError):
                    continue
                if not payload.get("delayed"):
                    continue
                payload["missed_downtime"] = True
                self.db.execute("UPDATE jobs SET status='failed', payload=? WHERE id=?",
                                (json.dumps(payload, ensure_ascii=False), row["id"]))
                self.db.execute("INSERT INTO outbox(token,job_id,device,text,created,next_try) VALUES(?,?,?,?,?,?)",
                                (secrets.token_urlsafe(24), row["id"], row["device"],
                                 "Отложенное действие «" + row["label"] + "» пропущено во время простоя и не выполнялось — "
                                 "команда на устройство не отправлялась. Запусти сценарий заново, если оно всё ещё нужно.",
                                 now, now))
                count += 1
        return count

    def retire_stale_ringing(self, now: float, max_age: float = 600.0) -> int:
        """Завершить сигнал, который звенит дольше max_age: пользователь его давно не сбросил."""
        count = 0
        with self.db:
            for row in self.db.execute("SELECT id FROM jobs WHERE status='ringing' AND due<=?", (now - max_age,)).fetchall():
                self.db.execute("UPDATE jobs SET status='done' WHERE id=?", (row["id"],))
                self.db.execute("UPDATE outbox SET status='dismissed' WHERE job_id=? AND status IN ('pending','sent')", (row["id"],))
                count += 1
        return count

    def job(self, job_id, device):
        row = self.db.execute("SELECT * FROM jobs WHERE id=? AND " + self._HOUSE,
                              (job_id, *self.household(device))).fetchone()
        return dict(row) if row else None

    def jobs(self, device, kinds=None, statuses=("active", "paused", "ringing", "notifying")):
        rows = self.db.execute("SELECT * FROM jobs WHERE " + self._HOUSE + " ORDER BY due,id",
                               self.household(device))
        return [dict(r) for r in rows if r["status"] in statuses and (not kinds or r["kind"] in kinds)]

    def update_job(self, job_id, device, **values):
        if not values or set(values) - {"status", "remaining", "due", "payload", "label"}:
            raise ValueError("invalid job update")
        with self.db:
            current = self.job(job_id, device)
            if not current:
                return
            device = current["device"]
            self.db.execute("UPDATE jobs SET " + ",".join(k + "=?" for k in values) + " WHERE id=? AND device=?",
                            (*values.values(), job_id, device))
            if values.get("status") in ("cancelled", "done", "paused", "active"):
                self.db.execute("UPDATE outbox SET status='cancelled' WHERE job_id=? AND status IN ('pending','sent')", (job_id,))

    def change_timers(self, device, expected, selected, **values):
        """Apply one choice only if the entire advertised timer list is still current."""
        return self._apply_timer_changes(device, expected, [(job, values) for job in selected])

    def set_timers_paused(self, device, expected, now, *, paused, exclude_id=None):
        """Freeze each countdown independently, or restore its own saved interval."""
        changes = []
        for job in expected:
            if job["id"] == exclude_id:
                continue
            if paused and job["status"] == "active" and job["due"] > now:
                changes.append((job, dict(status="paused", remaining=job["due"] - now)))
            elif not paused and job["status"] == "paused" and job["remaining"] > 0:
                changes.append((job, dict(status="active", due=now + job["remaining"])))
        if not changes:
            return 0
        return len(changes) if self._apply_timer_changes(device, expected, changes) else None

    def shift_timers(self, device, expected, now, delta, *, status="", exclude_id=None):
        """One relative adjustment. Reject the whole request if any timer would expire."""
        changes = []
        for job in expected:
            # Filter the writes, never the snapshot checked under BEGIN IMMEDIATE.
            if job["id"] == exclude_id or (status and job["status"] != status):
                continue
            if job["status"] == "paused":
                before = job["remaining"]
            elif job["status"] == "active" and job["due"] > now:
                before = job["due"] - now
            else:
                continue
            if before <= 0 or not 0 < before + delta <= 366 * 86400:
                raise ValueError("invalid timer duration")
            values = dict(remaining=before + delta)
            if job["status"] == "active":
                values["due"] = job["due"] + delta
            changes.append((job, values))
        if not changes:
            return 0
        return len(changes) if self._apply_timer_changes(device, expected, changes) else None

    def _apply_timer_changes(self, device, expected, changes):
        allowed = {"status", "due", "remaining"}
        if len(changes) == 1 and set(changes[0][1]) == {"label"}:
            allowed = {"label"}
        if not changes or any(job not in expected or not values or set(values) - allowed
                              for job, values in changes):
            raise ValueError("invalid timer change")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.jobs(device, ("timer", "pomodoro")) != expected:
                return False
            for job, values in changes:
                # The equality check above validated the entire snapshot including ownership.
                owner = job["device"]
                self.db.execute("UPDATE jobs SET " + ",".join(k + "=?" for k in values)
                                + " WHERE id=? AND device=?", (*values.values(), job["id"], owner))
                if "status" in values:
                    self.db.execute("UPDATE outbox SET status='cancelled' WHERE device=? AND job_id=? "
                                    "AND status IN ('pending','sent')", (owner, job["id"]))
            return True

    def retime(self, job, due, remaining):
        """Apply a correction only to the same unchanged, unclaimed job."""
        if not math.isfinite(due) or not math.isfinite(remaining) or remaining <= 0:
            return False
        with self.db:
            row = self.db.execute(
                "UPDATE jobs SET due=?, remaining=? WHERE id=? AND device=? AND kind=? AND label=? "
                "AND status=? AND status IN ('active','paused') AND due=? AND remaining=? "
                "AND recurrence=? AND payload=?",
                (due, remaining, job["id"], job["device"], job["kind"], job["label"], job["status"],
                 job["due"], job["remaining"], job["recurrence"], job["payload"]))
            return row.rowcount == 1

    def claim_job(self, job_id, device) -> bool:
        """Атомарно перевести ожидающее задание в executing; False — его уже отменили или изменили."""
        with self.db:
            cur = self.db.execute("UPDATE jobs SET status='executing' WHERE id=? AND device=? AND status='active'",
                                  (job_id, device))
            return cur.rowcount == 1

    def enqueue(self, device, text, job_id=None, now=None):
        now = time.time() if now is None else now
        token = secrets.token_urlsafe(24)
        with self.db:
            self.db.execute("INSERT INTO outbox(token,job_id,device,text,created,next_try) VALUES(?,?,?,?,?,?)",
                            (token, job_id, device, text, now, now))
        return token

    def fire_due(self, now, tz, render):
        """При рестарте одно оповещение о пропущенном сроке, без пачки старых повторов."""
        with self.db:
            for row in self.db.execute("SELECT * FROM jobs WHERE status='active' AND due<=?", (now,)).fetchall():
                job = dict(row)
                if job["kind"] in ("action", "condition", "briefing", "evening", "weekly"):
                    continue
                # Old panel alarms may still use the login as their owner. Route a
                # newly due alert atomically; never replay an old outbox entry.
                station, shared = self.household(job["device"])
                if shared and station != job["device"]:
                    self.db.execute("UPDATE jobs SET device=? WHERE id=?", (station, job["id"]))
                    job["device"] = station
                self.db.execute("INSERT INTO outbox(token,job_id,device,text,created,next_try) VALUES(?,?,?,?,?,?)",
                                (secrets.token_urlsafe(24), job["id"], job["device"], render(job, now), now, now))
                recurrence = json.loads(job["recurrence"])
                if recurrence:
                    try:
                        nxt = next_due(job["due"], recurrence, now, tz)
                    except ValueError:
                        # Некорректное расписание (пустые дни и т.п.) не должно ронять тик.
                        log.warning("Некорректное расписание у задачи #%s, завершаю", job["id"])
                        self.db.execute("UPDATE jobs SET status='done' WHERE id=?", (job["id"],))
                        continue
                    self.db.execute("UPDATE jobs SET due=? WHERE id=?", (nxt, job["id"]))
                else:
                    status = "ringing" if job["kind"] in ("timer", "alarm", "pomodoro") else "notifying"
                    self.db.execute("UPDATE jobs SET status=? WHERE id=?", (status, job["id"]))

    def pending(self, now):
        return [dict(r) for r in self.db.execute("""SELECT o.* FROM outbox o LEFT JOIN jobs j ON j.id=o.job_id
            WHERE o.status IN ('pending','sent') AND o.next_try<=?
            ORDER BY CASE WHEN j.kind IN ('timer','alarm','pomodoro') THEN 0 ELSE 1 END,o.created LIMIT 20""", (now,))]

    def defer(self, token, until):
        with self.db:
            self.db.execute("UPDATE outbox SET status='pending',next_try=? WHERE token=? AND status IN ('pending','sent')", (until,token))

    def delivery(self, token, device):
        row = self.db.execute("SELECT * FROM outbox WHERE token=? AND device=? AND status IN ('pending','sent')", (token, device)).fetchone()
        return dict(row) if row else None

    def attempted(self, token, now):
        row = self.db.execute("SELECT length(text) FROM outbox WHERE token=?", (token,)).fetchone()
        delay = max(30, min(180, 20 + (row[0] / 10 if row else 0)))
        with self.db:
            self.db.execute("UPDATE outbox SET status='sent',attempts=attempts+1,next_try=? WHERE token=? AND status IN ('pending','sent')", (now + delay, token))

    def spoken(self, token, now):
        with self.db:
            self.db.execute("UPDATE outbox SET status='spoken',spoken=? WHERE token=? AND status IN ('pending','sent')", (now, token))

    def dismiss(self, device, active_token=None, alert_ids=()):
        with self.db:
            alert_ids = set(alert_ids) | {r[0] for r in self.db.execute("SELECT id FROM jobs WHERE device=? AND status='ringing'", (device,))}
            self.db.execute("UPDATE jobs SET status='done' WHERE device=? AND status='ringing'", (device,))
            for job_id in alert_ids:
                self.db.execute("UPDATE outbox SET status='dismissed' WHERE device=? AND job_id=? AND status IN ('pending','sent','spoken')", (device, job_id))
            if active_token:
                self.db.execute("UPDATE outbox SET status='dismissed' WHERE device=? AND token=?", (device, active_token))

    def recent_alerts(self):
        return [dict(r) for r in self.db.execute("""SELECT j.id,j.device,o.text,min(o.spoken) AS started,count(*) AS count
            FROM jobs j JOIN outbox o ON j.id=o.job_id
            WHERE j.kind IN ('timer','alarm','pomodoro','reminder') AND j.status IN ('active','ringing','done')
              AND o.status='spoken' AND o.created>? GROUP BY j.id,j.device
            HAVING min(o.spoken)>? ORDER BY started""", (time.time()-120, time.time()-60))]

    def spoken_alerts(self, device=None, seconds=86400, limit=5):
        """Прочитанные вслух объявления за период, свежие первыми."""
        q = """SELECT o.text, min(o.spoken) AS started FROM outbox o JOIN jobs j ON j.id=o.job_id
               WHERE o.status='spoken' AND o.spoken>? AND j.kind IN ('timer','alarm','pomodoro','reminder')
               GROUP BY o.job_id ORDER BY started DESC LIMIT ?"""
        args = [time.time() - seconds, limit]
        if device:
            q = q.replace("WHERE o.status", "WHERE j.device=? AND o.status")
            args.insert(0, device)
        return [dict(r) for r in self.db.execute(q, args)]

    EVENT_KEEP = 400

    def add_event(self, device, kind, title=""):
        with self.db:
            self.db.execute("INSERT INTO events(device,kind,title,ts) VALUES(?,?,?,?)",
                            (device, kind, str(title)[:500], time.time()))
            kept = self.db.execute("SELECT COUNT(*) FROM events WHERE device=?", (device,)).fetchone()[0]
            if kept > self.EVENT_KEEP:
                self.db.execute("DELETE FROM events WHERE device=? AND id NOT IN "
                                "(SELECT id FROM events WHERE device=? ORDER BY id DESC LIMIT ?)",
                                (device, device, self.EVENT_KEEP))

    def events(self, device, kinds=None, since=0, limit=50):
        sql, args = "SELECT id,kind,title,ts FROM events WHERE device=? AND ts>=?", [device, since]
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args.extend(kinds)
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return [dict(row) for row in self.db.execute(sql, args)]

    def count_events(self, device, kind=None, since=0):
        sql, args = "SELECT COUNT(*) FROM events WHERE device=? AND ts>=?", [device, since]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        return self.db.execute(sql, args).fetchone()[0]

    def record_pet_day(self, device, day, visits, cleanings, cat=""):
        """Счётчики лотка за день: устройства сбрасывают их в полночь, поэтому берём максимум."""
        with self.db:
            self.db.execute("""INSERT INTO pet_log(device,day,visits,cleanings,cat,updated) VALUES(?,?,?,?,?,?)
                ON CONFLICT(device,day) DO UPDATE SET
                  visits=MAX(visits,excluded.visits),
                  cleanings=MAX(cleanings,excluded.cleanings),
                  cat=CASE WHEN excluded.cat<>'' THEN excluded.cat ELSE pet_log.cat END,
                  updated=excluded.updated""",
                            (device, day, int(visits), int(cleanings), cat or "", time.time()))

    def pet_days(self, device, days=7):
        rows = self.db.execute("SELECT day,visits,cleanings,cat FROM pet_log WHERE device=? "
                               "ORDER BY day DESC LIMIT ?", (device, max(1, int(days)))).fetchall()
        return [dict(row) for row in rows]

    def add_item(self, device, kind, title, value=""):
        device, _ = self.household(device)
        with self.db:
            cur = self.db.execute("INSERT INTO items(device,kind,title,value,created) VALUES(?,?,?,?,?)",
                                  (device, kind, title[:1000], value[:4000], time.time()))
        return cur.lastrowid

    def items(self, device, kind=None, include_done=False):
        rows = self.db.execute("SELECT * FROM items WHERE " + self._HOUSE +
                               " AND (? OR done=0) AND (? IS NULL OR kind=?) ORDER BY id",
                               (*self.household(device), include_done, kind, kind))
        return [dict(r) for r in rows]

    def item_owner(self, device, item_id):
        row = self.db.execute("SELECT device FROM items WHERE id=? AND " + self._HOUSE,
                              (item_id, *self.household(device))).fetchone()
        return row[0] if row else None

    def update_shopping(self, device, expected, *, add=(), complete=(), rename=None, clear=False):
        """Validate all sources together under one SQLite write lock."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.items(device, "shopping", include_done=clear) != expected:
                return None
            scope = self.household(device)
            if clear:
                self.db.execute("DELETE FROM items WHERE kind='shopping' AND " + self._HOUSE, scope)
            elif rename:
                item_id, title = rename
                self.db.execute("UPDATE items SET title=? WHERE kind='shopping' AND done=0 AND id=? AND " +
                                self._HOUSE, (title, item_id, *scope))
            elif complete:
                self.db.executemany("UPDATE items SET done=1 WHERE kind='shopping' AND done=0 AND id=? AND " +
                                    self._HOUSE, ((item_id, *scope) for item_id in complete))
            else:
                self.db.executemany("INSERT INTO items(device,kind,title,created) VALUES(?,'shopping',?,?)",
                                    ((scope[0], title, time.time()) for title in add))
            return self.items(device, "shopping")

    def change_item(self, device, item_id, done=False, delete=False):
        with self.db:
            owner = self.item_owner(device, item_id)
            if delete:
                self.db.execute("DELETE FROM items WHERE id=? AND device=?", (item_id, owner))
            else:
                self.db.execute("UPDATE items SET done=? WHERE id=? AND device=?", (bool(done), item_id, owner))

    def remember_turn(self, device, user, answer, keep=32):
        if self.setting(device, "private", False):
            return
        with self.db:
            self.db.executemany("INSERT INTO history(device,role,content,created) VALUES(?,?,?,?)",
                                [(device, "user", user, time.time()), (device, "assistant", answer, time.time())])
            self.db.execute("DELETE FROM history WHERE device=? AND id NOT IN (SELECT id FROM history WHERE device=? ORDER BY id DESC LIMIT ?)", (device, device, keep))

    def history(self, device, ttl=3600, *, local_tz=None):
        rows = self.db.execute("SELECT * FROM history WHERE device=? AND created>? ORDER BY id",
                               (device, time.time() - ttl))
        result = []
        for row in rows:
            text = row["content"]
            # Для кэша движка старый вопрос должен иметь тот же формат, что новый.
            # Метки времени не пишем в текст истории и не показываем на панели.
            if local_tz and row["role"] == "user":
                stamp = datetime.fromtimestamp(row["created"], ZoneInfo(local_tz))
                text = f"[{stamp:%H:%M}] {text}"
            result.append({"role": row["role"], "content": text})
        return result

    def forget_history(self, device):
        with self.db:
            self.db.execute("DELETE FROM history WHERE device=?", (device,))
            self.db.execute("DELETE FROM context WHERE device=?", (device,))

    # ---------------------------------------------------------------- составные задания
    def add_plan(self, device, label, due, source="voice"):
        device, _ = self.household(device)
        now = time.time()
        with self.db:
            cur = self.db.execute("INSERT INTO plans(device,label,due,created,updated,source) VALUES(?,?,?,?,?,?)",
                                  (device, label[:500], due, now, now, source))
        return cur.lastrowid

    def plan(self, plan_id, device):
        row = self.db.execute("SELECT * FROM plans WHERE id=? AND " + self._HOUSE, (plan_id, *self.household(device))).fetchone()
        return dict(row) if row else None

    def plans(self, device, statuses=("planned", "running", "failed")):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM plans WHERE " + self._HOUSE + " ORDER BY id", self.household(device))]
        return [r for r in rows if r["status"] in statuses]

    def plans_active(self):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM plans WHERE status IN ('planned','running') ORDER BY due,id")]

    def update_plan(self, plan_id, device, **values):
        if not values or set(values) - {"status", "due", "label"}:
            raise ValueError("invalid plan update")
        values["updated"] = time.time()
        with self.db:
            self.db.execute("UPDATE plans SET " + ",".join(k + "=?" for k in values) + " WHERE id=? AND " + self._HOUSE,
                            (*values.values(), plan_id, *self.household(device)))

    def add_step(self, plan_id, order, kind, params=None, due=0.0, wait_after=False, deps=None):
        with self.db:
            cur = self.db.execute("INSERT INTO plan_steps(plan_id,ord,kind,params,due,wait_after,deps) VALUES(?,?,?,?,?,?,?)",
                                  (plan_id, order, kind, json.dumps(params or {}, ensure_ascii=False),
                                   due, int(bool(wait_after)), json.dumps(deps or [])))
        return cur.lastrowid

    def step(self, step_id):
        row = self.db.execute("SELECT * FROM plan_steps WHERE id=?", (step_id,)).fetchone()
        return dict(row) if row else None

    def steps(self, plan_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM plan_steps WHERE plan_id=? ORDER BY ord,id", (plan_id,))]

    def update_step(self, step_id, **values):
        allowed = {"status", "due", "params", "started", "finished", "result", "attempts", "wait_after", "deps"}
        if not values or set(values) - allowed:
            raise ValueError("invalid step update")
        if "params" in values:
            values = dict(values, params=json.dumps(values["params"], ensure_ascii=False))
        if "deps" in values:
            values = dict(values, deps=json.dumps(values["deps"]))
        with self.db:
            self.db.execute("UPDATE plan_steps SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                            (*values.values(), step_id))

    def recover_plans(self):
        """Шаг, отправленный устройствам до перезапуска, не повторяется вслепую: результат неизвестен."""
        with self.db:
            rows = self.db.execute("""SELECT ps.*, p.device FROM plan_steps ps JOIN plans p ON p.id = ps.plan_id
                WHERE ps.status IN ('running','waiting')""").fetchall()
            for row in rows:
                self.db.execute("UPDATE plan_steps SET status='unknown', finished=? WHERE id=?", (time.time(), row["id"]))
                self.db.execute("UPDATE plans SET status='failed', updated=? WHERE id=? AND status IN ('planned','running')",
                                (time.time(), row["plan_id"]))
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- долговременная память
    def add_memory(self, device, kind, title, body="", source="explicit", provenance="explicit", meta=None):
        device, _ = self.household(device)
        now = time.time()
        with self.db:
            cur = self.db.execute("INSERT INTO memory(device,kind,title,body,source,provenance,created,updated,meta) "
                                  "VALUES(?,?,?,?,?,?,?,?,?)",
                                  (device, kind, title[:300], body[:4000], source, provenance, now, now,
                                   json.dumps(meta or {}, ensure_ascii=False)))
        return cur.lastrowid

    def memories(self, device, kinds=None, statuses=("active",), limit=None):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM memory WHERE " + self._HOUSE + " ORDER BY id", self.household(device))]
        out = [r for r in rows if r["status"] in statuses and (not kinds or r["kind"] in kinds)]
        return out[-limit:] if limit else out

    def memory(self, mem_id, device):
        row = self.db.execute("SELECT * FROM memory WHERE id=? AND " + self._HOUSE, (mem_id, *self.household(device))).fetchone()
        return dict(row) if row else None

    def memory_row(self, mem_id):
        row = self.db.execute("SELECT * FROM memory WHERE id=?", (mem_id,)).fetchone()
        return dict(row) if row else None

    def update_memory(self, mem_id, device, **values):
        allowed = {"status", "superseded_by", "title", "body", "kind", "meta"}
        if not values or set(values) - allowed:
            raise ValueError("invalid memory update")
        if "meta" in values:
            values = dict(values, meta=json.dumps(values["meta"], ensure_ascii=False))
        values["updated"] = time.time()
        with self.db:
            self.db.execute("UPDATE memory SET " + ",".join(k + "=?" for k in values) + " WHERE id=? AND " + self._HOUSE,
                            (*values.values(), mem_id, *self.household(device)))

    def delete_memory(self, mem_id, device):
        with self.db:
            row = self.memory(mem_id, device)
            if row:
                self.db.execute("DELETE FROM memory_vec WHERE id=?", (mem_id,))
                self.db.execute("DELETE FROM memory WHERE id=? AND device=?", (mem_id, row["device"]))

    def set_memory_vec(self, mem_id, model, dim, vec):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO memory_vec(id,model,dim,vec) VALUES(?,?,?,?)", (mem_id, model, dim, vec))

    def memory_vecs(self, model):
        return {r["id"]: r["vec"] for r in self.db.execute("SELECT id,vec FROM memory_vec WHERE model=?", (model,))}

    def memory_vec_count(self, model):
        return self.db.execute("SELECT COUNT(*) FROM memory_vec WHERE model=?", (model,)).fetchone()[0]
