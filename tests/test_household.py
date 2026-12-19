"""Two panel sessions, a separate user and the real station command router, all offline."""
import hashlib
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from alice_server import assistant_panel, webtools
from tests import test_voice_intent as fixture


class HouseholdTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.v = fixture.VoiceIntentTests()
        self.v.addCleanup, self.v.addAsyncCleanup = self.addCleanup, self.addAsyncCleanup
        await self.v.asyncSetUp()
        self.a = self.v.f.a
        self.store = self.a.store
        self.a.svc.connections = {"speaker": {self.v.session}}
        self.say = self.v.say
        self.app = FastAPI()
        assistant_panel._TODAY_CACHE.clear()
        for username, role in (("admin", "admin"), ("guest", "user")):
            salt = "fe" * 16
            digest = hashlib.pbkdf2_hmac("sha256", b"fixture", bytes.fromhex(salt), 200000).hex()
            self.store.db.execute("INSERT INTO accounts VALUES (?,?,?,?,?)",
                                  (username, salt + "$" + digest, role, "", time.time()))
        self.store.db.commit()
        self.app.include_router(assistant_panel.router(self.a))
        self.phone = await self.login("admin")
        self.tablet = await self.login("guest")
        for where in (webtools, assistant_panel.maintenance):
            m = patch.object(where, "current_brief" if where == webtools else "read", AsyncMock(return_value=None if where == webtools else assistant_panel.maintenance.Consumables()))
            m.start()
            self.addCleanup(m.stop)

    async def login(self, name):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://panel/assistant/")
        self.addAsyncCleanup(client.aclose)
        r = await client.post("login", json={"username": name, "password": "fixture"})
        self.assertEqual(r.status_code, 200)
        return client

    async def get(self, client, path="data"):
        r = await client.get(path)
        self.assertEqual(r.status_code, 200)
        return r.json()

    async def post(self, client, path, **body):
        r = await client.post(path, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def asyncTearDown(self):
        self.assertEqual(self.v.model, [])
        self.v.session._music_command.assert_not_called()
        self.v.f.emby.execute.assert_not_called()
        self.v.session.svc.vacuum.execute.assert_not_called()
        self.v.session.svc.lotok.clean.assert_not_called()

    async def test_list_from_phone_to_voice_and_back(self):
        await self.post(self.phone, "item", kind="todo", title="полить цветы")
        self.assertEqual((await self.get(self.tablet))["items"][0]["title"], "полить цветы")
        self.assertIn("полить цветы", await self.say("Мои дела"))
        self.assertIn("позвонить врачу", await self.say("Запиши в дела позвонить врачу"))
        self.assertEqual([i["title"] for i in (await self.get(self.tablet))["items"]], ["полить цветы", "позвонить врачу"])
        self.assertIn("позвонить врачу", (await self.post(self.phone, "ask", text="Что у меня в делах?"))["answer"])
        self.assertIn("Готово", await self.say("Заверши дело полить цветы"))
        self.assertEqual([i["title"] for i in (await self.get(self.tablet))["items"]], ["позвонить врачу"])

    async def test_local_history_reuses_question_format_without_editing_saved_text(self):
        with patch("alice_server.assistant_store.time.time", return_value=1704067200):
            self.store.remember_turn("speaker", "Первая планета?", "Меркурий.")
            history = self.store.history("speaker", local_tz="Europe/Moscow")
            self.assertEqual(history[0]["content"], "[03:00] Первая планета?")
            self.assertEqual(history[1]["content"], "Меркурий.")
            self.assertEqual(self.store.history("speaker")[0]["content"], "Первая планета?")
            self.assertFalse(self.store.history("acc:other", local_tz="Europe/Moscow"))

    async def test_greetings_skip_command_planner_in_chat_and_voice(self):
        from alice_server import command_plan
        self.a.svc.cfg.llm.semantic_commands = True
        self.a.svc.cfg.llm.plan_model = "test"
        self.assertTrue(command_plan.available(self.a, "speaker"))
        self.assertTrue(command_plan.available(self.a, "acc:admin"))

        async def answer(*args, **kwargs):
            yield "Рада слышать."

        with patch.object(self.a.svc.dialog, "stream", answer), patch.object(
                command_plan, "propose", AsyncMock(return_value=None)) as plan:
            for phrase in ("Привет, как дела?", "Как у тебя дела сегодня?", "Как прошёл твой день?",
                           "Есть время поговорить?", "Добрый день!", "Какого цвета небо в ясный день?",
                           "Чем отличается звук от шума?", "Кто изобрёл телевизор?"):
                self.assertEqual(command_plan.domains(phrase), set())
                self.assertIn("Рада слышать", await self.say(phrase))
                self.assertIn("Рада слышать", (await self.post(self.phone, "ask", text=phrase))["answer"])
            plan.assert_not_awaited()
        for phrase, target in (("Как дела дома?", "home"), ("Добрый день, покажи мои дела", "todo"),
                               ("Какие у меня дела сегодня?", "todo"), ("Сколько сейчас времени?", "clock")):
            self.assertIn(target, command_plan.domains(phrase))

    async def test_natural_questions(self):
        await self.say("Добавь дело проверить почту")
        for phrase in ("Какие у меня дела?", "Что у меня в списке дел?", "Назови мои дела", "Покажи дела",
                       "Что там по делам?", "Что мне нужно сделать?", "Какие у меня задачи?", "Какие дела на сегодня?",
                       "Что у меня за дела?", "Есть ли у меня дела?", "А что в делах?", "Прочитай список дел",
                       "Какие дела у меня есть?", "Что у нас по делам?", "Что осталось сделать?", "Что я должен сделать?"):
            with self.subTest(phrase=phrase):
                self.assertIn("проверить почту", await self.say(phrase))
        self.assertIn("одно", (await self.say("Сколько у меня дел?")).lower())

    async def test_summary_recounts_on_each_read(self):
        self.assertEqual((await self.get(self.tablet, "today"))["todos"], 0)
        await self.post(self.phone, "item", kind="todo", title="зонт")
        await self.say("Добавь в покупки сыр")
        summary = await self.get(self.tablet, "today")
        self.assertEqual((summary["todos"], summary["shopping"]), (1, 1))
        await self.say("Заверши дело зонт")
        self.assertEqual((await self.get(self.tablet, "today"))["todos"], 0)

    async def test_household_week_projects_repeats_and_updates_after_cancel(self):
        jid = self.store.add_job("speaker", "reminder", "Корм", time.time() + 1800, {"days": list(range(7))})
        self.store.add_job("unrelated", "reminder", "Чужое", time.time() + 1800)
        data = (await self.get(self.tablet, "today"))["agenda"]
        self.assertEqual(len(data), 7)
        self.assertTrue(all([e["label"] for e in day["events"]] == ["Корм"] for day in data[1:]))
        self.assertNotIn("Чужое", str(data))
        self.assertIn("Корм", await self.say("Какие планы на послезавтра?"))
        self.assertIn("Корм", await self.say("А на выходных?"))
        await self.post(self.phone, "job", action="cancel", id=jid)
        self.assertFalse(any(d["events"] for d in (await self.get(self.tablet, "today"))["agenda"]))

    async def test_alarm_delivery_target(self):
        await self.post(self.phone, "job", kind="reminder", label="тест", due=time.time()+1800)
        self.assertEqual([j["label"] for j in self.store.jobs("speaker")], ["тест"])
        await self.say("Поставь таймер на минуту")
        jobs = (await self.get(self.tablet))["jobs"]
        self.assertEqual([j["kind"] for j in jobs], ["timer", "reminder"])
        await self.post(self.tablet, "job", action="cancel", id=jobs[0]["id"])
        self.assertEqual([j["kind"] for j in self.store.jobs("speaker")], ["reminder"])

    async def test_history_is_not_copied_and_undo_belongs_to_session(self):
        old = self.store.add_item("speaker", "todo", "старое")
        self.store.add_item("acc:admin", "todo", "второе")
        before = self.store.db.total_changes
        rows = (await self.get(self.phone))["items"]
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual([r["title"] for r in rows], ["старое", "второе"])
        result = await self.post(self.phone, "item", action="done", id=old, want_undo=True)
        self.assertNotIn("старое", await self.say("Прочитай мои дела"))
        undo = result["undo"]
        self.assertEqual((await self.tablet.post("item/undo", json=undo)).status_code, 409)
        await self.post(self.phone, "item/undo", **undo)
        self.assertIn("старое", await self.say("Мои дела"))
        await self.post(self.tablet, "item", action="delete", id=old)
        self.assertEqual([r["title"] for r in self.store.items("speaker", "todo")], ["второе"])

    async def test_shopping_and_second_account(self):
        guest = await self.login("guest")
        await self.post(self.phone, "item", kind="shopping", title="рис")
        self.assertIn("рис", await self.say("Что купить?"))
        await self.say("Добавь в покупки молоко")
        self.assertEqual([i["title"] for i in (await self.get(self.tablet))["items"]], ["рис", "молоко"])
        self.assertEqual((await self.get(guest, "today"))["shopping"], 2)
        self.assertEqual((await guest.get("users")).status_code, 403)
        self.assertEqual((await self.phone.get("users")).status_code, 200)
        await self.say("Вычеркни рис")
        self.assertEqual([i["title"] for i in (await self.get(self.phone))["items"]], ["молоко"])

    async def test_note_and_task_existing_before_first_station_connection(self):
        self.a.svc.connections.clear()
        await self.post(self.phone, "item", kind="note", title="макет")
        await self.post(self.tablet, "item", kind="todo", title="сверить чек")
        self.a.svc.connections["speaker"] = {self.v.session}
        self.store.remember_station()
        self.assertIn("сверить чек", await self.say("Что у меня в списке дел?"))
        self.assertIn("макет", await self.say("Мои заметки"))
        note = (await self.get(self.tablet))["items"][0]
        body = dict(id=note["id"], revision=note["revision"], title="макет", value="карандаш")
        await self.post(self.tablet, "note/edit", **body)
        self.assertEqual((await self.phone.post("note/edit", json=body)).status_code, 409)
        await self.say("К заметке про макет допиши линейка")
        self.a.svc.connections.clear()
        self.store._last_station = None
        for client in (self.phone, self.tablet):
            rows = (await self.get(client))["items"]
            self.assertIn("линейка", rows[0]["title"])
            self.assertEqual(rows[0]["value"], "карандаш")
            self.assertEqual(rows[1]["title"], "сверить чек")

    async def test_multiple_stations_and_forged_target(self):
        self.store.add_item("speaker", "todo", "первое")
        other = self.store.add_item("another", "todo", "второе")
        await self.post(self.tablet, "item", action="delete", id=other, device="another")
        self.assertEqual([i["title"] for i in self.store.items("another", "todo")], ["второе"])
        self.assertEqual([i["title"] for i in (await self.get(self.phone))["items"]], ["первое"])
        self.a.svc.connections["another"] = {object()}
        self.assertEqual((await self.get(self.tablet))["items"], [])

    async def test_memory_plans_and_fact_from_other_login(self):
        self.a.memory.embedder = None
        await self.post(self.tablet, "memory", action="add", kind="fact", title="коробка в шкафу")
        plan = self.store.add_plan("speaker", "проверка", time.time()+900)
        data = await self.get(self.phone)
        self.assertEqual(data["plans"][0]["id"], plan)
        self.assertEqual(data["memory"][0]["title"], "коробка в шкафу")
        await self.post(self.tablet, "plan", action="cancel_plan", id=plan)
        self.assertEqual((await self.get(self.phone))["plans"], [])
        await self.post(self.phone, "memory", action="delete", id=data["memory"][0]["id"])
        self.assertEqual(self.store.memories("speaker"), [])

    async def test_existing_panel_alert_fires_once_to_station(self):
        self.a.svc.connections.clear()
        due = time.time() + 180
        job = self.store.add_job("acc:guest", "reminder", "встреча", due)
        self.a.svc.connections["speaker"] = {self.v.session}
        self.assertEqual(self.store.jobs("speaker")[0]["id"], job)
        for t in (due+1, due+2):
            self.store.fire_due(t, self.a.tz, self.a.render)
        self.assertEqual([(r["device"], r["job_id"]) for r in self.store.pending(due+3)], [("speaker", job)])

    async def test_schedule_outbox_and_shared_schedule(self):
        guest = await self.login("guest")
        self.store.add_job("speaker", "action", "сценарий", time.time()+900)
        await self.post(self.phone, "ask", text="Поставь таймер на две минуты")
        jobs = (await self.get(self.tablet))["jobs"]
        self.assertEqual([j["kind"] for j in jobs], ["timer", "action"])
        self.assertEqual(len((await self.get(guest, "today"))["timeline"]), 2)
        j = jobs[0]
        self.assertEqual(j["id"], (await self.get(self.phone))["jobs"][0]["id"])
        self.store.fire_due(j["due"]+1, self.a.tz, self.a.render)
        alerts = self.store.pending(j["due"]+2)
        self.assertEqual([(r["device"], r["job_id"]) for r in alerts], [("speaker", j["id"])])

    async def test_edit_negation_and_duplicate_names(self):
        await self.post(self.phone, "item", kind="todo", title="проверить почту")
        await self.say("Переименуй задачу проверить почту на забрать заказ")
        self.assertIn("забрать заказ", await self.say("Мои дела"))
        await self.say("Добавь забрать заказ в список дел")
        for phrase in ("Не добавляй дело полить цветы", "Не удаляй дело забрать заказ", "Удали все дела",
                       "Удали дело забрать заказ", "Закрой задачу забрать заказ"):
            await self.say(phrase)
            self.assertEqual([r["title"] for r in (await self.get(self.phone))["items"]], ["забрать заказ"] * 2)
        await self.say("Отметь дело номер два выполненным")
        self.assertEqual(len((await self.get(self.phone))["items"]), 1)

    async def test_large_count_and_empty(self):
        self.assertIn("пуст", await self.say("Какие у меня дела?"))
        for i in range(101):
            self.store.add_item("acc:admin", "todo", str(i))
        self.assertIn("101 дело", await self.say("Сколько у меня дел?"))

    async def test_login_revoked_shared_lists_remain(self):
        self.a.svc.connections.clear()
        await self.post(self.tablet, "item", kind="todo", title="проверить почту")
        self.a.svc.connections["speaker"] = {self.v.session}
        await self.post(self.tablet, "item", kind="shopping", title="рис")
        self.store.remember_turn("acc:guest", "текст", "ответ")
        await self.post(self.phone, "users", action="remove", username="guest")
        self.assertEqual((await self.tablet.get("data")).status_code, 401)
        self.assertEqual(self.store.history("acc:guest"), [])
        self.assertEqual([r["title"] for r in (await self.get(self.phone))["items"]], ["проверить почту", "рис"])
        self.assertIn("проверить почту", await self.say("Прочитай дела"))
