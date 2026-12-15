#!/usr/bin/env python3
"""Настоящий браузер против живой панели (headless Chromium, серверный Playwright).

Сам создаёт одноразовый не-админ аккаунт (случайный пароль только в памяти
процесса), логинится в http://127.0.0.1:9080/assistant/, доходит Дом -> Чат,
собирает page/console ошибки, делает скриншот и в finally полностью вычищает:
сессии, device-строки по всем таблицам, settings по снапшоту, аккаунт.

Запуск только вручную из корня репо:
  KOLONKA_LIVE_E2E=1 .venv/bin/python tools/probe_panel_browser.py [скриншот-путь]
Без env-флага отказывается (rc=2): инструмент трогает прод-БД.
Критерий чистоты: 0 page errors; одна консольная ошибка 401 до логина -
ожидаемая проверка сессии, не отказ.
"""
import hashlib
import json
import os
import secrets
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


def cleanup(con, username, device, snapshot):
    tokens = [r[0] for r in con.execute(
        "SELECT name FROM settings WHERE device='panel' AND value=?", (device,))]
    with con:
        for tok in tokens:
            con.execute("DELETE FROM panel_sessions WHERE token=?", (tok,))
        con.execute(
            "DELETE FROM plan_steps WHERE plan_id IN (SELECT id FROM plans WHERE device=?)",
            (device,),
        )
        for table in ("context", "events", "history", "items", "jobs", "memory",
                      "outbox", "pet_log", "plans"):
            con.execute("DELETE FROM " + table + " WHERE device=?", (device,))
        con.execute("DELETE FROM settings WHERE device=?", (device,))
        con.execute("DELETE FROM settings WHERE device='panel' AND value=?", (device,))
        for d, n, v in snapshot:
            con.execute("INSERT OR REPLACE INTO settings (device, name, value) VALUES (?,?,?)", (d, n, v))
        con.execute("DELETE FROM accounts WHERE username=?", (username,))


def main():
    if os.environ.get("KOLONKA_LIVE_E2E") != "1":
        print("REFUSED: manual gated probe (creates+removes a throwaway account on prod DB).")
        print("Run from repo root: KOLONKA_LIVE_E2E=1 .venv/bin/python tools/probe_panel_browser.py [--mobile] [screenshot_path]")
        return 2
    mobile = "--mobile" in sys.argv[1:]
    shot_path = "/tmp/panel_live_probe.png"
    for arg in sys.argv[1:]:
        if arg != "--mobile":
            shot_path = arg
    username = "probe_br_" + secrets.token_hex(3)
    password = secrets.token_urlsafe(18)
    device = "acc:" + username
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()

    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    snapshot = [[r["device"], r["name"], r["value"]] for r in
                con.execute("SELECT device, name, value FROM settings").fetchall()]
    accounts_before = con.execute("SELECT count(*) FROM accounts").fetchone()[0]
    try:
        with con:
            con.execute(
                "INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                (username, salt + "$" + digest, "user", "", time.time()),
            )
        check("probe account created", True, "accounts=" + str(accounts_before + 1))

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
            if mobile:
                overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                check("mobile no horizontal overflow", overflow <= 1, "overflow_px=" + str(overflow))
            page.screenshot(path=shot_path)
            print("  screenshot:", shot_path)
            page.get_by_role("button", name="Чат", exact=True).click()
            page.wait_for_selector('input[aria-label="Вопрос или команда"]', timeout=15000)
            check("chat input after navigating to Chat", True)
            _box = page.locator('input[aria-label="Вопрос или команда"]')
            _box.fill("привет как дела")
            _t_send = time.time()
            _box.press("Enter")
            _answered = False
            _degraded = False
            while time.time() - _t_send < 75:
                _msgs = page.evaluate("() => Array.from(document.querySelectorAll('.bubble.assistant')).filter(e => !e.classList.contains('muted')).map(e => e.innerText).filter(Boolean)")
                _joined = " ".join(_msgs)
                if "Модель сейчас молчит" in _joined:
                    _degraded = True
                    break
                if _joined.strip():
                    _answered = True
                    break
                page.wait_for_timeout(1000)
            check("chat send answered in UI", _answered and not _degraded,
                  "dt=%.1fs" % (time.time() - _t_send) + (" degraded" if _degraded else ""))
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
    finally:
        try:
            cleanup(con, username, device, snapshot)
            left = con.execute("SELECT count(*) FROM accounts WHERE username=?", (username,)).fetchone()[0]
            total = con.execute("SELECT count(*) FROM accounts").fetchone()[0]
            left_rows = 0
            for table in ("context", "events", "history", "items", "jobs", "memory",
                          "outbox", "pet_log", "plans"):
                left_rows += con.execute(
                    "SELECT count(*) FROM " + table + " WHERE device=?", (device,)).fetchone()[0]
            check("probe account removed", left == 0)
            check("no probe rows left", left_rows == 0, "rows=" + str(left_rows))
            check("accounts count restored", total == accounts_before,
                  "before=" + str(accounts_before) + " after=" + str(total))
        except Exception as e:
            check("cleanup", False, type(e).__name__)
        con.close()

    print("RESULT " + ("ALL_PASS" if results and all(results) else "HAS_FAILURES")
          + " checks=" + str(len(results)))
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
