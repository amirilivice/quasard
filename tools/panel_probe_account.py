"""One disposable login for the manual smoke checks, never a household rollback."""
import hashlib
import json
import secrets
import time
from contextlib import contextmanager


@contextmanager
def probe_account(con):
    username = "probe_br_" + secrets.token_hex(10)
    device = "acc:" + username
    encoded = json.dumps(device)
    password = secrets.token_urlsafe(24)
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
    pass_hash = salt + "$" + digest
    with con:
        con.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                    (username, pass_hash, "user", "", time.time()))
    try:
        yield username, password
    finally:
        with con:
            # Acquire the write lock and check ownership before deleting anything else.
            deleted = con.execute("DELETE FROM accounts WHERE username=? AND pass_hash=? AND role='user'",
                                  (username, pass_hash))
            if deleted.rowcount != 1:
                raise RuntimeError("Probe account changed, refusing cleanup")
            con.execute("DELETE FROM panel_sessions WHERE token IN "
                        "(SELECT name FROM settings WHERE device='panel' AND value=?)", (encoded,))
            con.execute("DELETE FROM settings WHERE device='panel' AND value=?", (encoded,))
            con.execute("DELETE FROM plan_steps WHERE plan_id IN (SELECT id FROM plans WHERE device=?)", (device,))
            con.execute("DELETE FROM memory_vec WHERE id IN (SELECT id FROM memory WHERE device=?)", (device,))
            for table in ("context", "events", "history", "items", "outbox", "jobs", "memory",
                          "pet_log", "plans", "settings"):
                con.execute("DELETE FROM " + table + " WHERE device=?", (device,))
                if con.execute("SELECT 1 FROM " + table + " WHERE device=?", (device,)).fetchone():
                    raise RuntimeError("Probe cleanup incomplete: " + table)
            if con.execute("SELECT 1 FROM settings WHERE device='panel' AND value=?", (encoded,)).fetchone():
                raise RuntimeError("Probe session mapping not removed")
