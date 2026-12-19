import hashlib
import re
import tempfile
import time
import unittest
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from unittest.mock import patch

from alice_server import assistant_panel, webtools
from alice_server.assistant import Assistant
from alice_server.assistant_panel import router
from alice_server.config import Config


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        assistant_panel._TODAY_CACHE.clear()
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.a = Assistant(SimpleNamespace(cfg=cfg, connections={}))
        self.app = FastAPI()
        self.app.include_router(router(self.a))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://assistant.local")
        self.addAsyncCleanup(self.client.aclose)

    def device(self):
        return "acc:tester"

    async def pair(self):
        salt = "ab" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("tester", salt + "$" + digest, "admin", "", time.time()))
        self.a.store.db.commit()
        response = await self.client.post("/assistant/login",
                                          json={"username": "tester", "password": "secret123"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        return response

    async def test_removed_account_session_is_rejected_before_refresh(self):
        await self.pair()
        db = self.a.store.db
        with db:
            db.execute("DELETE FROM accounts WHERE username='tester'")
            db.execute("UPDATE panel_sessions SET expires=?", (time.time() + 10,))
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)
        self.assertFalse(db.execute("SELECT 1 FROM panel_sessions").fetchone())
        self.assertFalse(db.execute("SELECT 1 FROM settings WHERE device='panel'").fetchone())

    async def test_probe_cleanup_preserves_household_writes_and_other_logins(self):
        from tools.panel_probe_account import probe_account
        await self.pair()
        db = self.a.store.db
        with self.assertRaisesRegex(RuntimeError, "simulate interruption"):
            with probe_account(db) as (username, password):
                other = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://assistant.local")
                self.addAsyncCleanup(other.aclose)
                self.assertEqual((await other.post("/assistant/login", json=dict(username=username, password=password))).status_code, 200)
                self.a.store.set_setting("station", "notifications", True)
                self.a.store.set_setting("acc:" + username, "test", "yes")
                self.a.store.add_job("station", "timer", "Чай", time.time() + 3600)
                raise RuntimeError("simulate interruption")
        self.assertTrue(self.a.store.setting("station", "notifications"))
        self.assertEqual(len(self.a.store.jobs("station")), 1)
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 200)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM panel_sessions").fetchone()[0], 1)
        self.assertIsNone(self.a.store.setting("acc:" + username, "test"))
        self.assertEqual((await other.get("/assistant/data")).status_code, 401)
        self.assertFalse(db.execute("SELECT 1 FROM accounts WHERE username=?", (username,)).fetchone())

    async def test_household_commands_in_isolated_database(self):
        # The real panel shares a station's jobs and items across all accounts.
        # Run destructive smoke cases here, never against a logged-in home.
        await self.pair()
        self.a.svc.connections["mini"] = {object()}
        self.a.svc.cfg.memory.enabled = False

        async def ask(text):
            r = await self.client.post("/assistant/ask", json={"text": text})
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()["spoken"])
            return r.json()["answer"].lower()

        for count, cancel in ((1, "отмени таймер"), (2, "отмени все таймеры")):
            for n in range(count):
                await ask(f"поставь таймер на {n + 30} минут")
            jobs = self.a.store.jobs("mini")
            self.assertEqual(len(jobs), count)
            await ask(cancel)
            self.assertEqual([self.a.store.job(j["id"], "mini")["status"] for j in jobs], ["cancelled"] * count)

        for kind, write, read, marker in (
            ("shopping", "добавь в покупки молоко", "список покупок", "молоко"),
            ("note", "запиши заметку купить хлеб", "мои заметки", "хлеб"),
            ("todo", "добавь дело купить чай", "мои дела", "чай"),
        ):
            await ask(write)
            self.assertEqual(len(self.a.store.items("mini", kind)), 1)
            self.assertIn(marker, await ask(read))
        await ask("напомни мне через 30 минут купить сыр")
        self.assertIn("сыр", await ask("покажи напоминания"))
        await ask("поставь будильник на завтра в 7:30")
        self.assertRegex(await ask("покажи будильники"), "7:30|семь")
        self.assertEqual({j["kind"] for j in self.a.store.jobs("mini")}, {"reminder", "alarm"})
        await ask("запомни: марина любит чай")
        self.assertTrue(self.a.store.memories("mini"))
        self.assertIn("марина", await ask("что ты помнишь про марину?"))
        scenario = {"label": "Кино", "actions": ["tv_on"]}
        for scenarios in ([scenario], []):
            result = await self.client.post("/assistant/settings", json={"custom_scenarios": scenarios})
            self.assertEqual(result.status_code, 200)
            data = (await self.client.get("/assistant/data")).json()
            self.assertEqual([x["label"] for x in data["custom_scenarios"]], [x["label"] for x in scenarios])

    async def test_station_state_is_live_even_when_daily_summary_is_cached(self):
        await self.pair()
        svc = self.a.svc
        with patch.object(webtools, "current_brief", _silent_brief):
            for sessions, expected in ((set(), "offline"), ({object()}, "online"),
                                       ({object(), object()}, "ambiguous"), (set(), "offline")):
                svc.connections["mini"] = sessions
                today = (await self.client.get("/assistant/today")).json()
                self.assertEqual(today["station"], expected)
            svc.connections = {"first": {object()}, "second": {object()}}
            self.assertEqual((await self.client.get("/assistant/today")).json()["station"], "ambiguous")
        with patch.object(assistant_panel, "_capture", return_value=""):
            diag = await self.client.get("/assistant/diag")
        self.assertEqual(diag.json()["station"], "ambiguous")
        self.assertEqual(diag.headers["cache-control"], "no-store")

    async def test_diag_handles_failed_unit_bullet_and_idle_guard(self):
        listing = ("● kolonka-wake.service loaded failed failed Wake\n"
                   "  kolonka-liveness.service loaded inactive dead Guard\n"
                   "  kolonka-bridge.service loaded active running Bridge")
        with patch.object(assistant_panel, "_capture", return_value=listing):
            self.assertEqual(await assistant_panel._services(),
                             {"kolonka-wake.service": "failed", "kolonka-bridge.service": "active"})
        with patch.object(assistant_panel, "_capture", return_value="-- No entries --"):
            self.assertEqual(await assistant_panel._recent_errors(), [])

    async def test_say_out_requires_a_connected_client_and_single_station(self):
        await self.pair()
        self.a.svc.connections["mini"] = {object()}
        for disconnected, count, spoken in ((True, 1, False), (False, 2, False), (False, 1, True)):
            self.a.svc.connections["mini"] = {object() for _ in range(count)}
            with patch("starlette.requests.Request.is_disconnected", return_value=disconnected):
                r = await self.client.post("/assistant/ask", json={"text": "сколько будет два плюс два", "say_out": True})
            self.assertIs(r.json()["spoken"], spoken)

    async def test_login_cookie_is_persistent_without_secure_flag(self):
        response = await self.pair()
        parts = [p.strip().lower() for p in response.headers["set-cookie"].split(";")]
        self.assertIn("max-age=2592000", parts)
        self.assertIn("httponly", parts)
        self.assertFalse(any(p == "secure" for p in parts))

    async def test_wrong_credentials_are_rejected(self):
        response = await self.client.post("/assistant/login",
                                          json={"username": "tester", "password": "не тот"})
        self.assertEqual(response.status_code, 401)

    async def test_session_slides_while_used(self):
        await self.pair()
        token = self.client.cookies.get("assistant_session")
        self.a.store.db.execute("UPDATE panel_sessions SET expires=? WHERE token=?", (time.time()+3600, token))
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 200)
        row = self.a.store.db.execute("SELECT expires FROM panel_sessions WHERE token=?", (token,)).fetchone()
        self.assertGreater(row[0], time.time()+29*86400)

    async def test_data_upgrades_cookie_to_lax(self):
        await self.pair()
        resp = await self.client.get("/assistant/data")
        self.assertIn("SameSite=lax", resp.headers["set-cookie"])

    async def test_data_requires_login(self):
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)
        await self.pair()
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 200)

    async def test_empty_cookie_token_is_rejected(self):
        # Пустой токен не должен совпадать со строкой в БД: даже если такая строка есть — 401.
        self.a.store.db.execute("INSERT INTO panel_sessions VALUES (?,?)", ("", time.time()+3600))
        self.a.store.db.commit()
        self.client.cookies.set("assistant_session", "")
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)

    async def test_admin_creates_users_and_users_login(self):
        await self.pair()
        added = await self.client.post("/assistant/users", json={"username": "mama", "password": "secret456"})
        self.assertEqual(added.status_code, 200, added.text)
        listing = (await self.client.get("/assistant/users")).json()
        self.assertIn("mama", [u["username"] for u in listing["users"]])
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.client._transport.app),
                                   base_url="http://assistant.local")
        self.addAsyncCleanup(client.aclose)
        login = await client.post("/assistant/login", json={"username": "mama", "password": "secret456"})
        self.assertEqual(login.status_code, 200)

    async def test_phone_cannot_edit_another_devices_items(self):
        other = self.a.store.add_item("other", "note", "чужая запись")
        await self.pair()
        self.assertEqual((await self.client.post("/assistant/item", json={"action": "delete", "id": other})).status_code, 200)
        self.assertEqual(len(self.a.store.items("other")), 1)

    async def test_cross_site_mutation_is_rejected(self):
        await self.pair()
        response = await self.client.post("/assistant/item", json={"kind": "note", "title": "test"}, headers={"Origin": "https://other.example"})
        self.assertEqual(response.status_code, 403)

    async def test_phone_lists_jobs_settings_and_logout(self):
        await self.pair()
        for path, body in (("item", {"kind": "shopping", "title": "молоко"}), ("job", {"label": "проверка", "due": time.time()+600}), ("settings", {"notifications": True, "scene_away": ["tv_off"]})):
            response = await self.client.post("/assistant/" + path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
        data = (await self.client.get("/assistant/data")).json()
        self.assertEqual(data["items"][0]["title"], "молоко")
        self.assertEqual(data["jobs"][0]["label"], "проверка")
        self.assertTrue(data["settings"]["notifications"])
        await self.client.post("/assistant/logout")
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)

    async def test_data_projects_items_and_exposes_step_errors(self):
        await self.pair()
        self.a.store.add_item(self.device(), "note", "запись")
        mem = self.a.store.add_memory(self.device(), "fact", "пароль от витрины", "цифры наклеены сбоку")
        pid = self.a.store.add_plan(self.device(), "уборка", 0)
        sid = self.a.store.add_step(pid, 1, "vacuum", params={"room": "кухня"})
        self.a.store.update_step(sid, status="failed", result="пылесос не ответил", attempts=3)
        data = (await self.client.get("/assistant/data")).json()
        self.assertNotIn("device", data["items"][0])
        step = data["plans"][0]["steps"][0]
        self.assertEqual(step["error"], "пылесос не ответил")
        self.assertEqual(step["attempts"], 3)
        row = next(m for m in data["memory"] if m["id"] == mem)
        self.assertEqual(row["body"], "цифры наклеены сбоку")
        self.assertIn("history", data)

    async def test_memory_search_and_update(self):
        await self.pair()
        mem = self.a.store.add_memory(self.device(), "fact", "пароль от витрины", "цифры наклеены сбоку")
        response = await self.client.post("/assistant/memory", json={"action": "search", "query": "витрина"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(r["id"] == mem for r in response.json()["results"]))
        response = await self.client.post("/assistant/memory",
                                          json={"action": "update", "id": mem, "title": "пароль от витрины",
                                                "body": "новые цифры"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.a.store.memory(mem, self.device())["body"], "новые цифры")
        response = await self.client.post("/assistant/memory",
                                          json={"action": "update", "id": 999, "title": "нет", "body": ""})
        self.assertEqual(response.status_code, 404)

    async def test_history_clear(self):
        await self.pair()
        self.a.store.remember_turn(self.device(), "привет", "здорово")
        data = (await self.client.get("/assistant/data")).json()
        self.assertTrue(data["history"])
        response = await self.client.post("/assistant/history", json={"action": "clear"})
        self.assertEqual(response.status_code, 200)
        data = (await self.client.get("/assistant/data")).json()
        self.assertEqual(data["history"], [])

    async def test_diag_requires_login_and_returns_safe_structure(self):
        self.assertEqual((await self.client.get("/assistant/diag")).status_code, 401)
        await self.pair()
        data = (await self.client.get("/assistant/diag")).json()
        self.assertIsInstance(data["services"], dict)
        self.assertIsInstance(data["errors"], list)
        self.assertIn("llm_fallback", data)
        self.assertIn("connections", data)

    async def test_queue_matches_voice_without_model_or_playback(self):
        from .test_music_queue_next import _stand, _fresh, _track, Session
        from unittest.mock import Mock
        await self.pair()
        dialog = Mock(side_effect=AssertionError("unexpected model request"))
        self.a.svc.dialog = SimpleNamespace(stream=dialog)
        session = _stand()
        self.a.svc.connections["speaker"] = {session}
        music = session.svc.music
        music.sessions["speaker"] = Session("list", "Песни", queue=[_track(i) for i in range(6)], pos=1)
        _fresh(session)
        expected = session._queue_preview()
        self.assertIn("Песня 2", expected)
        for text in ("что дальше в очереди ЗГПД?", "какие три песни дальше?", "а после этой что?"):
            response = await self.client.post("/assistant/ask", json={"text": text})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["answer"], expected)
            self.assertFalse(response.json()["spoken"])
        self.assertEqual(music.sessions["speaker"].pos, 1)
        for method in (music.step, music.enqueue, music.start_wave, music.play_directives):
            method.assert_not_called()
        dialog.assert_not_called()

    async def test_queue_missing_stale_or_ambiguous_never_guesses(self):
        from .test_music_queue_next import _stand, _fresh, _track, Session
        from unittest.mock import Mock
        dialog = Mock(side_effect=AssertionError("unexpected model request"))
        self.a.svc.dialog = SimpleNamespace(stream=dialog)
        async def ask():
            return await self.client.post("/assistant/ask", json={"text": "что дальше в очереди ЗГПД?"})
        self.assertEqual((await ask()).status_code, 401)
        await self.pair()
        self.assertIn("недоступна", (await ask()).json()["answer"])
        s = _stand()
        self.a.svc.connections["speaker"] = {s}
        s.svc.music.sessions["speaker"] = Session("list", "Песни", queue=[_track(0), _track(1)], pos=0)
        _fresh(s, age=9999)
        self.assertIn("Нет свежих", (await ask()).json()["answer"])
        _fresh(s)
        s.svc.music.enabled = False
        self.assertIn("недоступна", (await ask()).json()["answer"])
        s.svc.music.enabled = True
        self.a.svc.connections["other"] = {_stand("other")}
        self.assertIn("недоступна", (await ask()).json()["answer"])
        dialog.assert_not_called()

    async def test_panel_answers_builtin_music_without_model_or_playback(self):
        """Панель отвечает на встроенные музыкальные интенты тем же маршрутом,
        что и колонка: без LLM, без диалога, без переключения трека (parity R-route)."""
        from alice_server import intents
        from unittest.mock import Mock

        await self.pair()
        dialog = Mock(side_effect=AssertionError("unexpected model request"))
        self.a.svc.dialog = SimpleNamespace(stream=dialog)
        for text in ("\u0432\u043a\u043b\u044e\u0447\u0438 \u043c\u043e\u044e \u0432\u043e\u043b\u043d\u0443", "\u0432\u043a\u043b\u044e\u0447\u0438 \u043c\u0443\u0437\u044b\u043a\u0443"):
            routed = intents.route(text, self.a.tz)
            self.assertIsNotNone(routed, text)
            self.assertEqual(routed.kind, "music", text)
            response = await self.client.post("/assistant/ask", json={"text": text})
            self.assertEqual(response.status_code, 200, text)
            self.assertEqual(response.json()["answer"], routed.text, text)
            self.assertFalse(response.json()["spoken"], text)
        dialog.assert_not_called()

    async def test_ask_uses_dialog_for_general_question(self):
        await self.pair()
        calls = []

        async def fake_stream(key, text, speaker=None):
            calls.append(text)
            yield "модель ответила"

        self.a.svc.dialog = SimpleNamespace(stream=fake_stream)
        response = await self.client.post("/assistant/ask",
                                          json={"text": "что такое квантовая запутанность"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "модель ответила")
        self.assertEqual(calls, ["что такое квантовая запутанность"])
        data = (await self.client.get("/assistant/data")).json()
        self.assertTrue(any(h["role"] == "user" and "квантовая" in h["content"] for h in data["history"]))

    async def test_ask_answers_deterministic_command_without_dialog(self):
        await self.pair()

        def boom(*args, **kwargs):
            raise AssertionError("dialog не должен вызываться")

        self.a.svc.dialog = SimpleNamespace(stream=boom)
        response = await self.client.post("/assistant/ask", json={"text": "повтори"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["answer"])

    async def test_ask_survives_silent_model(self):
        await self.pair()

        async def broken_stream(key, text, speaker=None):
            raise TimeoutError
            yield ""  # недостижимо: генератор должен хотя бы раз дойти до yield

        self.a.svc.dialog = SimpleNamespace(stream=broken_stream)
        response = await self.client.post("/assistant/ask", json={"text": "расскажи сказку"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("Модель сейчас молчит", body["answer"])
        self.assertFalse(body["spoken"])
        data = (await self.client.get("/assistant/data")).json()
        self.assertFalse(any("сказку" in h["content"] for h in data["history"]))

    async def test_ask_requires_login_and_validates_length(self):
        self.assertEqual((await self.client.post("/assistant/ask", json={"text": "привет"})).status_code, 401)
        await self.pair()
        self.assertEqual((await self.client.post("/assistant/ask", json={"text": ""})).status_code, 422)
        self.assertEqual((await self.client.post("/assistant/ask", json={"text": "x" * 1001})).status_code, 422)

    async def test_profile_email_and_password_change(self):
        await self.pair()
        r = await self.client.post("/assistant/profile", json={"email": "tester@example.org"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((await self.client.get("/assistant/profile")).json()["email"], "tester@example.org")
        r = await self.client.post("/assistant/profile/password", json={"password": "newsecret1"})
        self.assertEqual(r.status_code, 200)
        again = await self.client.post("/assistant/login", json={"username": "tester", "password": "newsecret1"})
        self.assertEqual(again.status_code, 200)

    async def test_recover_send_and_reset(self):
        await self.pair()
        await self.client.post("/assistant/profile", json={"email": "tester@example.org"})
        import alice_server.assistant_panel as panel
        original = panel._send_mail
        sent = []
        panel._send_mail = lambda to, subject, body: (sent.append((to, body)), True)[1]
        self.addCleanup(setattr, panel, "_send_mail", original)
        r = await self.client.post("/assistant/recover/send", json={"email": "tester@example.org"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(sent), 1)
        token = re.search(r"/recover/([A-Za-z0-9_-]+)", sent[0][1]).group(1)
        page = await self.client.get("/assistant/recover/" + token)
        self.assertEqual(page.status_code, 200)
        r = await self.client.post("/assistant/recover/" + token, json={"password": "freshpass1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)
        login = await self.client.post("/assistant/login", json={"username": "tester", "password": "freshpass1"})
        self.assertEqual(login.status_code, 200)

    async def test_index_serves_vue_app(self):
        response = await self.client.get("/assistant/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="app"', response.text)
        self.assertIn("panel_app.js", response.text)
        self.assertIn("unsafe-eval", response.headers.get("content-security-policy", ""))

    async def test_static_assets_served_and_confined(self):
        response = await self.client.get("/assistant/static/panel_app.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("createApp", response.text)
        response = await self.client.get("/assistant/static/vue.global.prod.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.client.get("/assistant/static/nope.js")).status_code, 404)

    async def test_ask_strips_wake_word_before_handle(self):
        await self.pair()
        r = await self.client.post("/assistant/ask", json={"text": "алиса поставь таймер на 5 минут"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Таймер", r.json()["answer"])
        jobs = self.a.store.db.execute(
            "SELECT count(*) FROM jobs WHERE kind='timer' AND status='active'").fetchone()[0]
        self.assertEqual(jobs, 1)
        self.assertEqual((await self.client.post("/assistant/ask", json={"text": "алиса"})).status_code, 422)

    async def test_ask_declined_and_multiple_match_voice_gate(self):
        await self.pair()
        r = await self.client.post("/assistant/ask", json={"text": "не включай музыку"})
        self.assertEqual(r.json()["answer"], "Хорошо, ничего не меняю.")
        r = await self.client.post("/assistant/ask", json={"text": "поставь таймер и включи музыку"})
        self.assertEqual(r.json()["answer"], "Я услышала несколько действий. Какое выполнить первым?")

    async def test_ask_silent_and_sound_intents_are_not_defeater(self):
        await self.pair()
        for phrase, expected in (("стоп", "Хорошо, молчу."), ("хватит", "Хорошо, молчу."),
                                 ("сделай громче", "громче"), ("сделай тише", "тише")):
            r = await self.client.post("/assistant/ask", json={"text": phrase})
            self.assertEqual(r.status_code, 200, phrase)
            self.assertIn(expected, r.json()["answer"], phrase)
            self.assertNotIn("Сейчас не получилось ответить.", r.json()["answer"], phrase)

    async def test_ask_media_cancel_clears_own_pending(self):
        await self.pair()
        import json as _json
        _ctx = {"pending": "media_choice", "dialog": self.device(), "ts": time.time()}
        self.a.store.db.execute(
            "INSERT OR REPLACE INTO context (device, value, updated) VALUES (?,?,?)",
            (self.device(), _json.dumps(_ctx), time.time()))
        self.a.store.db.commit()
        r = await self.client.post("/assistant/ask", json={"text": "отмена"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["answer"], "Отменила.")
        self.assertNotEqual(self.a.store.context(self.device()).get("pending"), "media_choice")

    async def test_store_init_prunes_old_terminal_rows(self):
        from alice_server.assistant_store import AssistantStore

        store = self.a.store
        now = time.time()
        old = now - 100 * 86400
        store.add_job(self.device(), "timer", "old-done", old, {})
        store.add_job(self.device(), "timer", "recent-done", now - 3600, {})
        store.add_job(self.device(), "reminder", "guarded", old, {})
        store.db.execute("UPDATE jobs SET status='done'")
        ids = {r[1]: r[0] for r in store.db.execute("SELECT id, label FROM jobs").fetchall()}
        store.db.execute("INSERT INTO outbox (token, job_id, device, text, status, created, next_try) VALUES ('guardtok', ?, ?, 'x', 'pending', ?, ?)", (ids["guarded"], self.device(), old, old))
        store.db.execute("INSERT INTO outbox (token, job_id, device, text, status, created, next_try) VALUES ('oldtok', ?, ?, 'x', 'spoken', ?, ?)", (ids["old-done"], self.device(), old, old))
        store.db.commit()
        fresh = AssistantStore(store.path)

        def job_status(jid):
            row = fresh.db.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
            return row[0] if row else None

        self.assertIsNone(job_status(ids["old-done"]))
        self.assertEqual(job_status(ids["recent-done"]), "done")
        self.assertEqual(job_status(ids["guarded"]), "notifying")
        self.assertIsNone(fresh.db.execute("SELECT token FROM outbox WHERE token='oldtok'").fetchone())
        self.assertIsNotNone(fresh.db.execute("SELECT token FROM outbox WHERE token='guardtok'").fetchone())

    async def test_ask_resume_delegates_to_handle_for_panel_timer_context(self):
        await self.pair()
        jid = self.a.store.add_job(self.device(), "timer", "Чай", time.time() + 600, {})
        r = await self.client.post("/assistant/ask", json={"text": "поставь все таймеры на паузу"})
        self.assertEqual(r.status_code, 200)
        r = await self.client.post("/assistant/ask", json={"text": "продолжу все таймеры"})
        self.assertIn("Возобновить все таймеры на паузе?", r.json()["answer"])
        r = await self.client.post("/assistant/ask", json={"text": "продолжи"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Музыкальная команда", r.json()["answer"])
        row = self.a.store.db.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
        self.assertEqual(row[0], "active")

    async def test_diag_starts_service_log_and_device_checks_together(self):
        import asyncio

        await self.pair()
        gate = asyncio.Barrier(3)

        async def status(value, *args):
            await gate.wait()
            return value

        svc = self.a.svc
        svc.vacuum = None
        svc.emby = None
        svc.lotok = SimpleNamespace(_request=lambda *args: status({"state": "ready"}))
        stats = {"warmed": True, "warming": False, "last_phrase_ms": 1050}
        svc.dialog = SimpleNamespace(local_stats=lambda: stats)
        with patch.object(assistant_panel, "_services", lambda: status({"bridge": "active"})), \
                patch.object(assistant_panel, "_recent_errors", lambda: status([])):
            response = await asyncio.wait_for(self.client.get("/assistant/diag"), 3)
        data = response.json()
        self.assertEqual(data["services"], {"bridge": "active"})
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["lotok"], "ready")
        self.assertEqual(data["local_llm"], stats)

    async def test_diag_probes_run_in_parallel(self):
        import asyncio as _asyncio

        await self.pair()
        svc = self.a.svc

        class _Resp:
            def json(self):
                return {"state": "charging", "battery": 100}

        class _SlowClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url):
                await _asyncio.sleep(0.3)
                return _Resp()

        async def _sleepy(*a, **kw):
            await _asyncio.sleep(0.3)
            return {"state": "ready"}

        svc.vacuum = SimpleNamespace(base_url="http://vacuum.test")
        svc.lotok = SimpleNamespace(_request=_sleepy)
        svc.emby = SimpleNamespace(_request=_sleepy,
                                 tv=SimpleNamespace(power_state=_sleepy))
        with patch.object(assistant_panel.httpx, "AsyncClient", _SlowClient):
            t0 = time.time()
            data = await self.client.get("/assistant/diag")
            elapsed = time.time() - t0
        self.assertEqual(data.status_code, 200)
        self.assertLess(elapsed, 0.8)
        self.assertEqual(data.json()["vacuum"], {"state": "charging", "battery": 100})

    async def test_ask_continue_after_panel_conversation(self):
        await self.pair()
        calls = []

        async def fake_stream(device, text, speaker=None):
            calls.append(text)
            yield "первый ответ" if len(calls) == 1 else "второй ответ"

        self.a.svc.dialog = SimpleNamespace(stream=fake_stream)
        r = await self.client.post("/assistant/ask", json={"text": "расскажи про космос"})
        self.assertEqual(r.json()["answer"], "первый ответ")
        r = await self.client.post("/assistant/ask", json={"text": "продолжи"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["answer"], "второй ответ")

    async def test_ask_routed_music_resets_last_domain(self):
        await self.pair()
        self.a.store.set_setting(self.device(), "last_domain", "conversation")
        r = await self.client.post("/assistant/ask", json={"text": "включи музыку"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.a.store.setting(self.device(), "last_domain", ""), "music")

    async def test_ask_stream_timeout_is_quiet_degraded_not_traceback(self):
        import httpx as _httpx

        await self.pair()

        async def fake_stream(device, text, speaker=None):
            raise _httpx.ConnectTimeout("stall")
            yield  # pragma: no cover

        self.a.svc.dialog = SimpleNamespace(stream=fake_stream)
        with self.assertLogs("alice_server.assistant_panel", level="WARNING") as logs:
            r = await self.client.post("/assistant/ask", json={"text": "расскажи про космос"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("молчит", r.json()["answer"])
        self.assertTrue(any("не ответил (ConnectTimeout)" in line for line in logs.output))
        self.assertFalse(any(line.startswith("ERROR") for line in logs.output))

    def second_client(self):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                   base_url="http://assistant.local")
        self.addAsyncCleanup(client.aclose)
        return client

    async def test_secure_cookie_only_behind_https(self):
        await self.pair()
        plain = await self.client.post("/assistant/login",
                                       json={"username": "tester", "password": "secret123"})
        self.assertNotIn("secure", plain.headers["set-cookie"].lower())
        https = await self.client.post("/assistant/login",
                                       json={"username": "tester", "password": "secret123"},
                                       headers={"X-Forwarded-Proto": "https"})
        self.assertIn("secure", https.headers["set-cookie"].lower())

    async def test_login_rate_limit_blocks_after_ten_failures(self):
        await self.pair()
        for _ in range(10):
            bad = await self.client.post("/assistant/login",
                                         json={"username": "tester", "password": "не тот"})
            self.assertEqual(bad.status_code, 401)
        blocked = await self.client.post("/assistant/login",
                                         json={"username": "tester", "password": "secret123"})
        self.assertEqual(blocked.status_code, 429)

    async def test_successful_logins_do_not_consume_quota(self):
        await self.pair()
        for _ in range(3):
            ok = await self.client.post("/assistant/login",
                                        json={"username": "tester", "password": "secret123"})
            self.assertEqual(ok.status_code, 200)
        bad = await self.client.post("/assistant/login",
                                     json={"username": "tester", "password": "не тот"})
        self.assertEqual(bad.status_code, 401)

    async def test_unknown_username_is_rejected(self):
        response = await self.client.post("/assistant/login",
                                          json={"username": "ghost", "password": "secret123"})
        self.assertEqual(response.status_code, 401)

    async def test_username_is_normalized_on_login(self):
        await self.pair()
        response = await self.client.post("/assistant/login",
                                          json={"username": "  TESTER  ", "password": "secret123"})
        self.assertEqual(response.status_code, 200)

    async def test_expired_session_cookie_is_rejected(self):
        await self.pair()
        token = self.client.cookies.get("assistant_session")
        self.a.store.db.execute("UPDATE panel_sessions SET expires=? WHERE token=?", (time.time() - 1, token))
        self.a.store.db.commit()
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 401)
        self.assertEqual((await self.client.post("/assistant/logout")).status_code, 401)

    async def test_login_sweeps_expired_sessions_and_mirrors(self):
        await self.pair()
        self.a.store.db.execute("INSERT INTO panel_sessions VALUES (?,?)", ("expiredtok", time.time() - 1))
        self.a.store.set_setting("panel", "expiredtok", "acc:tester")
        self.a.store.db.commit()
        response = await self.client.post("/assistant/login",
                                          json={"username": "tester", "password": "secret123"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.a.store.db.execute(
            "SELECT token FROM panel_sessions WHERE token='expiredtok'").fetchone())
        self.assertIsNone(self.a.store.db.execute(
            "SELECT name FROM settings WHERE device='panel' AND name='expiredtok'").fetchone())

    async def test_password_change_kills_other_sessions(self):
        await self.pair()
        other = self.second_client()
        login = await other.post("/assistant/login", json={"username": "tester", "password": "secret123"})
        self.assertEqual(login.status_code, 200)
        r = await self.client.post("/assistant/profile/password", json={"password": "freshpass1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((await self.client.get("/assistant/data")).status_code, 200)
        self.assertEqual((await other.get("/assistant/data")).status_code, 401)

    async def test_user_removal_purges_private_data(self):
        await self.pair()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("mama", "x$y", "user", "", time.time()))
        self.a.store.db.execute("INSERT INTO items (device, kind, title, value, done, created) VALUES (?,?,'купить','мол',0,?)",
                                ("acc:mama", "shopping", time.time()))
        cur = self.a.store.db.execute(
            "INSERT INTO memory (device, kind, title, body, source, provenance, status, created, updated, meta) "
            "VALUES (?,?,'т','б','explicit','explicit','active',?,?,'{}')", ("acc:mama", "fact", time.time(), time.time()))
        self.a.store.db.execute("INSERT INTO memory_vec (id, model, dim, vec) VALUES (?,? ,3,?)",
                                (cur.lastrowid, "m", b"\x00\x00"))
        self.a.store.db.commit()
        r = await self.client.post("/assistant/users", json={"action": "remove", "username": "mama"})
        self.assertEqual(r.status_code, 200)
        for table in ("items", "memory"):
            count = self.a.store.db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE device='acc:mama'").fetchone()[0]
            self.assertEqual(count, 0, table)
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM memory_vec").fetchone()[0], 0)
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM accounts WHERE username='mama'").fetchone()[0], 0)

    async def test_non_admin_gets_403_on_users(self):
        await self.pair()
        salt = "cd" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"mamaspass", bytes.fromhex(salt), 200_000).hex()
        self.a.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                ("mama", salt + "$" + digest, "user", "", time.time()))
        self.a.store.db.commit()
        client = self.second_client()
        login = await client.post("/assistant/login", json={"username": "mama", "password": "mamaspass"})
        self.assertEqual(login.status_code, 200)
        self.assertEqual((await client.get("/assistant/users")).status_code, 403)
        self.assertEqual((await client.post("/assistant/users", json={"action": "remove", "username": "tester"})).status_code, 403)

    async def test_admin_cannot_remove_self(self):
        await self.pair()
        r = await self.client.post("/assistant/users", json={"action": "remove", "username": "tester"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM accounts WHERE username='tester'").fetchone()[0], 1)

    async def test_recovery_token_is_single_use(self):
        await self.pair()
        await self.client.post("/assistant/profile", json={"email": "tester@example.org"})
        import alice_server.assistant_panel as panel
        sent = []
        original = panel._send_mail
        panel._send_mail = lambda to, subject, body: (sent.append(body), True)[1]
        self.addCleanup(setattr, panel, "_send_mail", original)
        await self.client.post("/assistant/recover/send", json={"email": "tester@example.org"})
        token = re.search(r"/recover/([A-Za-z0-9_-]+)", sent[0]).group(1)
        r = await self.client.post("/assistant/recover/" + token, json={"password": "freshpass1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((await self.client.get("/assistant/recover/" + token)).status_code, 400)
        self.assertEqual((await self.client.post("/assistant/recover/" + token,
                                                json={"password": "another1"})).status_code, 400)
        login = await self.client.post("/assistant/login", json={"username": "tester", "password": "freshpass1"})
        self.assertEqual(login.status_code, 200)

    async def test_expired_recovery_token_is_rejected(self):
        await self.pair()
        self.a.store.db.execute("INSERT INTO recovery VALUES (?,?,?)",
                                (hashlib.sha256(b"expiredtoken").hexdigest(), "tester", time.time() - 1))
        self.a.store.db.commit()
        self.assertEqual((await self.client.get("/assistant/recover/expiredtoken")).status_code, 400)
        self.assertEqual((await self.client.post("/assistant/recover/expiredtoken",
                                                json={"password": "newpass1"})).status_code, 400)

    async def test_recover_send_rate_limit(self):
        await self.pair()
        for _ in range(5):
            r = await self.client.post("/assistant/recover/send", json={"email": "ghost@example.org"})
            self.assertEqual(r.status_code, 200)
        blocked = await self.client.post("/assistant/recover/send", json={"email": "ghost@example.org"})
        self.assertEqual(blocked.status_code, 429)

    async def test_recover_unknown_email_sends_no_mail(self):
        await self.pair()
        import alice_server.assistant_panel as panel
        sent = []
        original = panel._send_mail
        panel._send_mail = lambda to, subject, body: (sent.append(to), True)[1]
        self.addCleanup(setattr, panel, "_send_mail", original)
        r = await self.client.post("/assistant/recover/send", json={"email": "ghost@example.org"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sent, [])
        self.assertEqual(self.a.store.db.execute("SELECT COUNT(*) FROM recovery").fetchone()[0], 0)

    async def test_recover_mail_failure_returns_502(self):
        await self.pair()
        await self.client.post("/assistant/profile", json={"email": "tester@example.org"})
        import alice_server.assistant_panel as panel
        original = panel._send_mail
        panel._send_mail = lambda to, subject, body: False
        self.addCleanup(setattr, panel, "_send_mail", original)
        r = await self.client.post("/assistant/recover/send", json={"email": "tester@example.org"})
        self.assertEqual(r.status_code, 502)

    async def test_profile_email_validation(self):
        await self.pair()
        self.assertEqual((await self.client.post("/assistant/profile", json={"email": "не почта"})).status_code, 422)
        r = await self.client.post("/assistant/profile", json={"email": ""})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((await self.client.get("/assistant/profile")).json()["email"], "")

    async def test_custom_scenarios_roundtrip(self):
        await self.pair()
        r = await self.client.post("/assistant/settings", json={"custom_scenarios": [
            {"label": "Вечер кино", "actions": ["tv_on", "music_off", "hack"]}]})
        self.assertEqual(r.status_code, 200)
        data = (await self.client.get("/assistant/data")).json()
        self.assertEqual(data["custom_scenarios"], [{"label": "Вечер кино", "actions": ["tv_on", "music_off"]}])
        await self.client.post("/assistant/settings", json={"custom_scenarios": [{"label": "  ", "actions": ["tv_on"]}]})
        self.assertEqual((await self.client.get("/assistant/data")).json()["custom_scenarios"], [])
        self.assertEqual((await self.client.get("/assistant/static/__init__.py")).status_code, 404)

    async def test_today_requires_login(self):
        self.assertEqual((await self.client.get("/assistant/today")).status_code, 401)

    async def test_today_empty_day_is_free(self):
        await self.pair()
        with patch.object(webtools, "current_brief", _silent_brief):
            body = (await self.client.get("/assistant/today")).json()
        self.assertEqual(body["timeline"], [])
        self.assertEqual(body["todos"], 0)
        self.assertEqual(body["shopping"], 0)
        self.assertIsNone(body["weather"])
        self.assertIsNone(body["calendar"])

    async def test_today_orders_timeline_and_counts_items(self):
        await self.pair()
        now = time.time()
        self.a.store.add_job(self.device(), "reminder", "Позвонить маме", now + 3600, {})
        self.a.store.add_job(self.device(), "timer", "Чайник", now + 600, {})
        self.a.store.add_item(self.device(), "todo", "Оплатить интернет")
        self.a.store.add_item(self.device(), "shopping", "Хлеб")
        with patch.object(webtools, "current_brief", _brief_ok):
            body = (await self.client.get("/assistant/today")).json()
        self.assertEqual([t["label"] for t in body["timeline"]], ["Чайник", "Позвонить маме"])
        self.assertEqual(body["todos"], 1)
        self.assertEqual(body["shopping"], 1)
        self.assertEqual(body["weather"], "Сейчас минус два градуса")

    async def test_today_hides_broken_calendar(self):
        await self.pair()
        self.a.store.set_setting(self.device(), "calendar_ics", "http://example.com/cal.ics")
        with patch.object(webtools, "current_brief", _silent_brief):
            body = (await self.client.get("/assistant/today")).json()
        self.assertIsNone(body["calendar"])


    async def test_panel_switch_reaches_station_device(self):
        await self.pair()
        self.a.store.add_job("station-1", "timer", "Чайник", time.time() + 60, {})
        r = await self.client.post("/assistant/settings", json={"notifications": False})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.a.store.setting("station-1", "notifications", True))
        data = (await self.client.get("/assistant/data")).json()
        self.assertFalse(data["settings"]["notifications"])

    async def test_migration_carries_account_settings_to_station_once(self):
        self.a.store.set_setting("acc:x", "notifications", False)
        self.a.store.set_setting("acc:x", "verbosity", "long")
        self.a.store.set_setting("station-1", "verbosity", "short")
        self.a.store.add_job("station-1", "timer", "Чайник", time.time() + 60, {})
        self.a.migrate_panel_settings()
        self.assertFalse(self.a.store.setting("station-1", "notifications", True))
        self.assertEqual(self.a.store.setting("station-1", "verbosity", "long"), "short")


async def _silent_brief():
    return None


async def _brief_ok():
    return "Сейчас минус два градуса"