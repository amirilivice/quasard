import json
import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from alice_server.assistant import Assistant, MARKER
from alice_server.assistant_store import AssistantStore, next_due
from alice_server.assistant_time import duration, when
from alice_server.assistant_math import calculate
from alice_server.config import Config
from alice_server.webtools import forecast_indices


class DurableStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "assistant.sqlite3"

    def test_deadlines_recover_once_after_restart_and_receipts_persist(self):
        store = AssistantStore(self.path)
        jid = store.add_job("speaker", "timer", "яйца", 100)
        store.db.close()
        store = AssistantStore(self.path)
        store.fire_due(200, "Europe/Moscow", lambda j, n: j["label"])
        store.fire_due(201, "Europe/Moscow", lambda j, n: j["label"])
        pending = store.pending(201)
        self.assertEqual(len(pending), 1)
        self.assertEqual(store.job(jid, "speaker")["status"], "ringing")
        store.spoken(pending[0]["token"], 202)
        store.db.close()
        self.assertEqual(AssistantStore(self.path).pending(300), [])

    def test_due_update_and_delivery_insert_roll_back_together(self):
        store = AssistantStore(self.path)
        store.add_job("s", "timer", "first", 100)
        store.add_job("s", "timer", "bad", 101)
        def render(job, now):
            if job["label"] == "bad":
                raise ValueError("failure while rendering")
            return "ok"
        with self.assertRaises(ValueError):
            store.fire_due(200, "UTC", render)
        self.assertEqual(store.pending(200), [])
        self.assertEqual(len(store.jobs("s", statuses=("active",))), 2)

    def test_recurrence_skips_missed_days_preserves_local_time(self):
        tz = ZoneInfo("Europe/Moscow")
        due = datetime(2026, 12, 4, 7, 30, tzinfo=tz).timestamp()
        now = datetime(2026, 12, 6, 10, tzinfo=tz).timestamp()
        actual = datetime.fromtimestamp(next_due(due, {"days": [0,1,2,3,4]}, now, str(tz)), tz)
        self.assertEqual((actual.day, actual.hour, actual.minute), (7, 7, 30))

    def test_explicit_memory_and_lists_survive_restart_and_device_isolation(self):
        store = AssistantStore(self.path)
        store.add_item("s", "fact", "ключи в ящике")
        store.add_item("s", "shopping", "молоко")
        store.db.close()
        store = AssistantStore(self.path)
        # Явная память переехала из items в таблицу memory при открытии базы.
        self.assertEqual(store.memories("s")[0]["title"], "ключи в ящике")
        self.assertEqual(store.items("s", "shopping")[0]["title"], "молоко")
        other_id = store.add_memory("other", "fact", "чужая запись")
        store.delete_memory(other_id, "s")  # чужую запись устройством «s» удалить нельзя
        self.assertEqual(store.memories("other")[0]["title"], "чужая запись")
        store.delete_memory(other_id, "other")
        self.assertEqual(store.memories("other"), [])


class ParsingTests(unittest.TestCase):
    def test_relative_compound_and_civil_time(self):
        now = datetime(2026, 12, 8, 8, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
        self.assertEqual(when("таймер яйца на две минуты тридцать секунд", now)[0], now + 150)
        self.assertEqual(when("таймер на минуту", now)[0], now + 60)
        due, rec, rest = when("напомни завтра в девять утра позвонить маме", now)
        self.assertEqual(datetime.fromtimestamp(due, ZoneInfo("Europe/Moscow")).day, 9)
        self.assertIn("позвонить маме", rest)
        self.assertIsNone(when("будильник в 28:90", now)[0])
        self.assertEqual(datetime.fromtimestamp(when("будильник в семь тридцать",now)[0], ZoneInfo("Europe/Moscow")).minute,30)
        self.assertEqual(datetime.fromtimestamp(when("будильник в двадцать три",now)[0], ZoneInfo("Europe/Moscow")).hour,23)
        self.assertEqual(when("таймер яйца десять минут",now)[0], now+600)
        self.assertIsNone(when("таймер на минус пять минут",now)[0])
        self.assertEqual(datetime.fromtimestamp(when("напомни 10 декабря в 9 утра позвонить маме",now)[0],ZoneInfo("Europe/Moscow")).day,10)
        self.assertEqual(datetime.fromtimestamp(when("напомни в понедельник в 10 позвонить маме",now)[0],ZoneInfo("Europe/Moscow")).day,14)
        self.assertEqual(when("будильник каждую пятницу в 8 утра",now)[1],{"days":[4]})
        self.assertEqual(datetime.fromtimestamp(when("будильник в восемь ноль пять",now)[0],ZoneInfo("Europe/Moscow")).minute,5)
        self.assertEqual(datetime.fromtimestamp(when("будильник в двенадцать ночи",now)[0],ZoneInfo("Europe/Moscow")).hour,0)
        self.assertIsNone(when("напомни сегодня в семь утра позвонить маме",now)[0])

    def test_arithmetic_percent_conversion_and_unsafe_input(self):
        self.assertEqual(calculate("сколько будет два плюс три умножить на четыре"), "14.")
        self.assertEqual(calculate("двадцать процентов от двухсот"), "40.")
        self.assertEqual(calculate("переведи пять километров в метры"), "5000 метров.")
        self.assertIn("ноль", calculate("посчитай 1 / 0"))
        self.assertIn("Не удалось", calculate("посчитай 9 ** 99999"))
        self.assertIsNone(calculate("посчитай __import__('os')"))
        self.assertIsNone(calculate("включи фильм Два плюс один"))

    def test_forecast_periods_are_different(self):
        day = datetime(2026, 12, 8).date()
        self.assertEqual(forecast_indices("завтра", day), [1])
        self.assertEqual(forecast_indices("послезавтра", day), [2])
        self.assertEqual(forecast_indices("на выходных", day), [4,5])


class AssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None),
                                   vacuum=SimpleNamespace(base_url="http://127.0.0.1:9086", execute=AsyncMock(return_value="Готово")))
        self.a = Assistant(self.svc)
        self.addAsyncCleanup(self.a.close)

    async def test_multiple_named_timers_pause_extend_resume_cancel(self):
        await self.a.handle("s", "поставь таймер яйца на десять минут")
        await self.a.handle("s", "поставь таймер чай на пять минут")
        await self.a.handle("s", "поставь таймер яйца на паузу")
        eggs = next(j for j in self.a.store.jobs("s") if j["label"] == "яйца")
        self.assertEqual(eggs["status"], "paused")
        await self.a.handle("s", "еще две минуты")
        self.assertGreater(self.a.store.job(eggs["id"], "s")["remaining"], 710)
        await self.a.handle("s", "продолжи таймер яйца")
        self.assertEqual(self.a.store.job(eggs["id"], "s")["status"], "active")
        await self.a.handle("s", "отмени таймер чай")
        self.assertEqual(len(self.a.store.jobs("s")), 1)

    async def test_missing_time_clarification_keeps_label(self):
        self.assertTrue((await self.a.handle("s", "напомни забрать посылку")).listen)
        reply = await self.a.handle("s", "через десять минут")
        self.assertIn("забрать посылку", reply.text)
        self.assertEqual(self.a.store.jobs("s")[0]["kind"], "reminder")

    async def test_snooze_and_stop_do_not_cancel_future_timer(self):
        past = self.a.store.add_job("s", "timer", "яйца", time.time()-1)
        future = self.a.store.add_job("s", "timer", "чай", time.time()+600)
        await self.a.tick()
        await self.a.handle("s", "отложи на две минуты")
        self.assertEqual(self.a.store.job(future, "s")["status"], "active")
        self.assertEqual(self.a.store.job(past, "s")["status"], "done")
        self.assertEqual(len(self.a.store.jobs("s")), 2)

    async def test_recurring_alarm_can_be_snoozed_without_changing_next_day(self):
        jid=self.a.store.add_job("s","alarm","подъем",time.time()-1,{"days":list(range(7))})
        await self.a.tick()
        out=self.a.store.pending(time.time()+1)[0]
        await self.a.notification("s",MARKER+out["token"],"ref","rid")
        self.a.receipt("s","ref",{"onSoundPlayerBeginTime":"50"})
        due=self.a.store.job(jid,"s")["due"]
        reply=await self.a.handle("s","отложи на пять минут")
        self.assertIn("Отложила",reply.text)
        self.assertEqual(self.a.store.job(jid,"s")["due"],due)
        self.assertEqual(len(self.a.store.jobs("s")),2)

    async def test_alarm_snooze_recovers_after_restart_but_dismissed_alarm_does_not(self):
        jid=self.a.store.add_job("s","alarm","подъем",time.time()-1,{"days":list(range(7))})
        await self.a.tick()
        out=self.a.store.pending(time.time()+1)[0]
        await self.a.notification("s",MARKER+out["token"],"ref","rid")
        self.a.receipt("s","ref",{"onSoundPlayerBeginTime":"50"})
        second=Assistant(self.svc)
        self.assertIn("s",second.ringing)
        second.dismiss("s")
        self.assertFalse(Assistant(self.svc).ringing)

    async def test_polite_timer_request_has_no_courtesy_in_label(self):
        reply=await self.a.handle("s","Можешь поставить таймер чай на пять минут пожалуйста")
        self.assertIn("запущен",reply.text)
        self.assertEqual(self.a.store.jobs("s")[0]["label"],"чай")

    async def test_edit_memory_and_note_with_evening_reminder(self):
        await self.a.handle("s","запомни ключи в ящике")
        await self.a.handle("s","исправь память один на ключи в шкафу")
        rows = self.a.store.memories("s", statuses=("active", "superseded"))
        self.assertEqual([r["title"] for r in rows if r["status"] == "active"], ["ключи в шкафу"])
        self.assertEqual(rows[0]["status"], "superseded")
        self.assertEqual(rows[0]["superseded_by"], rows[1]["id"])
        reply=await self.a.handle("s","сохрани идею сделать полку и напомни об этом завтра в восемь вечера")
        self.assertIn("Напомню",reply.text)
        self.assertEqual(self.a.store.items("s","note")[0]["title"],"сделать полку")

    async def test_receipt_requires_valid_ref_device_and_sound_start(self):
        token = self.a.store.enqueue("s", "Проверка")
        await self.a.notification("s", MARKER+token, "ref", "rid")
        self.a.receipt("other", "ref", {"onSoundPlayerBeginTime":"50"})
        self.a.receipt("s", "ref", {"onSoundPlayerBeginTime":"0"})
        self.assertIsNotNone(self.a.store.delivery(token,"s"))
        self.a.receipt("s", "rid", {"onSoundPlayerBeginTime":"50"})
        self.assertIsNone(self.a.store.delivery(token,"s"))

    async def test_dismissed_or_unknown_marker_cannot_speak(self):
        token = self.a.store.enqueue("s", "Проверка")
        self.a.delivery_inflight["s"]=(token,time.time()+30)
        self.a.dismiss("s")
        self.assertEqual((await self.a.notification("s", MARKER+token, "r", "id")).text, "")

    async def test_cancelling_conversation_preserves_unannounced_quiet_reminder(self):
        jid=self.a.store.add_job("s","reminder","позвонить маме",time.time()-1)
        await self.a.tick()
        token=self.a.store.pending(time.time()+1)[0]["token"]
        self.a.stop("s")
        self.assertIsNotNone(self.a.store.delivery(token,"s"))
        self.assertEqual(self.a.store.job(jid,"s")["status"],"notifying")

    async def test_user_lists_and_explicit_recall(self):
        await self.a.handle("s", "добавь молоко и хлеб в список покупок")
        self.assertEqual(len(self.a.store.items("s", "shopping")), 2)
        await self.a.handle("s", "купил хлеб")
        self.assertEqual(len(self.a.store.items("s", "shopping")), 1)
        await self.a.handle("s", "запомни что ключи в синем ящике")
        self.assertIn("синем ящике", (await self.a.handle("s", "где ключи")).text)
        await self.a.handle("s", "удали всю память обо мне")
        self.assertEqual(self.a.store.items("s", "fact"), [])

    async def test_private_mode_erases_history_but_keeps_explicit_notes(self):
        self.a.store.remember_turn("s", "привет", "да")
        await self.a.handle("s", "включи приватный режим")
        self.a.record("s", "секрет", "ответ")
        self.assertEqual(self.a.store.history("s"), [])
        await self.a.handle("s", "запиши заметку моя идея")
        self.assertEqual(len(self.a.store.items("s", "note")), 1)

    async def test_scheduled_off_does_not_execute_immediately(self):
        self.svc.emby = SimpleNamespace(execute=AsyncMock(return_value="Выключен"))
        reply = await self.a.handle("s", "выключи телевизор через десять минут")
        self.assertIn("Запланировала", reply.text)
        self.svc.emby.execute.assert_not_awaited()
        job = self.a.store.jobs("s")[0]
        self.a.store.update_job(job["id"], "s", due=time.time()-1)
        await self.a.tick()
        self.svc.emby.execute.assert_awaited_once()
        self.assertEqual(len(self.a.store.pending(time.time()+1)), 1)

    async def test_conversation_is_bounded_and_cancelled(self):
        self.assertTrue((await self.a.handle("s", "давай поговорим")).listen)
        self.assertTrue(self.a.conversational("s"))
        self.a.stop("s")
        self.assertFalse(self.a.conversational("s"))

    async def test_automatic_conversation_ends_on_silence_explicit_mode_survives(self):
        self.a.continue_conversation("s")
        self.assertTrue(self.a.conversational("s"))
        self.a.conversation_silence("s")
        self.assertFalse(self.a.conversational("s"))
        await self.a.handle("s", "давай поговорим")
        self.a.continue_conversation("s")
        self.a.conversation_silence("s")
        self.assertTrue(self.a.conversational("s"))
        self.a.stop("s")
        self.assertFalse(self.a.conversational("s"))

    async def test_cooking_state_survives_and_portions_scale(self):
        reply = await self.a.handle("s", "помоги приготовить омлет на четыре порции")
        self.assertIn("8 яйца", reply.text)
        second = Assistant(self.svc)
        self.assertIn("Шаг 2", (await second.handle("s", "следующий шаг")).text)

    async def test_vacuum_clarification_does_not_clean_all_rooms(self):
        self.assertTrue((await self.a.handle("s", "помой")).listen)
        self.svc.vacuum.execute.assert_not_awaited()
        await self.a.handle("s", "кухню")
        self.assertEqual(self.svc.vacuum.execute.call_args.args[0].room, "кухня")

    async def test_quiet_mode_holds_reminder_but_allows_alarm(self):
        self.svc.connections = {"s": {SimpleNamespace}}  # replaced below with an idle fake session
        session = SimpleNamespace(_voice={}, _current=None)
        self.svc.connections["s"] = [session]
        self.a.store.set_setting("s", "quiet_until", time.time()+100)
        self.a.store.add_job("s", "reminder", "дело", time.time()-1)
        self.a.store.add_job("s", "alarm", "подъем", time.time()-1)
        with patch("alice_server.station_cli.send_text", new_callable=AsyncMock, return_value=True) as send:
            await self.a.tick()
        self.assertEqual(send.await_count, 1)

    async def test_two_due_timers_are_delivered_serially_per_speaker(self):
        self.svc.connections["s"]=[SimpleNamespace(_voice={},_current=None)]
        self.a.store.add_job("s","timer","чай",time.time()-1)
        self.a.store.add_job("s","timer","яйца",time.time()-1)
        with patch("alice_server.station_cli.send_text",new_callable=AsyncMock,return_value=True) as send:
            await self.a.tick()
            self.assertEqual(send.await_count,1)
            token=send.call_args.args[0][len(MARKER):]
            await self.a.notification("s",MARKER+token,"ref","rid")
            self.a.receipt("s","ref",{"onSoundPlayerBeginTime":"50"})
            await self.a.tick()
            self.assertEqual(send.await_count,2)

    async def test_slow_device_action_does_not_block_new_timer_deadline(self):
        started=asyncio.Event()
        async def slow_action(*args):
            started.set()
            await asyncio.sleep(30)
        self.a.action=slow_action
        self.a.store.add_job("s","action","выключение",time.time()-1,payload={"action":"tv_off"})
        await asyncio.wait_for(self.a.tick(),.2)
        self.assertTrue(started.is_set())
        self.a.store.add_job("s","timer","чай",time.time()-1)
        await asyncio.wait_for(self.a.tick(),.2)
        self.assertEqual(self.a.store.pending(time.time()+1)[0]["text"],"Таймер чай закончился.")

    async def test_after_episode_off_requires_observed_end_not_missing_state(self):
        self.svc.emby=SimpleNamespace(session=AsyncMock(),_position=lambda s:s.get("position",0))
        self.a.action=AsyncMock(return_value="Телевизор выключен")
        jid=self.a.store.add_job("s","condition","После серии",time.time(),payload={"condition":"episode_end","item_id":"ep1","action":"tv_off","runtime":100*10_000_000})
        self.svc.emby.session.return_value={}
        await self.a.check_condition(self.a.store.job(jid,"s"),time.time())
        self.a.action.assert_not_awaited()
        self.svc.emby.session.return_value={"NowPlayingItem":{"Id":"ep1","RunTimeTicks":100*10_000_000},"position":85*10_000_000}
        await self.a.check_condition(self.a.store.job(jid,"s"),time.time())
        self.svc.emby.session.return_value={"NowPlayingItem":{"Id":"ep2"}}
        await self.a.check_condition(self.a.store.job(jid,"s"),time.time())
        self.a.action.assert_awaited_once_with("s","tv_off",{"condition":"episode_end","item_id":"ep1","action":"tv_off","runtime":100*10_000_000,"near_end":True})
        self.assertEqual(self.a.store.job(jid,"s")["status"],"done")

    async def test_device_offline_notifications_are_debounced_and_recovery_reported(self):
        now=time.time()
        for i in range(4):self.a.notice_connection("s","vacuum",now+i*30,True)
        rows=self.a.store.pending(now+200)
        self.assertEqual(len(rows),1)
        self.assertIn("Пылесос",rows[0]["text"])
        self.a.notice_connection("s","vacuum",now+150,False)
        self.assertEqual(len(self.a.store.pending(now+200)),2)

    async def test_scene_devices_use_real_handlers_and_return_their_receipts(self):
        self.a.store.set_setting("s","scene_away",["vacuum_all","lotok_clean"])
        self.svc.lotok=SimpleNamespace(clean=AsyncMock(return_value="Лоток подтвердил запуск"))
        reply=await self.a.handle("s","я ушел")
        self.assertIn("подтвердил",reply.text)
        self.assertEqual(self.svc.vacuum.execute.call_args.args[0].room,"все")

    async def test_basic_science_answers_are_verified_offline_without_model(self):
        for question,word in (("почему небо голубое","рассеивают"),("что такое фотосинтез","углекислый"),("почему наступает ночь","вращается")):
            self.assertIn(word,(await self.a.handle("s",question)).text)

    async def test_overdue_timer_preempts_long_announcement_without_losing_it(self):
        now=time.time()
        old=self.a.store.enqueue("s","Длинная сводка")
        self.a.delivery_inflight["s"]=(old,now+100)
        jid=self.a.store.add_job("s","timer","чай",now-11)
        self.a.store.update_job(jid,"s",status="ringing")
        token=self.a.store.enqueue("s","Таймер чай закончился",jid,now-11)
        session=SimpleNamespace(_voice={},_current=None,cancel_dialog=AsyncMock())
        self.svc.connections["s"]=[session]
        with patch("alice_server.station_cli.send_text",new_callable=AsyncMock,return_value=True) as send,patch("alice_server.station_cli.send",new_callable=AsyncMock,return_value=True):
            await self.a.tick()
            await asyncio.sleep(.01)
        self.assertEqual(send.call_args.args[0],MARKER+token)
        self.assertIsNotNone(self.a.store.delivery(old,"s"))
        self.assertNotIn(old,[r["token"] for r in self.a.store.pending(now+30)])

    async def test_scheduled_music_pause_needs_device_connection_and_real_player_state(self):
        self.svc.music=SimpleNamespace(player_states={"s":{"PlayerState":"Playing"}},pause_directives=AsyncMock(return_value=[{"name":"playback_pause"}]))
        self.assertIn("не подключена",await self.a.action("s","music_off"))
        async def acknowledged(directives):self.svc.music.player_states["s"]={"PlayerState":"Paused"}
        self.svc.connections["s"]=[SimpleNamespace(speak_directives=acknowledged)]
        self.assertEqual(await self.a.action("s","music_off"),"Музыка поставлена на паузу.")
