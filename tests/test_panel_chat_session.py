"""Browser request lifecycle against real assets and in-memory responses."""
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Playwright required")
class PanelChatSession(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = page = self.browser.new_page(viewport={"width": 390, "height": 844})
        self.addCleanup(page.close)
        page.set_default_timeout(4000)
        self.station = "online"
        self.today_ok = True
        self.agenda = []
        self.requests = []
        root = Path(__file__).resolve().parents[1] / "alice_server"

        def reply(route):
            path = route.request.url.split("?", 1)[0].split("/assistant/")[-1]
            if path == "":
                route.fulfill(path=root / "assistant_panel.html")
            elif path.startswith("static/"):
                route.fulfill(path=root / path)
            elif path == "today":
                route.fulfill(status=200 if self.today_ok else 503, json={"timeline": [], "station": self.station, "agenda": self.agenda})
            elif path == "ask":
                self.requests.append(route.request.post_data_json["text"])
                route.fulfill(json={"answer": "Свежий ответ"})
            else:
                route.fulfill(json={"history": [], "items": [], "jobs": [], "settings": {}})

        page.route("**/*", reply)
        page.goto("http://panel.local/assistant/")
        page.locator(".station-card").wait_for()

    def tab(self, label):
        self.page.get_by_role("button", name=label, exact=True).click()

    def test_station_updates_after_refresh_and_failure(self):
        page = self.page
        page.locator(".station-status", has_text="На связи").wait_for()
        self.station = "offline"
        self.tab("Обновить сводку")
        page.locator(".station-status", has_text="Нет связи с колонкой").wait_for()
        self.today_ok = False
        self.tab("Обновить сводку")
        page.locator(".station-status", has_text="Связь не проверена").wait_for()

    def test_week_navigation_refresh_and_error(self):
        page = self.page
        self.agenda = [{"weekday": "суббота", "short": "сб", "date": f"2026-12-{day}",
                        "label": f"{day} декабря", "events": []} for day in range(12, 19)]
        event = {"time": "09:30", "label": "Врач", "kind": "reminder"}
        self.agenda[1]["events"].append(event)
        self.tab("Обновить сводку")
        page.locator(".home-week summary").click()
        week = page.locator(".home-week")
        week.get_by_text("Врач").wait_for()
        self.assertEqual(week.locator("button").count(), 7)
        week.locator("button").nth(2).click()
        week.get_by_text("В расписании колонки на этот день пусто.").wait_for()
        self.agenda[2]["events"] = [dict(event, label="Купить корм")]
        self.tab("Обновить сводку")
        week.get_by_text("Купить корм").wait_for()
        self.assertNotIn("Врач", week.inner_text())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.today_ok = False
        self.tab("Обновить сводку")
        week.wait_for(state="detached")

    def test_cancel_after_navigation_and_ignore_late_result(self):
        self.tab("Чат")
        page = self.page
        page.evaluate("""() => {
            const original = window.fetch;
            window.fetch = (url, opts) => {
                if (!url.endsWith('/ask')) return original(url, opts);
                window.fetch = original;
                window.pendingSignal = opts.signal;
                return new Promise(resolve => {
                    window.lateReply = () => resolve(new Response(JSON.stringify({answer:'Устаревший ответ'})));
                });
            };
        }""")
        box = page.get_by_label("Вопрос или команда")
        box.fill("первая команда")
        box.press("Enter")
        page.locator(".chat-log [role=status]").wait_for()
        self.tab("Дом")
        self.tab("Чат")
        box.fill("второй вопрос")
        page.locator(".chat-input button").click()
        self.assertTrue(page.evaluate("() => window.pendingSignal.aborted"))
        page.get_by_text("Команда могла выполниться", exact=False).wait_for()
        self.assertEqual(box.input_value(), "второй вопрос")
        box.press("Enter")
        page.get_by_text("Свежий ответ", exact=True).wait_for()
        page.evaluate("async () => {window.lateReply(); await new Promise(requestAnimationFrame)}")
        self.assertEqual(page.get_by_text("Устаревший ответ").count(), 0)
        self.assertEqual(self.requests, ["второй вопрос"])
        self.assertEqual(page.locator(".chat-log [role=status]").count(), 0)
