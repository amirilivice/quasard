"""Раунд 46: перестановка шагов сценария — клавиатура, скринридер, границы.

Синтетический сценарий из трёх разных шагов с задержкой; 390 и 320 px; перестановка
только с клавиатуры. Ноль записей и запусков до Save. Стенд как в test_panel_scenarios_ux:
in-process uvicorn, мок-адаптеры, без живых устройств и внешней сети.
"""
import hashlib
import tempfile
import threading
import time
import unittest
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

PHRASE = "выключи телевизор, поставь музыку на паузу через 10 минут, отправь пылесос на базу"


@unittest.skipUnless(HAVE_PW, "Playwright доступен только в тестовом venv")
class ScenarioReorderTests(unittest.TestCase):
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
            except BaseException as exc:  # noqa: BLE001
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
                import urllib.request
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

    def tearDown(self):
        self.assertEqual(self.calls, [], "маршрут не запускает адаптеры")
        self.calls.clear()

    # ------------------------------------------------------------ helpers

    def open_editor(self, width=390, height=844):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(ctx.close)
        writes = {"settings": 0, "run": 0}
        external = []

        def guard(route):
            if route.request.url.startswith(self.base):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()

        ctx.route("**/*", guard)
        page = ctx.new_page()

        def on_req(r):
            u = r.url.split("?")[0]
            if r.method == "POST" and u.endswith("/assistant/settings"):
                writes["settings"] += 1
            if r.method == "POST" and u.endswith("/assistant/scenario/run"):
                writes["run"] += 1

        page.on("request", on_req)
        page.goto(self.base + "/assistant")
        page.fill("input[aria-label='Логин']", "tester")
        page.fill("input[aria-label='Пароль']", "secret123")
        page.click("button[type='submit']")
        page.wait_for_selector("nav.tabbar", timeout=10000)
        page.click("nav.tabbar button:has-text('Ещё')")
        page.click(".menu-item:has-text('Сценарии')")
        page.wait_for_selector("text=Мои сценарии", timeout=10000)
        self.addCleanup(lambda: self.assertEqual(external, [], "панель не обращается к внешним сервисам"))
        return page, writes

    def parse_three(self, page):
        page.click("#scNew")
        page.fill("#scFreeText", PHRASE)
        page.click("#scParse")
        page.wait_for_selector(".step-delay input", timeout=10000)
        self.assertEqual(page.locator(".step-delay input").count(), 3, "три разных шага")

    @staticmethod
    def step_texts(page):
        return page.locator(".stacked .list-text").all_inner_texts()

    @staticmethod
    def preview_texts(page):
        return page.locator(".plan-preview ol li").all_inner_texts()

    @staticmethod
    def delays(page):
        loc = page.locator(".step-delay input")
        return [loc.nth(i).input_value() for i in range(loc.count())]

    @staticmethod
    def move_labels(page):
        return [b.get_attribute("aria-label")
                for b in page.locator("button[aria-label*='Шаг']").all()]

    @staticmethod
    def arrow(page, i, up=True):
        arrow = "↑" if up else "↓"
        return page.locator(".stacked").nth(i).locator(f"button:has-text('{arrow}')")

    @staticmethod
    def active_step(page):
        return page.evaluate(
            "() => { const el = document.activeElement;"
            " const li = el && el.closest ? el.closest('li') : null;"
            " return li ? li.textContent : (el ? el.getAttribute('aria-label') : ''); }")

    def stored(self, page):
        return page.request.get(self.base + "/assistant/data").json()["custom_scenarios"]

    def wait_stored(self, page, label, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = [s for s in self.stored(page) if s["label"] == label]
            if found:
                return found[0]
            time.sleep(0.2)
        self.fail(f"сценарий «{label}» не появился в хранилище")

    # ------------------------------------------------------------ tests

    def test_reorder_keyboard_390(self):
        page, writes = self.open_editor(390, 844)
        self.parse_three(page)
        labels = self.move_labels(page)
        self.assertEqual(len(set(labels)), len(labels), "aria-метки кнопок различимы")
        for name in ("телевизор", "музык", "пылесос"):
            self.assertTrue(any(name in l.lower() for l in labels),
                            f"aria-метка содержит имя шага «{name}»")
        self.assertTrue(self.arrow(page, 0, up=True).evaluate("e => e.disabled"),
                        "верхний шаг нельзя двигать выше")
        self.assertTrue(self.arrow(page, 2, up=False).evaluate("e => e.disabled"),
                        "нижний шаг нельзя двигать ниже")
        self.arrow(page, 1, up=True).focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(250)
        self.assertIn("музык", self.preview_texts(page)[0].lower(), "превью отражает новый порядок")
        self.assertEqual(self.delays(page), ["10", "0", "0"], "задержка следует за шагом")
        self.assertIn("музык", self.active_step(page).lower(), "фокус остаётся на перемещённом шаге")
        self.assertTrue(self.arrow(page, 0, up=True).evaluate("e => e.disabled"))
        self.assertEqual(writes["settings"], 0, "до Save ноль записей")
        self.assertEqual(writes["run"], 0, "до Save ноль запусков")

    def test_reorder_keyboard_320(self):
        page, writes = self.open_editor(320, 568)
        self.parse_three(page)
        overflow = page.evaluate(
            "() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})")
        self.assertLessEqual(overflow["sw"], overflow["cw"], "на 320px нет горизонтального переполнения")
        labels = self.move_labels(page)
        self.assertEqual(len(set(labels)), len(labels), "aria-метки различимы и на 320px")
        self.arrow(page, 1, up=True).focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(250)
        self.assertIn("музык", self.preview_texts(page)[0].lower())
        self.assertIn("музык", self.active_step(page).lower(), "фокус на перемещённом шаге")
        self.assertEqual(writes["settings"], 0)
        self.assertEqual(writes["run"], 0)

    def test_reorder_save_and_reopen(self):
        page, writes = self.open_editor()
        self.parse_three(page)
        self.arrow(page, 1, up=True).focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(250)
        page.fill("#scFreeLabel", "Три шага")
        page.click("#scSave")
        scen = self.wait_stored(page, "Три шага")
        self.assertEqual(scen["actions"], ["music_off", "tv_off", "vacuum_dock"], "порядок сохранён")
        self.assertEqual(scen["delays"], {"music_off": 600}, "задержка переехала вместе с шагом")
        self.assertEqual(writes["settings"], 1, "ровно одна запись — явное сохранение")
        self.assertEqual(writes["run"], 0)
        row = page.locator(".sc-item", has_text="Три шага")
        row.locator("button:has-text('Изменить')").click()
        page.wait_for_selector(".step-delay input", timeout=10000)
        self.assertIn("музык", self.step_texts(page)[0].lower(), "повторное открытие держит порядок")
        self.assertEqual(self.delays(page), ["10", "0", "0"])
        self.assertEqual(writes["settings"], 1, "открытие не пишет")

    def test_reorder_guard_and_copy(self):
        page, writes = self.open_editor()
        page.locator(".sc-item", has_text="Ушёл из дома").locator("button:has-text('Изменить')").click()
        page.wait_for_selector(".step-delay input", timeout=10000)
        self.arrow(page, 1, up=True).focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(250)
        page.click("button:has-text('Назад')")
        page.wait_for_selector("#guardStay", timeout=10000)
        self.assertEqual(writes["settings"], 0, "выход без сохранения не пишет")
        page.click("#guardStay")
        self.assertIn("музык", self.preview_texts(page)[0].lower(), "«Продолжить» держит новый порядок")
        page.click("#scCopy")
        self.assertEqual(page.locator("#scFreeLabel").input_value(), "Ушёл из дома копия")
        page.click("#scSave")
        copy = self.wait_stored(page, "Ушёл из дома копия")
        self.assertEqual(copy["actions"], ["music_off", "tv_off"], "копия несёт перестановку")
        self.assertEqual(copy["delays"], {"music_off": 900})
        original = next(s for s in self.stored(page) if s["label"] == "Ушёл из дома")
        self.assertEqual(original["actions"], ["tv_off", "music_off"], "оригинал не тронут")
        self.assertEqual(writes["settings"], 1)
        self.assertEqual(writes["run"], 0)


if __name__ == "__main__":
    unittest.main()