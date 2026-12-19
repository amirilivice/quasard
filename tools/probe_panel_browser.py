#!/usr/bin/env python3
"""Настоящий браузер против живой панели (headless Chromium, серверный Playwright).

Сам создаёт одноразовый не-админ аккаунт (случайный пароль только в памяти
процесса), логинится в http://127.0.0.1:9080/assistant/, доходит Дом -> Чат,
собирает page/console ошибки, по запросу делает скриншот и очищает
сессии и записи одноразовой учётки. Общие настройки дома не перезаписываются.

Запуск только вручную из корня репо:
  KOLONKA_LIVE_E2E=1 .venv/bin/python tools/probe_panel_browser.py [скриншот-путь]
Без env-флага отказывается (rc=2): инструмент трогает прод-БД.
Критерий чистоты: 0 page errors; одна консольная ошибка 401 до логина -
ожидаемая проверка сессии, не отказ.
"""
from contextlib import closing
from panel_probe_account import probe_account
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "assistant.sqlite3"
BASE = "http://127.0.0.1:9080"
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + ((" :: " + detail) if detail else ""))


def main():
    if os.environ.get("KOLONKA_LIVE_E2E") != "1":
        print("REFUSED: manual gated probe (creates+removes a throwaway account on prod DB).")
        print("Run from repo root: KOLONKA_LIVE_E2E=1 .venv/bin/python tools/probe_panel_browser.py [--mobile] [screenshot_path]")
        return 2
    mobile = "--mobile" in sys.argv[1:]
    shot_path = None
    for arg in sys.argv[1:]:
        if arg != "--mobile":
            shot_path = arg
    try:
        with closing(sqlite3.connect(DB, timeout=10)) as con, probe_account(con) as credentials:
            check("probe account created", True)
            browse(*credentials, mobile, shot_path)
        check("probe account and session removed", True)
    except Exception as exc:
        check("probe account or cleanup", False, type(exc).__name__)
    print("RESULT " + ("ALL_PASS" if results and all(results) else "HAS_FAILURES") + " checks=" + str(len(results)))
    return 0 if results and all(results) else 1


def browse(username, password, mobile, shot_path):
    try:
        from playwright.sync_api import sync_playwright

        console_errors = []
        page_errors = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            ctx_kwargs = ({"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}
                          if mobile else {"viewport": {"width": 1280, "height": 800}})
            page = browser.new_context(**ctx_kwargs).new_page()
            page.on("console", lambda m: console_errors.append(m.text[:200]) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)[:200]))
            page.goto(BASE + "/assistant/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector('input[aria-label="Логин"]', timeout=15000)
            check("login form shown", True)
            page.fill('input[aria-label="Логин"]', username)
            page.fill('input[aria-label="Пароль"]', password)
            page.get_by_role("button", name="Войти").click()
            page.wait_for_selector("text=Спросить колонку", timeout=15000)
            check("home screen after login", True)
            page.wait_for_selector('.station-status[data-state="online"]', timeout=20000)
            check("home shows connected station", True)
            if mobile:
                overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                check("mobile no horizontal overflow", overflow <= 1, "overflow_px=" + str(overflow))
            if shot_path:
                page.screenshot(path=shot_path)
                print("  screenshot:", shot_path)
            # Synthetic diagnostics only. No calls to the devices for a timing display test.
            sample = {"backend": "gigaam", "recognized": True, "prepared": True,
                      "ms": 0, "reply_ms": 1250, "quiet_ms": 992, "full_clip": True}
            recent = {"count": 20, "within_2s": 17, "median_ms": 1125, "max_ms": 3201,
                      "with_pause": {"count": 18, "within_2s": 8, "median_ms": 2117}}
            page.route("**/assistant/diag", lambda route: route.fulfill(
                json={"services": {}, "station": "online", "asr": {"local_ready": True, "last": sample, "recent": recent},
                      "local_llm": {"last_answer": {"source": "DeepSeek Flash", "ms": 831}}}), times=1)
            page.locator(".station-card").click()
            page.get_by_role("button", name="Проверить состояние", exact=True).click()
            page.get_by_text("около 2242 мс", exact=False).wait_for(timeout=5000)
            readings = page.locator(".device-readings").inner_text()
            check("actual model and first phrase timing shown", "DeepSeek Flash" in readings and "831 мс" in readings)
            check("voice timing includes end pause separately", "1250 мс" in readings and "начато в паузе по полной записи" in readings)
            check("recent voice timing separates known pauses", all(value in readings for value in
                  ("17 из 20", "1125 мс", "3201 мс", "8 из 18", "2117 мс")))
            if mobile:
                overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                check("mobile timing fits", overflow <= 1, "overflow_px=" + str(overflow))
            page.get_by_role("button", name="Дом", exact=True).click()
            page.get_by_role("button", name="Чат", exact=True).click()
            page.wait_for_selector('input[aria-label="Вопрос или команда"]', timeout=15000)
            check("chat input after navigating to Chat", True)
            # This fake request never reaches the household, even on a failed assertion.
            page.evaluate("""() => {
                const original = window.fetch;
                window.fetch = (url, opts) => {
                    if (!url.endsWith('/assistant/ask')) return original(url, opts);
                    window.fetch = original;
                    window.probeSignal = opts.signal;
                    return new Promise((resolve, reject) => opts.signal.addEventListener(
                        'abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true}));
                };
            }""")
            box = page.locator('input[aria-label="Вопрос или команда"]')
            box.fill("тест отмены")
            box.press("Enter")
            page.wait_for_selector(".chat-log [role=status] span", timeout=8000)
            check("chat elapsed shown while pending", True)
            page.get_by_role("button", name="Дом", exact=True).click()
            page.get_by_role("button", name="Чат", exact=True).click()
            page.get_by_role("button", name="Не ждать", exact=True).click()
            page.locator(".bubble.notice", has_text="Команда могла выполниться").wait_for(timeout=4000)
            check("chat request aborted after navigation", page.evaluate("() => window.probeSignal.aborted"))
            answers = page.locator(".bubble.assistant:not(.muted) .bubble-text")
            count = answers.count()
            box.fill("привет как дела")
            started = time.monotonic()
            box.press("Enter")
            answers.nth(count).wait_for(timeout=75000)
            answer = answers.nth(count).inner_text().strip()
            check("chat new answer in UI", bool(answer) and "Модель сейчас молчит" not in answer
                  and "Сейчас не получилось ответить" not in answer and answer != "Ответ пуст.",
                  "dt=%.1fs" % (time.monotonic() - started))
            if shot_path:
                page.screenshot(path=shot_path + ".chat.png")
            if not mobile:
                _tour = (("Записи", "Записи"), ("Таймеры", "Таймеры и напоминания"),
                         ("Сценарии", "Сценарии"), ("Устройства", "Состояние"))
                for screen_name, marker in _tour:
                    page.get_by_role("button", name=screen_name, exact=True).click()
                    page.wait_for_timeout(800)
                    heads = page.evaluate("() => Array.from(document.querySelectorAll('h1,h2,h3')).map(e => e.innerText)")
                    check("screen " + screen_name, any(marker in h for h in heads), "heads=" + ",".join(heads)[:80])
            if not mobile:
                page.locator('button.tab[data-tab="scenarios"]').click()
                page.wait_for_timeout(1000)
                page.locator("button", has_text="Новый сценарий").first.click()
                page.wait_for_timeout(1000)
                page.locator("#scFreeText").fill("probe draft r48 выключи телевизор")
                page.get_by_role("button", name="Разобрать", exact=True).click()
                page.wait_for_timeout(2000)
                page.get_by_role("button", name="Дом", exact=True).click()
                page.wait_for_selector("dialog.guard-overlay", timeout=10000)
                _dlg_text = page.evaluate("() => document.querySelector('dialog.guard-overlay')?.innerText || ''")
                check("draft guard dialog on leaving editor", "Несохранённые изменения" in _dlg_text)
                if shot_path:
                    page.screenshot(path=shot_path + ".guard.png")
                page.get_by_role("button", name="Продолжить редактирование", exact=True).click()
                page.wait_for_timeout(800)
                _still = page.evaluate("() => document.body.innerText.includes('Выключить телевизор')")
                check("continue editing keeps draft step", bool(_still))
            if mobile:
                page.get_by_role("button", name="Ещё", exact=True).click()
                page.wait_for_timeout(900)
                page.get_by_role("button", name="Сценарии", exact=True).click()
                page.wait_for_timeout(1200)
                page.locator("button", has_text="Новый сценарий").first.click()
                page.wait_for_timeout(1000)
                page.locator("#scFreeText").fill("probe draft r49 выключи телевизор")
                page.get_by_role("button", name="Разобрать", exact=True).click()
                page.wait_for_timeout(2000)
                page.get_by_role("button", name="Дом", exact=True).click()
                page.wait_for_selector("dialog.guard-overlay", timeout=10000)
                _dlg_text = page.evaluate("() => document.querySelector('dialog.guard-overlay')?.innerText || ''")
                check("mobile draft guard dialog", "Несохранённые изменения" in _dlg_text)
                page.get_by_role("button", name="Продолжить редактирование", exact=True).click()
                page.wait_for_timeout(800)
                _still = page.evaluate("() => document.body.innerText.includes('Выключить телевизор')")
                check("mobile continue editing keeps draft step", bool(_still))
                page.get_by_role("button", name="Дом", exact=True).click()
                page.wait_for_selector("dialog.guard-overlay", timeout=10000)
                page.get_by_role("button", name="Выйти без сохранения", exact=True).click()
                page.wait_for_selector("text=Спросить колонку", timeout=10000)
                check("mobile discard exits editor to home", True)
                for _tab, _marker in (("Записи", "Записи"), ("Таймеры", "Таймеры и напоминания")):
                    page.get_by_role("button", name=_tab, exact=True).click()
                    page.wait_for_timeout(900)
                    _heads = page.evaluate("() => Array.from(document.querySelectorAll('h1,h2,h3')).map(e => e.innerText)")
                    check("mobile screen " + _tab, any(_marker in h for h in _heads), "heads=" + ",".join(_heads)[:80])
                page.get_by_role("button", name="Ещё", exact=True).click()
                page.wait_for_timeout(900)
                page.get_by_role("button", name="Сценарии", exact=True).click()
                page.wait_for_timeout(1200)
                _heads = page.evaluate("() => Array.from(document.querySelectorAll('h1,h2,h3')).map(e => e.innerText)")
                check("mobile screen Сценарии", any("Сценарии" in h for h in _heads), "heads=" + ",".join(_heads)[:80])
                try:
                    page.get_by_role("button", name="Назад").click()
                    page.wait_for_timeout(800)
                    page.get_by_role("button", name="Ещё", exact=True).click()
                    page.wait_for_timeout(800)
                    page.get_by_role("button", name="Состояние сервера", exact=True).click()
                    page.wait_for_timeout(1200)
                    _heads = page.evaluate("() => Array.from(document.querySelectorAll('h1,h2,h3')).map(e => e.innerText)")
                    check("mobile screen Устройства", any("Состояние" in h for h in _heads), "heads=" + ",".join(_heads)[:80])
                except Exception as e:
                    check("mobile screen Устройства", False, type(e).__name__)
                try:
                    page.get_by_role("button", name="Назад").click()
                    page.wait_for_timeout(800)
                    page.get_by_role("button", name="Ещё", exact=True).click()
                    page.wait_for_timeout(800)
                    _bg0 = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
                    page.get_by_role("button", name="Тёмная тема", exact=True).click()
                    page.wait_for_timeout(800)
                    _bg1 = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
                    check("mobile theme toggle", _bg0 != _bg1, _bg0 + " to " + _bg1)
                    page.get_by_role("button", name="Справка", exact=True).click()
                    page.wait_for_timeout(1200)
                    _heads = page.evaluate("() => Array.from(document.querySelectorAll('h1,h2,h3')).map(e => e.innerText)")
                    check("mobile screen Справка", any("Справка" in h for h in _heads), "heads=" + ",".join(_heads)[:80])
                except Exception as e:
                    check("mobile theme+help", False, type(e).__name__)
            browser.close()
        check("no page errors", not page_errors,
              "console_errors=" + str(len(console_errors)) + " (pre-login 401 expected)")
    except Exception as e:
        check("browser flow", False, type(e).__name__)


if __name__ == "__main__":
    sys.exit(main())
