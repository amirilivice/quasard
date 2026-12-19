"""Раунд 47: согласованность cache-bust HTML и версии asset; тёплый кэш.

Рассинхрон: GET /assistant должен ссылаться на panel_app.js?v=X, где X — PANEL_VERSION
из самого файла asset (единственный источник). Тёплый кэш: мини-стенд с продакшн-заголовками
(HTML no-store, JS max-age=600), обычный кэш браузера — при жёстко прописанном ?v= старая
вкладка после смены версии остаётся на старом JS; при производном ?v= обычный переход
получает новую версию без очистки кэша. Cookie-вход и localStorage-состояние переживают
переход в обоих случаях (ничего не сбрасывается дополнительно).
"""
import http.server
import re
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


def _mock_services(cls):
    cfg = Config()
    cfg.server.data_dir = cls.tmp.name
    cfg.memory.enabled = False

    async def noop(*args, **kwargs):
        cls.calls.append("noop")
        return "ok"

    return SimpleNamespace(
        cfg=cfg, connections={},
        dialog=SimpleNamespace(reset=lambda d: None, stream=None),
        emby=SimpleNamespace(execute=noop, session=AsyncMock(return_value={}),
                             tv=SimpleNamespace(ensure_emby=AsyncMock(), restart_emby=AsyncMock())),
        music=SimpleNamespace(enabled=True, sessions={}, player_states={},
                              start_wave=AsyncMock(), step=AsyncMock(return_value=object()),
                              play_directives=AsyncMock(return_value=[{"name": "audio_play"}]),
                              pause_directives=AsyncMock(return_value=[{"type": "pause"}])),
        vacuum=SimpleNamespace(base_url="http://127.0.0.1:9", execute=noop),
        lotok=SimpleNamespace(clean=noop, _request=AsyncMock(return_value={"state": "ready"})),
    )


class CacheBustConsistencyTests(unittest.TestCase):
    """Рассинхрон ?v= и PANEL_VERSION — ровно тот дефект, что поймал раунд 46."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.calls = []
        cls.thread_error = None

        def run():
            try:
                a = Assistant(_mock_services(cls))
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
        while not getattr(cls.server, "servers", None) and time.time() < deadline:
            time.sleep(0.1)
        cls.base = "http://127.0.0.1:%d" % cls.server.servers[0].sockets[0].getsockname()[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=10)
        cls.tmp.cleanup()

    def test_html_v_matches_asset_panel_version(self):
        with urllib.request.urlopen(self.base + "/assistant", timeout=5) as r:
            html = r.read().decode()
            self.assertIn("no-store", r.headers.get("Cache-Control", ""), "HTML не кэшируется")
        m = re.search(r"panel_app\.js\?v=([^\"']+)", html)
        self.assertIsNotNone(m, "HTML ссылается на panel_app.js с ?v=")
        with urllib.request.urlopen(self.base + "/assistant/static/panel_app.js", timeout=5) as r:
            js = r.read().decode()
            self.assertIn("max-age=600", r.headers.get("Cache-Control", ""), "asset кэшируется как в проде")
        v_asset = re.search(r'PANEL_VERSION = "([^"]+)"', js)
        self.assertIsNotNone(v_asset)
        self.assertEqual(m.group(1), v_asset.group(1),
                         "?v= в HTML должен равняться PANEL_VERSION из файла asset — иначе релиз не сбрасывает кэш")


class _MiniState:
    mode = "hard"
    js_version = "1.0"


class _MiniHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/page"):
            v = _MiniState.js_version if _MiniState.mode == "derive" else "1.0"
            body = ("<!doctype html><html><head><meta charset='utf-8'>"
                    f"<script src='/app.js?v={v}'></script></head><body>probe</body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
        elif self.path.startswith("/app.js"):
            body = f"window.PROBE = '{_MiniState.js_version}';".encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Cache-Control", "public, max-age=600, must-revalidate")
        else:
            self.send_error(404)
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(HAVE_PW, "Playwright доступен только в тестовом venv")
class WarmCacheReproductionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MiniHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.shutdown()
        cls.thread.join(timeout=5)

    def test_hardcoded_v_goes_stale_derived_v_stays_fresh(self):
        _MiniState.mode = "hard"
        _MiniState.js_version = "1.0"
        ctx = self.browser.new_context()
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        page.goto(self.base + "/page")
        self.assertEqual(page.evaluate("() => window.PROBE"), "1.0")
        page.evaluate("() => { document.cookie = 'session=abc';"
                      " localStorage.setItem('draft', 'черновик'); }")
        # «Релиз»: новый JS, но HTML по-прежнему жёстко прописывает ?v=1.0
        _MiniState.js_version = "2.0"
        page.goto(self.base + "/page")
        self.assertEqual(page.evaluate("() => window.PROBE"), "1.0",
                         "жёсткий ?v=: тёплый кэш держит старый JS — дефект воспроизведён")
        self.assertEqual(page.evaluate("() => document.cookie"), "session=abc", "вход переживает переход")
        self.assertEqual(page.evaluate("() => localStorage.getItem('draft')"), "черновик")
        # Производный ?v=: обычный переход получает новую версию без очистки кэша
        _MiniState.mode = "derive"
        page.goto(self.base + "/page")
        self.assertEqual(page.evaluate("() => window.PROBE"), "2.0", "производный ?v=: кэш сбрасывается сам")
        self.assertEqual(page.evaluate("() => document.cookie"), "session=abc", "вход не сбрасывается")
        self.assertEqual(page.evaluate("() => localStorage.getItem('draft')"), "черновик", "состояние не сбрасывается")


if __name__ == "__main__":
    unittest.main()