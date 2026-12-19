"""Дыры в аутентификации панели, которых нет в test_assistant_panel.py."""
import hashlib
import re
import tempfile
import time
import unittest
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

import alice_server.assistant_panel as panel
from alice_server.assistant import Assistant
from alice_server.assistant_panel import router
from alice_server.config import Config


class PanelAuthGapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.a = Assistant(SimpleNamespace(cfg=cfg, connections={}))
        self.app = FastAPI()
        self.app.include_router(router(self.a))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                        base_url="http://assistant.local")
        self.addAsyncCleanup(self.client.aclose)

    def account(self, username, password, role, salt="ab" * 16):
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute(
            "INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
            (username, salt + "$" + digest, role, "", time.time()))
        self.a.store.db.commit()

    async def pair(self, username="tester", password="secret123"):
        self.account(username, password, "admin")
        response = await self.client.post("/assistant/login", json={"username": username, "password": password})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def second_client(self):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                   base_url="http://assistant.local")
        self.addAsyncCleanup(client.aclose)
        return client

    @staticmethod
    def cookie_parts(response):
        return [part.strip().lower() for part in response.headers["set-cookie"].split(";")]

    async def test_session_without_device_mapping_is_rejected(self):
        # Строка сеанса жива, но сопоставления с учёткой в settings нет: данных быть не должно.
        await self.pair()
        token = self.client.cookies.get("assistant_session")
        self.a.store.db.execute("DELETE FROM settings WHERE device='panel' AND name=?", (token,))
        self.a.store.db.commit()
        self.assertIsNotNone(self.a.store.db.execute("SELECT 1 FROM panel_sessions WHERE token=?", (token,)).fetchone())
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)
        self.assertEqual((await self.client.get("/assistant/profile")).status_code, 401)

    async def test_deleted_account_kills_live_profile_session(self):
        await self.pair()
        self.assertEqual((await self.client.get("/assistant/profile")).status_code, 200)
        self.a.store.db.execute("DELETE FROM accounts WHERE username='tester'")
        self.a.store.db.commit()
        # Сеанс и сопоставление ещё в базе, но учётки нет — профиль недоступен.
        self.assertEqual((await self.client.get("/assistant/profile")).status_code, 401)

    async def test_removing_one_admin_keeps_the_other(self):
        await self.pair()  # tester — админ
        self.account("admin_two", "adminpass1", "admin", salt="cd" * 16)
        self.account("admin_three", "adminpass1", "admin", salt="cd" * 16)
        client = self.second_client()
        login = await client.post("/assistant/login", json={"username": "admin_two", "password": "adminpass1"})
        self.assertEqual(login.status_code, 200, login.text)
        removed = await client.post("/assistant/users", json={"action": "remove", "username": "admin_three"})
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM accounts WHERE username='admin_three'").fetchone()[0], 0)
        survivor = self.a.store.db.execute("SELECT role FROM accounts WHERE username='admin_two'").fetchone()
        self.assertEqual(survivor["role"], "admin")
        listing = (await client.get("/assistant/users")).json()
        self.assertEqual([u["username"] for u in listing["users"]],
                         ["admin", "admin_two", "tester"])

    async def test_recovery_token_survives_short_password_attempt(self):
        await self.pair()
        await self.client.post("/assistant/profile", json={"email": "tester@example.org"})
        sent = []
        original = panel._send_mail
        panel._send_mail = lambda to, subject, body: (sent.append(body), True)[1]
        self.addCleanup(setattr, panel, "_send_mail", original)
        r = await self.client.post("/assistant/recover/send", json={"email": "tester@example.org"})
        self.assertEqual(r.status_code, 200)
        token = re.search(r"/recover/([A-Za-z0-9_-]+)", sent[0]).group(1)
        short = await self.client.post("/assistant/recover/" + token, json={"password": "123"})
        self.assertEqual(short.status_code, 422)
        # Неудачная попытка не должна израсходовать токен и сменить пароль.
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM recovery").fetchone()[0], 1)
        self.assertEqual((await self.client.get("/assistant/recover/" + token)).status_code, 200)
        ok = await self.client.post("/assistant/recover/" + token, json={"password": "freshpass1"})
        self.assertEqual(ok.status_code, 200, ok.text)
        login = await self.client.post("/assistant/login", json={"username": "tester", "password": "freshpass1"})
        self.assertEqual(login.status_code, 200)
        old = await self.client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
        self.assertEqual(old.status_code, 401)

    async def test_login_limiter_window_expires(self):
        await self.pair()
        for _ in range(10):
            bad = await self.client.post("/assistant/login", json={"username": "tester", "password": "не тот"})
            self.assertEqual(bad.status_code, 401)
        blocked = await self.client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
        self.assertEqual(blocked.status_code, 429)

        real_time = panel.time
        offset = {"seconds": 0.0}

        class ShiftedClock:
            """Часы модуля панели, сдвинутые вперёд на offset['seconds']."""

            def time(self):
                return real_time.time() + offset["seconds"]

            def __getattr__(self, name):
                return getattr(real_time, name)

        panel.time = ShiftedClock()
        self.addCleanup(setattr, panel, "time", real_time)
        offset["seconds"] = 301
        after = await self.client.post("/assistant/login", json={"username": "tester", "password": "secret123"})
        self.assertEqual(after.status_code, 200, after.text)

    async def test_removing_user_kills_their_live_session(self):
        await self.pair()
        added = await self.client.post("/assistant/users", json={"username": "mama", "password": "secret456"})
        self.assertEqual(added.status_code, 200, added.text)
        victim = self.second_client()
        login = await victim.post("/assistant/login", json={"username": "mama", "password": "secret456"})
        self.assertEqual(login.status_code, 200)
        self.assertEqual((await victim.get("/assistant/data")).status_code, 200)
        removed = await self.client.post("/assistant/users", json={"action": "remove", "username": "mama"})
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual((await victim.get("/assistant/data")).status_code, 401)
        token = victim.cookies.get("assistant_session")
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM panel_sessions WHERE token=?", (token,)).fetchone()[0], 0)

    async def test_all_cookies_are_scoped_to_assistant_path(self):
        login = await self.pair()
        self.assertIn("path=/assistant", self.cookie_parts(login))
        data = await self.client.get("/assistant/data")
        self.assertIn("path=/assistant", self.cookie_parts(data))
        self.assertIn("assistant_session=" + self.client.cookies.get("assistant_session").lower(),
                      data.headers["set-cookie"].lower())
        logout = await self.client.post("/assistant/logout")
        self.assertEqual(logout.status_code, 200)
        parts = self.cookie_parts(logout)
        self.assertIn("path=/assistant", parts)
        self.assertIn('assistant_session=""', parts)
        self.assertTrue(any(part.startswith("max-age=0") for part in parts), parts)


if __name__ == "__main__":
    unittest.main()