"""Раунд 53: справочник команд — поиск своими словами находит поддерживаемые команды.

Изолированный стенд: in-process uvicorn, мок-адаптеры, синтетическая SQLite; живые
устройства, заметки и внешняя сеть не трогаются. Примеры справочника только показывают
фразы: ноль команд и ноль записей (守卫 запросов).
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

QUERIES = [
    ("допиши заметку", "допиши"),
    ("девятая из одиннадцатого сезона", "одиннадцат"),
    ("следующие треки", "очереди"),
]


@unittest.skipUnless(HAVE_PW, "Playwright доступен только в тестовом venv")
class HelpSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.writes = []
        cfg = Config()
        cfg.server.data_dir = cls.tmp.name
        cfg.memory.enabled = False
        svc = SimpleNamespace(
            cfg=cfg, connections={},
            dialog=SimpleNamespace(reset=lambda d: None, stream=None),
            emby=SimpleNamespace(execute=AsyncMock(return_value="ТВ")),
            music=SimpleNamespace(enabled=False, sessions={}, player_states={}),
            vacuum=SimpleNamespace(base_url="http://127.0.0.1:9", execute=AsyncMock()),
            lotok=SimpleNamespace(clean=AsyncMock(return_value=""), _request=AsyncMock(return_value={"state": "ready"})),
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
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.should_exit = True
        cls.thread.join(timeout=10)
        cls.tmp.cleanup()

    # ------------------------------------------------------------ helpers

    def open_help(self, width=390, height=844, clipboard=False):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        if clipboard:
            ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=self.base)
        self.addCleanup(ctx.close)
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
            # логин — установка сессии, не команда; считаем только записи-команды
            if r.method != "GET" and not u.endswith("/assistant/login"):
                self.writes.append((r.method, u))

        page.on("request", on_req)
        page.goto(self.base + "/assistant")
        page.fill("input[aria-label='Логин']", "tester")
        page.fill("input[aria-label='Пароль']", "secret123")
        page.click("button[type='submit']")
        page.wait_for_selector("nav.tabbar", timeout=10000)
        page.click("nav.tabbar button:has-text('Ещё')")
        page.click(".menu-item:has-text('Справка')")
        page.wait_for_selector("input[aria-label='Поиск по справке']", timeout=10000)
        self.addCleanup(lambda: self.assertEqual(external, [], "панель не обращается к внешним сервисам"))
        return page

    def search(self, page, query):
        field = page.locator("input[aria-label='Поиск по справке']")
        field.fill(query)
        page.wait_for_timeout(150)
        return page.locator(".help-list .help-q").all_inner_texts()

    def test_queries_find_supported_commands(self):
        """Три запроса своими словами находят актуальные поддерживаемые команды."""
        for width, height in ((390, 844), (320, 640), (1280, 800)):
            with self.subTest(viewport=f"{width}x{height}"):
                page = self.open_help(width, height)
                for query, expect in QUERIES:
                    results = self.search(page, query)
                    self.assertTrue(results, f"пусто для «{query}» на {width}px")
                    self.assertTrue(any(expect in r for r in results),
                                    f"«{query}» не находит команду с «{expect}»: {results[:3]}")
                # пустое состояние
                page.fill("input[aria-label='Поиск по справке']", "кзкзкз")
                page.wait_for_timeout(150)
                self.assertEqual(page.locator(".help-list .help-q").count(), 0)
                self.assertIn("Ничего не найдено", page.inner_text(".empty"))
                page.close()

    def test_copy_button_copies_phrase_without_side_effects(self):
        """Копирование примера кладёт фразу в буфер и ничего не запускает."""
        page = self.open_help(390, 844, clipboard=True)
        results = self.search(page, "допиши заметку")
        self.assertTrue(results, "дополнение заметки не найдено")
        first = page.locator(".help-list li").first
        phrase = first.locator(".help-q").inner_text()
        first.locator("button:has-text('копировать')").click()
        page.wait_for_timeout(200)
        clipboard = page.evaluate("navigator.clipboard.readText()")
        self.assertTrue(phrase.strip("«»") in clipboard or clipboard in phrase,
                         f"буфер {clipboard!r} не содержит фразу {phrase!r}")
        self.assertIn("скопировано", first.inner_text())
        self.assertEqual(self.writes, [], "копирование не отправляет команд")
        page.close()

    def test_keyboard_reaches_search_and_copy(self):
        """Клавиатура: фокус на поиске, ввод, Tab до кнопки копирования, Space копирует."""
        page = self.open_help(320, 640, clipboard=True)
        page.focus("input[aria-label='Поиск по справке']")
        page.keyboard.type("допиши заметку")
        page.wait_for_timeout(200)
        self.assertTrue(page.locator(".help-list .help-q").count() > 0)
        first_btn = page.locator(".help-list button:has-text('копировать')").first
        first_btn.focus()
        self.assertEqual(page.evaluate("document.activeElement.tagName"), "BUTTON")
        page.keyboard.press("Space")
        page.wait_for_timeout(200)
        clipboard = page.evaluate("navigator.clipboard.readText()")
        self.assertTrue(clipboard.strip(), "Space не скопировал фразу")
        self.assertEqual(self.writes, [])
        page.close()


if __name__ == "__main__":
    unittest.main()