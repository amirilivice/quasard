"""Раунд 31: веб-конструктор сценариев — сквозной UX-срез (Playwright).

Полный маршрут задачи на изолированном стенде с синтетическими данными: найти
выключение ТВ, добавить после музыки с задержкой 20 минут, сверить превью,
сохранить и открыть снова. Моки: адаптеры устройств (никаких живых устройств)
и сетевой фильтр (никаких внешних сервисов). Сервер — in-process uvicorn на
ephemeral-порту; Playwright только в тестовом venv, иначе набор пропускается.
"""
import hashlib
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:
    from playwright.sync_api import sync_playwright
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

import uvicorn
from fastapi import FastAPI

from alice_server.assistant import Assistant
from alice_server.assistant_panel import router
from alice_server.config import Config

BASE_TEXT = "поставь музыку на паузу, а выключи телевизор через 20 минут"


@unittest.skipUnless(HAVE_PW, "Playwright доступен только в тестовом venv раунда 31")
class PanelScenariosUxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.calls = []
        cfg = Config()
        cfg.server.data_dir = cls.tmp.name
        cfg.memory.enabled = False

        async def emby_execute(command, device=None):
            cls.calls.append("emby")
            return "ТВ"

        async def vacuum_execute(command):
            cls.calls.append("vacuum")
            return "Пылесос"

        async def lotok_clean():
            cls.calls.append("lotok")
            return "Лоток очищен."

        svc = SimpleNamespace(
            cfg=cfg, connections={},
            dialog=SimpleNamespace(reset=lambda d: None, stream=None),
            emby=SimpleNamespace(execute=emby_execute, session=AsyncMock(return_value={}),
                                 tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
            music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                                  start_wave=AsyncMock(), step=AsyncMock(return_value=object()),
                                  play_directives=AsyncMock(return_value=[{"name": "audio_play"}]),
                                  pause_directives=AsyncMock(return_value=[{"type": "pause"}])),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:9", execute=vacuum_execute),
            lotok=SimpleNamespace(clean=lotok_clean, _request=AsyncMock(return_value={"state": "ready"})),
        )
        cls.thread_error = None

        def run():
            # SQLite-соединение привязано к потоку: Assistant, сидинг и запросы — в одном потоке.
            try:
                a = Assistant(svc)
                cls.a = a
                salt = "ab" * 16
                digest = hashlib.pbkdf2_hmac("sha256", b"secret123", bytes.fromhex(salt), 200_000).hex()
                with a.store.db:
                    a.store.db.execute(
                        "INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                        ("tester", salt + "$" + digest, "admin", "", time.time()))
                a.store.set_setting("acc:tester", "custom_scenarios", [
                    {"label": "Вечер дома", "actions": ["tv_on", "music_on"]},
                    {"label": "Ушёл из дома", "actions": ["tv_off", "music_off"], "delays": {"music_off": 900}},
                ])
                app = FastAPI()
                app.include_router(router(a))
                cls.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
                cls.server.run()
            except BaseException as exc:  # noqa: BLE001 — проброс в главный поток
                cls.thread_error = exc

        cls.thread = threading.Thread(target=run, daemon=True)
        cls.thread.start()
        deadline = time.time() + 20
        while getattr(cls, "server", None) is None and not cls.thread_error and time.time() < deadline:
            time.sleep(0.1)
        if cls.thread_error:
            raise cls.thread_error
        while not getattr(cls.server, "servers", None) and not cls.thread_error and time.time() < deadline:
            time.sleep(0.1)
        if cls.thread_error:
            raise cls.thread_error
        cls.base = "http://127.0.0.1:%d" % cls.server.servers[0].sockets[0].getsockname()[1]
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base + "/assistant", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.should_exit = True
        cls.thread.join(timeout=10)
        cls.tmp.cleanup()

    def setUp(self):
        self.external = []
        self.run_requests = []
        self.context = self.browser.new_context(viewport={"width": 390, "height": 844})
        self.context.route("**/*", self._guard)
        self.page = self.context.new_page()
        # Запуск — это POST /assistant/scenario/run; GET /scenario/runs — чтение состояний, не запуск.
        self.page.on("request", lambda r: self.run_requests.append(r.url)
                     if r.method == "POST" and r.url.split("?")[0].endswith("/assistant/scenario/run") else None)
        self.page.goto(self.base + "/assistant")
        self.page.fill("input[aria-label='Логин']", "tester")
        self.page.fill("input[aria-label='Пароль']", "secret123")
        self.page.click("button[type='submit']")
        self.page.wait_for_selector("nav.tabbar", timeout=10000)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.external, [], "панель не обращается к внешним сервисам")
        self.assertEqual(self.calls, [], "маршрут не запускает сценарии и адаптеры")
        self.calls.clear()

    def _guard(self, route):
        if route.request.url.startswith(self.base):
            route.continue_()
        else:
            self.external.append(route.request.url)
            route.abort()

    def scenarios(self):
        self.page.click("nav.tabbar button:has-text('Ещё')")
        self.page.click(".menu-item:has-text('Сценарии')")
        self.page.wait_for_selector("text=Мои сценарии", timeout=10000)

    def parse_demo(self):
        self.page.click("#scNew")
        self.page.fill("#scFreeText", BASE_TEXT)
        self.page.click("#scParse")
        self.page.wait_for_selector(".step-delay input", timeout=10000)

    def catalog(self):
        return self.page.locator("#scManual .scenario-manual")

    def stored(self):
        return self.page.request.get(self.base + "/assistant/data").json()["custom_scenarios"]

    def wait_stored(self, label, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = [s for s in self.stored() if s["label"] == label]
            if found:
                return found[0]
            time.sleep(0.2)
        self.fail(f"сценарий «{label}» не появился в хранилище")

    def test_full_route_with_delay_and_reopen(self):
        self.scenarios()
        self.parse_demo()
        delays = self.page.locator(".step-delay input")
        self.assertEqual(delays.nth(0).input_value(), "0")
        self.assertEqual(delays.nth(1).input_value(), "20", "разбор переносит задержку 20 минут в поле шага")
        self.assertIn("через 20 мин", self.page.locator(".plan-preview").inner_text())
        self.page.fill("#scFreeLabel", "Вечер с кино")
        self.page.click("#scSave")
        self.wait_stored("Вечер с кино")
        row = self.page.locator(".sc-item", has_text="Вечер с кино")
        self.assertIn("через 20 мин", row.inner_text())
        row.locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.assertEqual(self.page.locator(".step-delay input").nth(1).input_value(), "20",
                         "открытый снова сценарий несёт свою задержку")
        self.page.click("#scSave")
        scen = self.wait_stored("Вечер с кино")
        self.assertEqual(scen["delays"], {"tv_off": 1200})
        self.assertEqual(self.run_requests, [], "сохранение и открытие не запускают сценарий")

    def test_keyboard_and_visible_focus(self):
        self.scenarios()
        self.parse_demo()
        delay = self.page.locator(".step-delay input").nth(1)
        delay.focus()
        self.page.keyboard.press("Control+a")
        self.page.keyboard.type("15")
        self.assertIn("через 15 мин", self.page.locator(".plan-preview").inner_text())
        self.page.keyboard.press("Tab")
        outline = self.page.evaluate(
            "() => getComputedStyle(document.activeElement).outlineWidth")
        self.assertNotEqual(outline, "0px", "фокус с клавиатуры видим")
        self.page.click("#scManual summary")
        checkbox = self.catalog().locator("input[type=checkbox]").first
        checkbox.focus()
        self.page.keyboard.press("Space")
        self.assertTrue(checkbox.is_checked())
        self.page.locator("#scFreeLabel").focus()
        self.page.keyboard.type("Только клавиатура")
        save = self.page.locator("#scSave")
        save.focus()
        self.page.keyboard.press("Enter")
        self.wait_stored("Только клавиатура")

    def test_search_filters_and_empty_state(self):
        self.scenarios()
        self.page.click("#scManual summary")
        search = self.page.locator("input[aria-label='Поиск по действиям']")
        search.fill("ТВ")
        labels = self.catalog().locator("label.check:visible")
        self.assertEqual(labels.count(), 2)
        self.assertIn("Выключить ТВ", labels.first.inner_text())
        search.fill("квантовая")
        self.assertIn("Ничего не найдено", self.catalog().inner_text())
        self.assertEqual(self.catalog().locator("label.check:visible").count(), 0)
        search.fill("лоток")
        self.assertEqual(self.catalog().locator("label.check:visible").count(), 1)
        search.fill("")
        self.assertEqual(self.catalog().locator("label.check:visible").count(), 8)

    def test_save_error_keeps_draft(self):
        self.scenarios()
        self.parse_demo()
        self.page.fill("#scFreeLabel", "Черновик")
        self.page.route("**/assistant/settings",
                        lambda route: route.fulfill(status=500, content_type="application/json",
                                                   body='{"detail":"сбой записи"}'))
        self.page.click("#scSave")
        self.page.wait_for_selector(".toast.err", timeout=10000)
        self.assertEqual(self.page.locator("#scFreeText").input_value(), BASE_TEXT)
        self.assertEqual(self.page.locator("#scFreeLabel").input_value(), "Черновик")
        self.assertEqual(self.page.locator(".step-delay input").count(), 2, "разбор не потерян")
        self.page.unroute("**/assistant/settings")
        self.page.click("#scSave")
        self.wait_stored("Черновик")
        self.assertEqual(self.run_requests, [])

    def test_copy_is_independent_draft_and_error_keeps_it(self):
        self.scenarios()
        row = self.page.locator(".sc-item", has_text="Ушёл из дома")
        row.locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.page.click("#scCopy")
        self.assertEqual(self.page.locator("#scFreeLabel").input_value(), "Ушёл из дома копия")
        self.assertEqual(self.stored()[1]["label"], "Ушёл из дома",
                         "источник не изменён до явного сохранения")
        self.page.route("**/assistant/settings",
                        lambda route: route.fulfill(status=500, content_type="application/json",
                                                   body='{"detail":"сбой записи"}'))
        self.page.click("#scSave")
        self.page.wait_for_selector(".toast.err", timeout=10000)
        self.assertEqual(self.page.locator("#scFreeLabel").input_value(), "Ушёл из дома копия")
        self.assertEqual(self.stored()[1]["delays"], {"music_off": 900},
                         "ошибка сохранения не тронула источник и не потеряла черновик")
        self.page.unroute("**/assistant/settings")
        self.page.click("#scSave")
        scen = self.wait_stored("Ушёл из дома копия")
        self.assertEqual(scen["actions"], ["tv_off", "music_off"])
        self.assertEqual(scen["delays"], {"music_off": 900})
        self.assertEqual(self.stored()[1]["label"], "Ушёл из дома")
        self.assertEqual(self.run_requests, [], "копирование и сохранение не запускают шаги")


    def test_switch_scenario_asks_before_losing_draft(self):
        self.scenarios()
        before = [s["label"] for s in self.stored()]
        rows = self.page.locator(".sc-item")
        rows.nth(0).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.page.fill("#scFreeLabel", "черновик")
        rows.nth(1).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector("#guardStay", timeout=10000)
        self.assertEqual(self.page.evaluate("() => document.activeElement.id"), "guardStay")
        self.assertEqual([s["label"] for s in self.stored()], before)
        self.page.click("#guardStay")
        self.assertEqual(self.page.locator("#scFreeLabel").input_value(), "черновик",
                         "«Продолжить» оставляет имя и шаги")
        rows = self.page.locator(".sc-item")
        rows.nth(1).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector("#guardStay", timeout=10000)
        self.page.click("#guardDrop")
        self.assertEqual(self.page.locator("#scFreeLabel").input_value(), "Ушёл из дома",
                         "«Выйти без сохранения» открывает выбранный сценарий")
        self.assertEqual([s["label"] for s in self.stored()], before)
        self.assertEqual(self.run_requests, [])

    def test_guard_dialog_keyboard_and_mobile_width(self):
        self.scenarios()
        rows = self.page.locator(".sc-item")
        rows.nth(0).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.page.fill("#scFreeLabel", "черновик")
        self.page.click("button:has-text('Назад')")
        self.page.wait_for_selector("#guardStay", timeout=10000)
        self.assertEqual(self.page.evaluate("() => document.activeElement.id"), "guardStay")
        self.page.keyboard.press("Tab")
        self.assertEqual(self.page.evaluate("() => document.activeElement.id"), "guardDrop")
        self.page.keyboard.press("Enter")
        self.page.wait_for_selector("nav.tabbar", timeout=10000)
        self.assertEqual(self.stored()[0]["label"], "Вечер дома")
        self.assertEqual(self.run_requests, [])

    def test_fresh_copy_draft_is_protected(self):
        self.scenarios()
        rows = self.page.locator(".sc-item")
        rows.nth(1).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.page.click("#scCopy")
        self.page.click("button:has-text('Назад')")
        self.page.wait_for_selector("#guardStay", timeout=10000)
        self.page.click("#guardStay")
        self.assertEqual(self.page.locator("#scFreeLabel").input_value(), "Ушёл из дома копия")

    def test_no_guard_after_successful_save(self):
        self.scenarios()
        rows = self.page.locator(".sc-item")
        rows.nth(0).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.page.fill("#scFreeLabel", "вечер дома")
        self.page.click("#scSave")
        self.wait_stored("вечер дома")
        self.page.click("button:has-text('Назад')")
        self.page.wait_for_selector("nav.tabbar", timeout=10000)
        self.assertEqual(self.page.locator("#guardStay").count(), 0, "после сохранения вопроса нет")

    def test_guard_kept_after_save_error(self):
        self.scenarios()
        before = [s["label"] for s in self.stored()]
        rows = self.page.locator(".sc-item")
        rows.nth(0).locator("button:has-text('Изменить')").click()
        self.page.wait_for_selector(".step-delay input", timeout=10000)
        self.page.fill("#scFreeLabel", "черновик ошибки")
        self.page.route("**/assistant/settings",
                        lambda route: route.fulfill(status=500, content_type="application/json",
                                                   body='{"detail":"сбой"}'))
        self.page.click("#scSave")
        self.page.wait_for_selector(".toast.err", timeout=10000)
        self.page.click("button:has-text('Назад')")
        self.page.wait_for_selector("#guardStay", timeout=10000)
        self.page.click("#guardDrop")
        self.page.wait_for_selector("nav.tabbar", timeout=10000)
        self.page.unroute("**/assistant/settings")
        self.assertEqual([s["label"] for s in self.stored()][:len(before)], before,
                         "ошибка сохранения ничего не записала")


if __name__ == "__main__":
    unittest.main()