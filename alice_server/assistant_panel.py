"""Панель телефона. Вход по логину и паролю; данные только после входа."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import smtplib
from datetime import datetime
from email.message import EmailMessage
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from . import agenda, assistant_calendar, command_plan, intents, maintenance, phrases, voice_intent, webtools
from .scenario_parse import parse as parse_scenario

_URL_RE = re.compile(r"https?://\S+")
SCENE_ACTIONS = ("tv_off", "tv_on", "music_off", "music_on", "vacuum_all", "vacuum_mop_all", "vacuum_dock",
                 "lotok_clean", "lotok_flatten")
_SECRET_RE = re.compile(r"\b[A-Za-z0-9_\-]{24,}\b")
_PANEL_VERSION_RE = re.compile(r'PANEL_VERSION = "([^"]+)"')
_NOTE_REVISION_RE = re.compile(r"[0-9a-f]{64}")
_ITEM_UNDO_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_ITEM_UNDO_TTL = 90



def _note_revision(title, value):
    """Stable revision for both note fields, including notes edited by voice."""
    payload = json.dumps([title, value], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cache_bust(html: str) -> str:
    """?v= для panel_app.js берём из самого asset: релиз меняет URL, тёплый кэш не стареет."""
    try:
        asset = Path(__file__).with_name("static") / "panel_app.js"
        version = _PANEL_VERSION_RE.search(asset.read_text()).group(1)
    except (OSError, AttributeError):
        return html
    return re.sub(r"(panel_app\.js\?v=)[^\"']*", lambda m: m.group(1) + version, html)

_TODAY_CACHE: dict[str, tuple[float, dict]] = {}
_TODAY_TTL = 60.0


def preserve_scenario_delays(old_list, clean_list):
    """Клиенты пересобирают сценарии без неизвестных полей — задержки сохраняем по названию.
    Явно переданные задержки (поле delays от нового клиента) не переносим и не трогаем.
    Старый клиент переименовал сценарий (имя исчезло, шаги те же) — задержку переносим;
    при нескольких одинаковых совпадениях — ValueError: явный отказ без записи."""
    old = {str(s.get("label", "")).lower(): s for s in (old_list or []) if isinstance(s, dict)}
    for scen in clean_list:
        if not isinstance(scen, dict) or isinstance(scen.get("delays"), dict):
            continue
        prev = old.get(str(scen.get("label", "")).lower())
        if not isinstance(prev, dict) or not isinstance(prev.get("delays"), dict):
            continue
        actions = scen.get("actions") or []
        kept = {a: sec for a, sec in prev["delays"].items()
                if a in actions and isinstance(sec, (int, float)) and not isinstance(sec, bool) and sec > 0}
        if kept:
            scen["delays"] = kept
    incoming = {str(s.get("label", "")).lower() for s in clean_list if isinstance(s, dict)}
    renamed = [s for label, s in old.items()
               if label not in incoming and isinstance(s.get("delays"), dict) and s.get("delays")]
    if not renamed:
        return clean_list
    candidates = [s for s in clean_list
                  if isinstance(s, dict) and not isinstance(s.get("delays"), dict)
                  and str(s.get("label", "")).lower() not in old]
    pairs = [(r, m) for r in renamed for m in candidates
             if sorted(r.get("actions") or []) == sorted(m.get("actions") or [])]
    per_old: dict[int, int] = {}
    per_new: dict[int, int] = {}
    for r, m in pairs:
        per_old[id(r)] = per_old.get(id(r), 0) + 1
        per_new[id(m)] = per_new.get(id(m), 0) + 1
    if max(per_old.values(), default=0) > 1 or max(per_new.values(), default=0) > 1:
        raise ValueError("Переименование сценария с задержкой неоднозначно для старого клиента — измените его в веб-панели")
    for r, m in pairs:
        actions = m.get("actions") or []
        m["delays"] = {a: sec for a, sec in r["delays"].items()
                       if a in actions and isinstance(sec, (int, float)) and not isinstance(sec, bool) and sec > 0}
    return clean_list


async def _today_payload(assistant, device: str) -> dict:
    """Карточка «Сегодня»: расписание заданий, счётчики записей, погода и календарь.

    Внешние источники (погода, ICS) деградируют молча: карточка остаётся полезной без них.
    """
    # Cache only external sources. A login or a station can change lists at any time.
    calendar = None
    ics = assistant.store.setting(device, "calendar_ics", "")
    if ics:
        line = await assistant_calendar.today_events(ics, assistant.tz)
        if line.startswith("Календарь на сегодня:"):
            calendar = line
    lotok = getattr(assistant.svc, "lotok", None)
    upkeep = maintenance.short_line(await maintenance.read(lotok)) if lotok is not None else ""
    return {"weather": await webtools.current_brief(),
            "calendar": calendar,
            "maintenance": upkeep or None,
            "timezone": assistant.tz}


def _station_status(assistant, device):
    """Report one live household connection without exposing station IDs."""
    connections = getattr(assistant.svc, "connections", {})
    active = {key: len(sessions) for key, sessions in connections.items() if sessions}
    if not active:
        return "offline"
    station, shared = assistant.store.household(device)
    if not shared or active != {station: 1}:
        return "ambiguous"
    return "online"


def _today_local(assistant, device):
    jobs = assistant.store.jobs(device, statuses=("active", "paused", "ringing", "notifying"))
    timeline = sorted(({"kind": j["kind"], "label": j["label"], "due": j["due"], "status": j["status"]}
                       for j in jobs), key=lambda t: t["due"])[:6]
    steps = 0
    plans = assistant.store.plans(device, statuses=("planned", "running"))
    for plan in plans:
        steps += sum(1 for s in assistant.store.steps(plan["id"]) if s["status"] in ("pending", "waiting"))
    week = agenda.project(jobs, plans, datetime.now(ZoneInfo(assistant.tz)), agenda.WEEK, assistant.tz)
    return {"timeline": timeline, "agenda": week, "station": _station_status(assistant, device),
            "todos": len(assistant.store.items(device, "todo")),
            "shopping": len(assistant.store.items(device, "shopping")),
            "steps": steps}


def _plural(n, one, few, many):
    if 11 <= n % 100 <= 14:
        return many
    return {1: one, 2: few, 3: few, 4: few}.get(n % 10, many)


def _scrub(text: str) -> str:
    """Прятать ссылки и длинные токены в диагностических строках."""
    return _SECRET_RE.sub("[скрыто]", _URL_RE.sub("[ссылка]", str(text)))[:400]


async def _capture(*args: str) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        return out.decode(errors="replace")
    except Exception:  # noqa: BLE001
        return ""


async def _services() -> dict:
    listing = await _capture("systemctl", "list-units", "--type=service", "--all",
                             "--no-legend", "kolonka-*")
    result = {}
    for line in listing.splitlines():
        fields = line.lstrip("● ").split()
        if len(fields) < 3 or not fields[0].startswith("kolonka-") or not fields[0].endswith(".service"):
            continue
        name, _, state = fields[:3]
        # The scheduled guard exits after each successful run.
        if name == "kolonka-liveness.service" and state in ("inactive", "activating"):
            continue
        result[name] = state
    return result


async def _recent_errors() -> list:
    args = ["journalctl", "--since", "-24 hours", "-p", "err", "--no-pager", "-n", "20",
            "-u", "kolonka-bridge", "-u", "kolonka-wake", "-u", "kolonka-tts"]
    listing = await _capture(*args)
    return [_scrub(line.strip()) for line in listing.splitlines() if line.strip() and line.strip() != "-- No entries --"]


log = logging.getLogger(__name__)

MAIL_FROM = "no-reply@ssh24.ru"
SMTP_HOST = "127.0.0.1"
SMTP_PORT = 25
# Соль для фиктивного хэша при неизвестном логине: время ответа не выдаёт существующие учётки.
DECOY_SALT = "ab" * 16


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def _send_mail(to: str, subject: str, body: str) -> bool:
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as smtp:
            smtp.send_message(msg)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Почта не ушла: %s", to)
        return False


_RECOVER_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Новый пароль — Колонка</title>
<style>
body{margin:0;background:#efece6;color:#191714;font:16px/1.45 system-ui,sans-serif;
 display:flex;align-items:center;justify-content:center;min-height:100vh;padding:16px}
.card{background:#f7f5f0;border:1px solid #d8d3c9;border-radius:14px;padding:28px;max-width:420px;width:100%}
h1{font-size:20px;margin:0 0 8px}p{color:#57534b;margin:8px 0}
input{width:100%;box-sizing:border-box;padding:10px 12px;margin:10px 0;border:1px solid #d8d3c9;
 border-radius:8px;font:inherit;background:#fff;color:#191714}
button{width:100%;padding:11px;border:0;border-radius:8px;background:#191714;color:#efece6;font:inherit;cursor:pointer}
.err{color:#a03b3b}
</style></head><body><div class="card">
<h1>Новый пароль</h1>
__BODY__
</div></body></html>"""

_RECOVER_OK = """<p>Ссылка действительна. Задай новый пароль.</p>
<input id="p1" type="password" placeholder="Новый пароль">
<button onclick="reset()">Сохранить пароль</button>
<p id="msg" class="err"></p>
<script>
async function reset() {
  const r = await fetch(location.pathname, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({password: document.getElementById("p1").value})});
  const d = await r.json();
  document.getElementById("msg").textContent = r.ok ? "" : (d.detail || "Ошибка");
  if (r.ok) { document.getElementById("msg").textContent = ""; document.querySelector(".card").innerHTML =
    "<h1>Готово</h1><p>Пароль изменён. Входи по новому паролю.</p>"; }
}
</script>"""

_RECOVER_BAD = """<p class="err">Ссылка истекла или неверна. Запроси новую на странице входа.</p>"""


def _recover_html(token: str, valid: bool) -> str:
    return _RECOVER_PAGE.replace("__BODY__", _RECOVER_OK if valid else _RECOVER_BAD)


def _ensure_admin(assistant) -> None:
    """Первый пуск заводит админа; пароль живёт в файле рядом с базой, не в журнале."""
    store = getattr(assistant, "store", None)
    if store is None:  # тесты собирают фейкового ассистента без базы
        return
    if store.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]:
        return
    path = Path(assistant.store.path).parent / "admin_password.txt"
    if path.exists():
        password = path.read_text().strip()
    else:
        password = secrets.token_urlsafe(18)
        path.write_text(password + "\n")
        path.chmod(0o600)
    salt = secrets.token_hex(16)
    store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                     ("admin", salt + "$" + _hash(password, salt), "admin", "", time.time()))


def _station_queue(assistant, device):
    """Read the same live session as the voice command. Never predict a queue."""
    station, shared = assistant.store.household(device)
    sessions = assistant.svc.connections.get(station, ()) if shared else ()
    if len(sessions) != 1:
        return "Не удалось определить активную колонку. Очередь сейчас недоступна."
    session = next(iter(sessions))
    if not getattr(getattr(session.svc, "music", None), "enabled", False):
        return "Музыка сейчас недоступна."
    return session._queue_preview()


def router(assistant):
    api = APIRouter(prefix="/assistant")
    attempts = {}
    # Short-lived, one-use acknowledgment. No completed item is added or
    # exposed by /data, and a service restart safely invalidates receipts.
    item_undo: dict[tuple[str, int], tuple[str, bytes, float, float]] = {}
    _ensure_admin(assistant)

    def role_of(device):
        if not device.startswith("acc:"):
            return None
        row = assistant.store.db.execute("SELECT role FROM accounts WHERE username=?", (device[4:],)).fetchone()
        return row["role"] if row else None

    def identity(request):
        token = request.cookies.get("assistant_session", "")
        # Пустой токен не должен совпадать со случайной строкой в БД: сразу 401.
        if not token:
            raise HTTPException(401, "Нужен логин и пароль.")
        row = assistant.store.db.execute("SELECT expires FROM panel_sessions WHERE token=?", (token,)).fetchone()
        if not row or row[0] < time.time():
            raise HTTPException(401, "Нужен логин и пароль.")
        # A session belonging to a removed account must not be renewed.
        device = assistant.store.setting("panel", token, None)
        if not isinstance(device, str) or not device or (device.startswith("acc:") and not role_of(device)):
            with assistant.store.db:
                assistant.store.db.execute("DELETE FROM panel_sessions WHERE token=?", (token,))
                assistant.store.db.execute("DELETE FROM settings WHERE device='panel' AND name=?", (token,))
            raise HTTPException(401, "Сеанс истёк")
        if row[0] < time.time() + 15 * 86400:
            with assistant.store.db:
                assistant.store.db.execute("UPDATE panel_sessions SET expires=? WHERE token=?",
                                           (time.time() + 30 * 86400, token))
        if request.method != "GET":
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                raise HTTPException(403, "Запрос с другого сайта")
        return device

    def settings_device(device):
        """Колонка и панель должны читать одни и те же настройки дома: ключ — станция,
        а не псевдо-аккаунт панели; иначе галочка в панели не действует на announcements."""
        if not device.startswith("acc:"):
            return device
        return assistant.store.household(device)[0]

    @api.get("", response_class=HTMLResponse)
    @api.get("/", response_class=HTMLResponse)
    async def index():
        html = Path(__file__).with_name("assistant_panel.html").read_text()
        return HTMLResponse(_cache_bust(html), headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            # unsafe-eval: Vue-рантайм компилирует шаблоны компонентов на лету.
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "script-src 'self' 'unsafe-inline' 'unsafe-eval'; frame-ancestors 'none'"})

    _STATIC_DIR = Path(__file__).with_name("static").resolve()

    @api.get("/static/{name}")
    async def static(name: str):
        path = (_STATIC_DIR / name).resolve()
        if not path.is_relative_to(_STATIC_DIR) or not path.is_file():
            raise HTTPException(404, "Нет такого файла")
        return FileResponse(path, headers={"Cache-Control": "public, max-age=600, must-revalidate",
                                           "X-Content-Type-Options": "nosniff"})

    @api.post("/login")
    async def login(request: Request, response: Response):
        # За прокси реальный адрес приходит в X-Real-IP; без него все наружные клиенты
        # делят один бакет и чужие неудачи могут закрыть вход всем. Доверяем заголовку
        # только приходу от локального nginx, иначе лимитер обходится подделкой.
        client = request.client.host if request.client else ""
        ip = request.headers.get("x-real-ip") if client in ("127.0.0.1", "::1") else client
        now = time.time()
        for stale in [key for key, times in list(attempts.items()) if not [t for t in times if t > now - 300]]:
            attempts.pop(stale, None)
        recent = [t for t in attempts.get(ip, []) if t > now - 300]
        if len(recent) >= 10:
            raise HTTPException(429, "Слишком много попыток. Подожди пять минут.")
        data = await request.json()
        username = str(data.get("username", "")).strip().lower()
        password = str(data.get("password", ""))
        row = assistant.store.db.execute("SELECT pass_hash, role FROM accounts WHERE username=?", (username,)).fetchone()
        salt, _, digest = (row["pass_hash"] or "").partition("$") if row else ("", "", "")
        # Хэш считается всегда: иначе время ответа выдаёт, какой логин существует.
        ok = hmac.compare_digest(_hash(password, salt or DECOY_SALT), digest)
        if not row or not digest or not ok:
            attempts[ip] = recent + [now]
            raise HTTPException(401, "Неверный логин или пароль")
        token = secrets.token_urlsafe(32)
        with assistant.store.db:
            assistant.store.db.execute("INSERT INTO panel_sessions VALUES (?,?)", (token, now + 30 * 86400))
            assistant.store.db.execute("DELETE FROM panel_sessions WHERE expires<?", (now,))
            assistant.store.db.execute(
                "DELETE FROM settings WHERE device='panel' AND name NOT IN (SELECT token FROM panel_sessions)")
        assistant.store.set_setting("panel", token, "acc:" + username)
        # Lax: cookie доезжает при переходе по ссылке из другого приложения; CSRF закрыт проверкой origin.
        # Secure только по HTTPS (наружу через nginx); по LAN-http иначе вход сломался бы.
        response.set_cookie("assistant_session", token, httponly=True, samesite="lax", max_age=30 * 86400,
                            path="/assistant", secure=request.headers.get("x-forwarded-proto") == "https")
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "role": row["role"]}

    @api.get("/users")
    async def users_list(request: Request):
        if role_of(identity(request)) != "admin":
            raise HTTPException(403, "Только админ")
        rows = assistant.store.db.execute("SELECT username, role FROM accounts ORDER BY username").fetchall()
        return {"users": [{"username": r["username"], "role": r["role"]} for r in rows]}

    @api.post("/users")
    async def users_manage(request: Request):
        me = identity(request)
        if role_of(me) != "admin":
            raise HTTPException(403, "Только админ")
        data = await request.json()
        username = str(data.get("username", "")).strip().lower()
        if data.get("action") == "remove":
            if username == me[4:]:
                raise HTTPException(422, "Нельзя удалить свою учётку")
            row = assistant.store.db.execute("SELECT role FROM accounts WHERE username=?", (username,)).fetchone()
            if row and row["role"] == "admin":
                others = assistant.store.db.execute(
                    "SELECT COUNT(*) FROM accounts WHERE role='admin' AND username<>?", (username,)).fetchone()[0]
                if not others:
                    raise HTTPException(422, "Нельзя удалить единственного админа")
            with assistant.store.db:
                device = "acc:" + username
                # Preserve shared legacy records on account removal. Do not copy
                # the user's chat, credentials, contexts or pending announcements.
                station, shared = assistant.store.household(device)
                if shared:
                    for table in ("items", "memory", "plans", "jobs"):
                        assistant.store.db.execute(f"UPDATE {table} SET device=? WHERE device=?", (station, device))
                assistant.store.db.execute("DELETE FROM accounts WHERE username=?", (username,))
                assistant.store.db.execute(
                    "DELETE FROM panel_sessions WHERE token IN "
                    "(SELECT name FROM settings WHERE device='panel' AND value=?)", (json.dumps(device),))
                assistant.store.db.execute("DELETE FROM settings WHERE device='panel' AND value=?",
                                           (json.dumps(device),))
                # Логин можно создать заново — личные данные удалённого аккаунта не должны достаться новому.
                assistant.store.db.execute("DELETE FROM memory_vec WHERE id IN "
                                           "(SELECT id FROM memory WHERE device=?)", (device,))
                assistant.store.db.execute("DELETE FROM memory WHERE device=?", (device,))
                assistant.store.db.execute("DELETE FROM plan_steps WHERE plan_id IN "
                                           "(SELECT id FROM plans WHERE device=?)", (device,))
                assistant.store.db.execute("DELETE FROM plans WHERE device=?", (device,))
                assistant.store.db.execute("DELETE FROM outbox WHERE job_id IN "
                                           "(SELECT id FROM jobs WHERE device=?)", (device,))
                assistant.store.db.execute("DELETE FROM jobs WHERE device=?", (device,))
                assistant.store.db.execute("DELETE FROM items WHERE device=?", (device,))
                assistant.store.db.execute("DELETE FROM history WHERE device=?", (device,))
                assistant.store.db.execute("DELETE FROM context WHERE device=?", (device,))
                assistant.store.db.execute("DELETE FROM settings WHERE device=?", (device,))
            # Живые данные сессии тоже сбрасываем, иначе удалённая учётка «доживает» в памяти.
            leftovers = getattr(assistant, "last_answers", None)
            if isinstance(leftovers, dict):
                leftovers.pop(device, None)
            dialog = getattr(getattr(assistant, "svc", None), "dialog", None)
            if dialog is not None:
                dialog.reset(device)
            return {"ok": True}
        password = str(data.get("password", ""))
        if not re.fullmatch(r"[a-z0-9_.-]{3,32}", username) or not 6 <= len(password) <= 200:
            raise HTTPException(422, "Логин: латиница, цифры, точка, дефис, подчёркивание; пароль от 6 символов")
        salt = secrets.token_hex(16)
        assistant.store.db.execute("INSERT INTO accounts (username, pass_hash, role, email, created) VALUES (?,?,?,?,?)",
                                   (username, salt + "$" + _hash(password, salt), "user", "", time.time()))
        return {"ok": True}

    def _set_password(username: str, password: str) -> None:
        salt = secrets.token_hex(16)
        assistant.store.db.execute("UPDATE accounts SET pass_hash=? WHERE username=?",
                                   (salt + "$" + _hash(password, salt), username))

    @api.get("/profile")
    async def profile(request: Request):
        username = identity(request)[4:]
        row = assistant.store.db.execute("SELECT username, role, email FROM accounts WHERE username=?",
                                         (username,)).fetchone()
        if not row:
            raise HTTPException(401, "Сеанс истёк")
        return {"username": row["username"], "role": row["role"], "email": row["email"]}

    @api.post("/profile")
    async def profile_update(request: Request):
        username = identity(request)[4:]
        email = str((await request.json()).get("email", "")).strip().lower()
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise HTTPException(422, "Неверный адрес почты")
        assistant.store.db.execute("UPDATE accounts SET email=? WHERE username=?", (email, username))
        return {"ok": True, "email": email}

    @api.post("/profile/password")
    async def profile_password(request: Request):
        username = identity(request)[4:]
        password = str((await request.json()).get("password", ""))
        if not 6 <= len(password) <= 200:
            raise HTTPException(422, "Пароль от 6 символов")
        _set_password(username, password)
        # Смена пароля гасит все прочие сеансы; свой оставляем, чтобы не выбивать самого пользователя.
        keep = request.cookies.get("assistant_session", "")
        with assistant.store.db:
            assistant.store.db.execute(
                "DELETE FROM panel_sessions WHERE token IN "
                "(SELECT name FROM settings WHERE device='panel' AND value=?) AND token<>?",
                (json.dumps("acc:" + username), keep))
            assistant.store.db.execute(
                "DELETE FROM settings WHERE device='panel' AND value=? AND name<>?",
                (json.dumps("acc:" + username), keep))
        return {"ok": True}

    @api.post("/recover/send")
    async def recover_send(request: Request):
        client = request.client.host if request.client else ""
        ip = request.headers.get("x-real-ip") if client in ("127.0.0.1", "::1") else client
        now = time.time()
        for stale in [key for key, times in list(attempts.items()) if not [t for t in times if t > now - 300]]:
            attempts.pop(stale, None)
        recent = [t for t in attempts.get(("recover", ip), []) if t > now - 300]
        attempts[("recover", ip)] = recent + [now]
        if len(recent) >= 5:
            raise HTTPException(429, "Слишком много попыток. Подожди пять минут.")
        email = str((await request.json()).get("email", "")).strip().lower()
        row = assistant.store.db.execute("SELECT username FROM accounts WHERE email=? AND email<>''", (email,)).fetchone() if email else None
        if row:
            token = secrets.token_urlsafe(32)
            assistant.store.db.execute("INSERT INTO recovery VALUES (?,?,?)",
                                       (hashlib.sha256(token.encode()).hexdigest(), row["username"], now + 3600))
            sent = await asyncio.to_thread(_send_mail, email, "Восстановление пароля колонки",
                                           "Чтобы задать новый пароль, открой ссылку: "
                                           "https://kolonka.ssh24.ru/assistant/recover/" + token +
                                           "\nСсылка действует один час.")
            if not sent:
                raise HTTPException(502, "Почтовый сервер не ответил")
        # Не раскрываем, есть ли адрес в базе.
        return {"ok": True}

    @api.get("/recover/{token}")
    async def recover_page(token: str):
        row = assistant.store.db.execute("SELECT username FROM recovery WHERE token_hash=? AND expires>?",
                                         (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
        if not row:
            return HTMLResponse(_recover_html("", False), status_code=400)
        return HTMLResponse(_recover_html(token, True))

    @api.post("/recover/{token}")
    async def recover_reset(token: str, request: Request):
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        row = assistant.store.db.execute("SELECT username FROM recovery WHERE token_hash=? AND expires>?",
                                         (token_hash, time.time())).fetchone()
        if not row:
            raise HTTPException(400, "Ссылка истекла или неверна")
        password = str((await request.json()).get("password", ""))
        if not 6 <= len(password) <= 200:
            raise HTTPException(422, "Пароль от 6 символов")
        _set_password(row["username"], password)
        with assistant.store.db:
            assistant.store.db.execute("DELETE FROM recovery WHERE token_hash=?", (token_hash,))
            assistant.store.db.execute(
                "DELETE FROM panel_sessions WHERE token IN "
                "(SELECT name FROM settings WHERE device='panel' AND value=?)",
                (json.dumps("acc:" + row["username"]),))
            assistant.store.db.execute("DELETE FROM settings WHERE device='panel' AND value=?",
                                       (json.dumps("acc:" + row["username"]),))
        return {"ok": True}

    @api.post("/pair")
    async def pair_gone():
        # Старые сборки приложения шлют код сюда: вместо пустого 404 объясняем, что изменилось.
        raise HTTPException(410, "Коды входа больше не используются: обновите приложение или войдите логином и паролем.")

    @api.get("/data")
    async def data(request: Request, response: Response):
        device = identity(request)
        # Старая strict-cookie обновляется до lax: переход по ссылке из чужого приложения не выбьет.
        response.set_cookie("assistant_session", request.cookies.get("assistant_session"),
                            httponly=True, samesite="lax", max_age=30 * 86400, path="/assistant",
                            secure=request.headers.get("x-forwarded-proto") == "https")
        response.headers["Cache-Control"] = "no-store"
        sd = settings_device(device)
        keys = ("notifications", "dnd", "private", "verbosity", "scene_away", "scene_sleep", "scene_cinema")
        settings = {key: assistant.store.setting(sd, key, None) for key in keys}
        settings["calendar_connected"] = bool(assistant.store.setting(sd, "calendar_ics", ""))
        jobs = assistant.store.jobs(device, statuses=("active", "paused", "ringing", "notifying", "failed", "executing"))
        plans = []
        for plan in assistant.store.plans(device, statuses=("planned", "running", "failed")):
            plans.append({"id": plan["id"], "label": plan["label"], "status": plan["status"], "due": plan["due"],
                          "steps": [{"id": s["id"], "ord": s["ord"], "status": s["status"],
                                     "desc": assistant.plans.describe_step(s), "attempts": s["attempts"],
                                     "error": _scrub(s["result"]) if s["status"] in ("failed", "unknown") and s["result"] else ""}
                                    for s in assistant.store.steps(plan["id"])]})
        memory_rows = [{"id": m["id"], "kind": m["kind"], "title": m["title"], "body": (m["body"] or "")[:500],
                        "source": m["source"], "created": m["created"], "status": m["status"]}
                       for m in assistant.store.memories(device, statuses=("active", "superseded"))]
        history = [{"role": row["role"], "content": row["content"][:500], "created": row["created"]}
                   for row in assistant.store.db.execute(
                       "SELECT role, content, created FROM history WHERE device=? ORDER BY id DESC LIMIT 20", (device,))]
        # Payload может включать закрытые ссылки календаря; наружу только поля интерфейса.
        return {"items": [{k: i[k] for k in ("id", "kind", "title", "value", "done", "created")}
                          | ({"revision": _note_revision(i["title"], i["value"])} if i["kind"] == "note" else {})
                          for i in assistant.store.items(device)],
                "jobs": [{k: j[k] for k in ("id", "kind", "label", "due", "status", "remaining")}
                          | {"recurrence": json.loads(j["recurrence"] or "{}").get("days") or []} for j in jobs],
                "plans": plans, "memory": memory_rows, "history": history,
                "settings": settings, "role": role_of(device),
                "custom_scenarios": assistant.store.setting(sd, "custom_scenarios", []),
                "location": "посёлок Знамя Октября", "timezone": assistant.tz}

    @api.get("/today")
    async def today(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        account = identity(request)
        device = settings_device(account)
        hit = _TODAY_CACHE.get(device)
        now = time.time()
        if not hit or hit[0] <= now:
            hit = (now + _TODAY_TTL, await _today_payload(assistant, device))
            _TODAY_CACHE[device] = hit
        return {**hit[1], **_today_local(assistant, account)}

    @api.get("/events")
    async def events(request: Request, kind: str = "", limit: int = 40):
        device = settings_device(identity(request))
        rows = assistant.store.events(device, kinds=[kind] if kind else None, limit=max(1, min(limit, 200)))
        return {"events": [{"id": r["id"], "kind": r["kind"], "title": r["title"], "ts": r["ts"],
                            "label": assistant.EVENT_LABELS.get(r["kind"], r["kind"])} for r in rows]}

    @api.get("/pet")
    async def pet(request: Request):
        device = settings_device(identity(request))
        rows = assistant.store.pet_days(device, 7)
        cat = next((row["cat"] for row in rows if row["cat"]), "")
        total = sum(row["visits"] for row in rows)
        today = rows[0]["visits"] if rows else 0
        line = ""
        if total:
            line = (f"{cat or 'питомец'}: {total} {_plural(total, 'посещение', 'посещения', 'посещений')} "
                    f"за неделю, сегодня {today}.")
        return {"cat": cat, "week": total, "today": today, "line": line,
                "days": [{"day": row["day"], "visits": row["visits"], "cleanings": row["cleanings"]}
                         for row in rows]}

    @api.get("/weekly")
    async def weekly(request: Request):
        device = settings_device(identity(request))
        return {"digest": await assistant.weekly_report(device)}

    @api.get("/diag")
    async def diag(request: Request, response: Response):
        device = identity(request)
        response.headers["Cache-Control"] = "no-store"
        svc = getattr(assistant, "svc", None)
        async def _vacuum_probe():
            try:
                async with httpx.AsyncClient(timeout=2.5) as c:
                    data = (await c.get(svc.vacuum.base_url + "/status")).json()
                return {"state": str(data.get("state", ""))[:40], "battery": data.get("battery")}
            except Exception:  # noqa: BLE001
                return "offline"

        async def _lotok_probe():
            try:
                return str((await svc.lotok._request("GET", "/device")).get("state", ""))[:40]
            except Exception:  # noqa: BLE001
                return "offline"

        async def _emby_probe():
            try:
                await svc.emby._request("GET", "/System/Info")
                return True
            except Exception:  # noqa: BLE001
                return False

        async def _tv_probe():
            try:
                return str(await svc.emby.tv.power_state() or "ожидание")[:40]
            except Exception:  # noqa: BLE001
                return "неизвестно"

        # Статус служб, журнал и устройства независимы. Не задерживаем
        # сетевые запросы ожиданием systemctl и journalctl под нагрузкой.
        probes = {"services": _services(), "errors": _recent_errors()}
        if getattr(svc, "vacuum", None) is not None:
            probes["vacuum"] = _vacuum_probe()
        if getattr(svc, "lotok", None) is not None:
            probes["lotok"] = _lotok_probe()
        if getattr(svc, "emby", None) is not None:
            probes["emby"] = _emby_probe()
            probes["tv"] = _tv_probe()
        result = dict(zip(probes, await asyncio.gather(*probes.values())))
        dialog = getattr(svc, "dialog", None)
        result["llm_fallback"] = getattr(dialog, "_primary_retry_at", 0) > time.monotonic()
        result["connections"] = sum(len(v) for v in getattr(svc, "connections", {}).values()) if svc else 0
        local_stats = getattr(dialog, "local_stats", None)
        if callable(local_stats) and isinstance(stats := local_stats(), dict):
            result["local_llm"] = stats
        result["station"] = _station_status(assistant, device)
        recognizer = getattr(svc, "recognizer", None)
        if recognizer is not None:
            result["asr"] = recognizer.diagnostics()
        return result

    @api.post("/item")
    async def item(request: Request):
        device = identity(request)
        data = await request.json()
        if data.get("action") in ("delete", "done"):
            item_id = int(data["id"])
            key = (device, item_id)
            delete = data["action"] == "delete"
            row = None
            if not delete and data.get("want_undo") is True:
                row = assistant.store.db.execute(
                    "SELECT created FROM items WHERE device=? AND id=? AND done=0 AND kind IN ('todo','shopping')",
                    (assistant.store.item_owner(device, item_id), item_id)).fetchone()
            assistant.store.change_item(device, item_id, done=True, delete=delete)
            if delete:
                item_undo.pop(key, None)
            if row:
                now = time.monotonic()
                for stale in [k for k, v in item_undo.items() if v[3] <= now]:
                    item_undo.pop(stale, None)
                if len(item_undo) >= 128:
                    item_undo.pop(next(iter(item_undo)))
                token = secrets.token_urlsafe(24)
                session = hashlib.sha256(request.cookies["assistant_session"].encode()).digest()
                item_undo[key] = (token, session, row["created"], now + _ITEM_UNDO_TTL)
                return {"ok": True, "undo": {"id": item_id, "token": token, "seconds": _ITEM_UNDO_TTL}}
        else:
            kind = data.get("kind")
            title = str(data.get("title", "")).strip()
            if kind not in ("shopping", "todo", "note", "fact") or not 1 <= len(title) <= 1000:
                raise HTTPException(422, "Неверный тип или длина записи")
            assistant.store.add_item(device, kind, title)
        return {"ok": True}

    @api.post("/item/undo")
    async def undo_item(request: Request):
        device = identity(request)
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(422, "Проверь данные отмены")
        if not isinstance(body, dict):
            raise HTTPException(422, "Проверь данные отмены")
        item_id, token = body.get("id"), body.get("token")
        if (type(item_id) is not int or not 1 <= item_id <= 2**63 - 1
                or not isinstance(token, str) or not _ITEM_UNDO_TOKEN.fullmatch(token)):
            raise HTTPException(422, "Проверь данные отмены")
        key = (device, item_id)
        receipt = item_undo.get(key)
        session = hashlib.sha256(request.cookies["assistant_session"].encode()).digest()
        if (receipt is None or receipt[3] <= time.monotonic()
                or not hmac.compare_digest(receipt[0], token)
                or not hmac.compare_digest(receipt[1], session)):
            raise HTTPException(409, "Отмена больше недоступна")
        # created links the receipt to this row even if SQLite reuses a removed id.
        db = assistant.store.db
        with db:
            changed = db.execute(
                "UPDATE items SET done=0 WHERE device=? AND id=? AND created=? "
                "AND done=1 AND kind IN ('todo','shopping')",
                (assistant.store.item_owner(device, item_id), item_id, receipt[2])).rowcount
        item_undo.pop(key, None)
        if changed != 1:
            raise HTTPException(409, "Отмена больше недоступна")
        return {"ok": True}

    @api.post("/note/edit")
    async def edit_note(request: Request):
        device = identity(request)
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(422, "Проверь поля заметки")
        if not isinstance(body, dict):
            raise HTTPException(422, "Проверь поля заметки")
        note_id, expected = body.get("id"), body.get("revision")
        title, value = body.get("title"), body.get("value")
        if (type(note_id) is not int or not 1 <= note_id <= 2**63 - 1
                or not isinstance(expected, str) or not _NOTE_REVISION_RE.fullmatch(expected)
                or not isinstance(title, str) or not isinstance(value, str)
                or not 1 <= len(title.strip()) <= 1000 or len(value) > 4000):
            raise HTTPException(422, "Проверь поля заметки")
        title = title.strip()
        try:
            title.encode("utf-8")
            value.encode("utf-8")
        except UnicodeError:
            raise HTTPException(422, "Проверь поля заметки")
        db = assistant.store.db
        with db:
            owner = assistant.store.item_owner(device, note_id)
            row = db.execute("SELECT title,value FROM items WHERE id=? AND device=? AND kind='note'",
                             (note_id, owner)).fetchone()
            if row is None:
                raise HTTPException(404, "Заметка не найдена")
            old_title, old_value = row["title"], row["value"]
            if not hmac.compare_digest(_note_revision(old_title, old_value), expected):
                raise HTTPException(409, "Заметка уже изменилась. Черновик не записан.")
            if (title, value) != (old_title, old_value):
                changed = db.execute(
                    "UPDATE items SET title=?,value=? WHERE id=? AND device=? AND kind='note' AND title IS ? AND value IS ?",
                    (title, value, note_id, owner, old_title, old_value)).rowcount
                if changed != 1:
                    raise HTTPException(409, "Заметка уже изменилась. Черновик не записан.")
        return {"ok": True, "revision": _note_revision(title, value)}

    @api.post("/job")
    async def job(request: Request):
        device = identity(request)
        data = await request.json()
        if data.get("action") == "cancel":
            try:
                job_id = int(data["id"])
            except (TypeError, ValueError):
                raise HTTPException(422, "Неверный номер задания")
            job = assistant.store.job(job_id, device)
            if not job:
                raise HTTPException(404, "Задание не найдено")
            if job["status"] not in ("active", "paused"):
                # Гонка: задание уже сработало/отменено — не перерисовываем историю задним числом.
                raise HTTPException(409, "Задание уже не ожидает — его состояние изменилось, обновите страницу")
            assistant.store.update_job(job_id, device, status="cancelled")
        else:
            kind = data.get("kind", "reminder")
            label = str(data.get("label", "")).strip()
            due = float(data.get("due", 0))
            if kind not in ("reminder", "alarm", "timer") or not label or len(label) > 500 or not time.time() < due < time.time() + 366 * 86400:
                raise HTTPException(422, "Проверь название и время")
            assistant.store.add_job(device, kind, label, due)
        return {"ok": True}

    @api.post("/settings")
    async def settings(request: Request):
        device = settings_device(identity(request))
        data = await request.json()
        for key, value in data.items():
            if key in ("notifications", "private") and type(value) is bool:
                assistant.store.set_setting(device, key, value)
                if key == "private" and value:
                    assistant.store.forget_history(device)
                    assistant.store.set_setting(device, "last_answer", "")
                    assistant.last_answers.pop(device, None)
                    assistant.svc.dialog.reset(device)
            elif key == "verbosity" and value in ("short", "long"):
                assistant.store.set_setting(device, key, value)
            elif key == "dnd" and (value is None or isinstance(value, list) and len(value) == 2 and all(type(v) is int and 0 <= v < 24 for v in value)):
                assistant.store.set_setting(device, key, value)
            elif key == "custom_scenarios" and isinstance(value, list):
                if len(value) > 12:
                    raise HTTPException(422, "Не больше двенадцати сценариев")
                labels = set()
                clean = []
                for scen in value[:12]:
                    if not isinstance(scen, dict):
                        continue
                    label = str(scen.get("label", "")).strip()[:40]
                    actions = [a for a in (scen.get("actions") or []) if a in SCENE_ACTIONS]
                    if label and label.lower() in labels:
                        raise HTTPException(422, "Одинаковые названия сценариев: запуск стал бы неоднозначным")
                    if label and actions:
                        labels.add(label.lower())
                        text = str(scen.get("text") or "").strip()[:500]
                        entry = {"label": label, "actions": actions, **({"text": text} if text else {})}
                        # Поле отсутствует — старый клиент, задержки перенесёт preserve_scenario_delays.
                        # Поле есть (даже пустое) — клиент заявил задержки явно: берем как есть.
                        if "delays" in scen:
                            if isinstance(scen["delays"], dict):
                                entry["delays"] = {a: sec for a, sec in scen["delays"].items()
                                                  if a in actions and isinstance(sec, (int, float))
                                                  and not isinstance(sec, bool) and sec > 0}
                        clean.append(entry)
                try:
                    preserve_scenario_delays(assistant.store.setting(device, "custom_scenarios", []) or [], clean)
                except ValueError as exc:
                    raise HTTPException(422, str(exc))
                assistant.store.set_setting(device, key, clean)
            elif key in ("scene_away", "scene_sleep", "scene_cinema") and isinstance(value, list) and set(value) <= set(SCENE_ACTIONS):
                if "tv_on" in value and "tv_off" in value:
                    raise HTTPException(422, "Выбери одно действие с телевизором: включить или выключить")
                if "music_on" in value and "music_off" in value:
                    raise HTTPException(422, "Выбери одно действие с музыкой: включить или поставить на паузу")
                if len(set(value) & {"vacuum_all", "vacuum_mop_all", "vacuum_dock"}) > 1:
                    raise HTTPException(422, "Выбери одно действие для пылесоса")
                assistant.store.set_setting(device, key, value)
            elif key == "calendar_ics" and isinstance(value, str) and (not value or value.startswith("https://")) and len(value) <= 2000:
                assistant.store.set_setting(device, key, value)
            else:
                raise HTTPException(422, "Неверная настройка")
        return {"ok": True}

    @api.post("/scenario/parse")
    async def scenario_parse(request: Request):
        """Разбор свободной фразы. Ничего не исполняет и не сохраняет."""
        identity(request)
        data = await request.json()
        return {"steps": parse_scenario(str(data.get("text") or "")[:2000])}

    @api.post("/scenario/run")
    async def scenario_run(request: Request):
        """Явный запуск сохранённого сценария; отдельно от разбора и сохранения."""
        device = settings_device(identity(request))
        data = await request.json()
        label = str(data.get("label") or "").strip().lower()[:80]
        scenarios = assistant.store.setting(device, "custom_scenarios", []) or []
        scen = next((s for s in scenarios if s.get("label", "").lower() == label), None)
        if not scen:
            raise HTTPException(404, "Сценарий не найден")
        return {"ok": True, "replies": await assistant.run_scenario(device, scen)}

    @api.get("/scenario/runs")
    async def scenario_runs(request: Request):
        """Отложенные запуски сценария: что сервер реально знает о каждом задании.

        Состояния берутся из журнала заданий: ожидает/выполняется/выполнено/отменено/
        ошибка/пропущено при простое (пометка mark_missed). Ничего не выполняется.
        """
        device = settings_device(identity(request))
        label = str(request.query_params.get("label") or "").strip().lower()[:80]
        if not label:
            raise HTTPException(422, "Нужен label сценария")
        runs = []
        rows = assistant.store.db.execute(
            "SELECT id, label, due, status, payload FROM jobs WHERE device=? AND kind='action' AND due>? "
            "ORDER BY id DESC LIMIT 500", (device, time.time() - 30 * 86400)).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if not payload.get("delayed") or str(payload.get("scenario") or "").lower() != label:
                continue
            runs.append({"id": row["id"], "label": row["label"], "due": row["due"], "status": row["status"],
                         "action": payload.get("action"), "missed": bool(payload.get("missed_downtime"))})
        return {"runs": runs}

    @api.post("/scenario/cancel")
    async def scenario_cancel(request: Request):
        """Отменить конкретный ожидающий отложенный шаг. Сценарий и другие запуски не трогает."""
        device = settings_device(identity(request))
        data = await request.json()
        try:
            run_id = int(data.get("id"))
        except (TypeError, ValueError):
            raise HTTPException(422, "Неверный номер запуска")
        label = str(data.get("label") or "").strip().lower()[:80]
        job = assistant.store.job(run_id, device)
        if not job:
            raise HTTPException(404, "Запуск не найден")
        try:
            payload = json.loads(job["payload"])
        except (TypeError, ValueError):
            payload = {}
        if not payload.get("delayed") or str(payload.get("scenario") or "").lower() != label:
            raise HTTPException(422, "Это не отложенный шаг данного сценария")
        if job["status"] not in ("active", "paused"):
            raise HTTPException(409, "Шаг уже не ожидает — его состояние изменилось, обновите страницу")
        assistant.store.update_job(run_id, device, status="cancelled")
        return {"ok": True}

    @api.post("/plan")
    async def plan_action(request: Request):
        device = identity(request)
        data = await request.json()
        action = data.get("action")
        if action == "cancel_plan":
            plan = assistant.store.plan(int(data.get("id", 0)), device)
            if not plan:
                raise HTTPException(404, "Задание не найдено")
            for step in assistant.store.steps(plan["id"]):
                if step["status"] == "pending":
                    assistant.store.update_step(step["id"], status="cancelled")
            assistant.store.update_plan(plan["id"], device, status="cancelled")
        elif action == "cancel_step":
            step = assistant.store.step(int(data.get("step_id", 0)))
            if not step or not assistant.store.plan(step["plan_id"], device):
                raise HTTPException(404, "Шаг не найден")
            if step["status"] in ("running", "waiting"):
                raise HTTPException(409, "Шаг уже выполняется — отменить его нельзя")
            assistant.store.update_step(step["id"], status="cancelled")
        else:
            raise HTTPException(422, "Неизвестное действие")
        return {"ok": True}

    @api.post("/memory")
    async def memory_action(request: Request):
        device = identity(request)
        data = await request.json()
        action = data.get("action")
        if action == "delete":
            mem_id = int(data.get("id", 0))
            if not assistant.store.memory(mem_id, device):
                raise HTTPException(404, "Запись не найдена")
            assistant.store.delete_memory(mem_id, device)
        elif action == "add":
            from .memory import KINDS
            kind = data.get("kind")
            title = str(data.get("title", "")).strip()
            if kind not in KINDS or not 1 <= len(title) <= 300:
                raise HTTPException(422, "Неверный тип или длина записи")
            mem_id = assistant.store.add_memory(device, kind, title, title, source="panel")
            assistant.remember_background(mem_id)
        elif action == "rebuild":
            report = await assistant.memory.rebuild(device)
            return {"ok": True, "report": report}
        elif action == "search":
            query = str(data.get("query", "")).strip()
            if not query or len(query) > 300:
                raise HTTPException(422, "Нужен запрос до 300 символов")
            found = await assistant.memory.search(device, query, limit=10)
            return {"ok": True, "results": [{"id": r["row"]["id"], "kind": r["row"]["kind"], "title": r["row"]["title"],
                                             "body": (r["row"]["body"] or "")[:500], "created": r["row"]["created"],
                                             "score": round(r["score"], 2), "method": r["method"]} for r in found]}
        elif action == "update":
            mem_id = int(data.get("id", 0))
            title = str(data.get("title", "")).strip()
            body = str(data.get("body", "")).strip()
            if not assistant.store.memory(mem_id, device):
                raise HTTPException(404, "Запись не найдена")
            if not 1 <= len(title) <= 300 or len(body) > 2000:
                raise HTTPException(422, "Неверная длина записи")
            assistant.store.update_memory(mem_id, device, title=title, body=body)
            assistant.remember_background(mem_id)  # переиндексировать изменённую запись
        else:
            raise HTTPException(422, "Неизвестное действие")
        return {"ok": True}

    @api.post("/history")
    async def history_action(request: Request):
        device = identity(request)
        data = await request.json()
        if data.get("action") == "clear":
            assistant.store.forget_history(device)
            assistant.store.set_setting(device, "last_answer", "")
            assistant.last_answers.pop(device, None)
            return {"ok": True}
        raise HTTPException(422, "Неизвестное действие")

    @api.post("/ask")
    async def ask(request: Request):
        """Чат с помощником из панели: те же интенты и диалог, что у колонки."""
        device = identity(request)
        data = await request.json()
        text = str(data.get("text", "")).strip()
        if not text or len(text) > 1000:
            raise HTTPException(422, "Нужен вопрос до 1000 символов")
        text = phrases.strip_wake_word(text).strip()
        if not text:
            raise HTTPException(422, "Нужен вопрос до 1000 символов")
        routed = intents.route(text, assistant.tz)
        _ctx_now = assistant.store.context(device)
        _media_reply = None
        if _ctx_now.get("pending") in ("media_choice", "emby_episode") and voice_intent.media_cancel(text):
            _media_reply = await assistant.handle(device, text, dialog=device)
        _resume_reply = None
        _music_now = intents.match_music(text)
        if _music_now and _music_now[0] == "resume" and (_ctx_now.get("pending") == "timer_choice" or _ctx_now.get("schedule_focus")
                or assistant.store.setting(device, "last_domain", "") == "conversation"):
            _resume_reply = await assistant.handle(device, text, dialog=device)
        _domain_reply = None
        if _music_now and _music_now[0] in ("search", "pause") and ("таймер" in text.lower() or re.search(r"\b(фильм|сериал)\w*\b", text.lower())):
            _domain_reply = await assistant.handle(device, text, dialog=device)
        if _domain_reply is not None:
            reply = _domain_reply
            web = False
            can_plan = False
        elif _resume_reply is not None:
            reply = _resume_reply
            web = False
            can_plan = False
        elif _media_reply is not None:
            reply = _media_reply
            web = False
            can_plan = False
        elif routed is not None and routed.kind == "queue":
            reply = intents.IntentResult(_station_queue(assistant, device))
            assistant.store.set_setting(device, "last_domain", "music")
            can_plan = False
        elif routed is not None and routed.kind in ("", "end", "reset", "music"):
            # Тот же встроенный маршрут, что у колонки: панель не уводит в LLM.
            reply = routed
            assistant.store.set_setting(device, "last_domain", "music" if routed.kind == "music" else "")
            web = False
            can_plan = False
        else:
            verdict = voice_intent.interpret_voice(text)
            if verdict.declined or verdict.multiple_actions:
                reply = intents.IntentResult(text=(
                    "Хорошо, ничего не меняю." if verdict.declined
                    else "Я услышала несколько действий. Какое выполнить первым?"))
                web = False
                can_plan = False
            else:
                web = webtools.prefer_search(assistant, device, text)
                can_plan = not web and command_plan.available(assistant, device)
                reply = None if web else await assistant.handle(device, text, dialog=device)
        suggestion = None
        if reply is None and can_plan and command_plan.domains(text) and command_plan.available(assistant, device):
            plan = await command_plan.propose(text, assistant.svc.cfg.llm)
            if plan and (plan := command_plan.bind(assistant, device, plan)):
                # The panel has no voice confirmation turn and may be open on
                # multiple clients. Do not bind a bare "yes" to another client.
                if plan.action or plan.voice_only:
                    suggestion = f"Можно сказать колонке «{plan.command}»."
                else:
                    reply = await assistant.handle(device, plan.command, dialog=device)
        degraded = False
        if suggestion:
            answer = suggestion
        elif reply is not None:
            answer = reply.text
            if not answer:
                _names = [d.get("name", "") for d in (reply.directives or []) if isinstance(d, dict)]
                if "sound_louder" in _names:
                    answer = "Хорошо, делаю громче."
                elif "sound_quiter" in _names:
                    answer = "Хорошо, делаю тише."
                else:
                    answer = "Хорошо, молчу."
        else:
            try:
                collected = [part async for part in assistant.svc.dialog.stream(device, text)]
                answer = " ".join(collected).strip()
                if answer:
                    assistant.store.set_setting(device, "last_domain", "conversation")
            except (TimeoutError, httpx.HTTPError) as exc:
                # Молчащая модель не должна становиться 500-й на панели: мягкий ответ и журнал.
                log.warning("Диалог панели не ответил (%s), деградированный ответ", type(exc).__name__)
                answer = "Модель сейчас молчит. Скажи ещё раз через минуту — я рядом."
                degraded = True
            except Exception:
                log.exception("Диалог панели не ответил")
                answer = "Модель сейчас молчит. Скажи ещё раз через минуту — я рядом."
                degraded = True
        if not answer:
            answer = "Сейчас не получилось ответить."
        if not degraded:
            assistant.record(device, text, answer)
        # A cancelled browser request cannot undo actions already executed.
        # Avoid starting a new announcement once the client is gone.
        spoken = False
        if data.get("say_out") and not degraded and not await request.is_disconnected():
            if _station_status(assistant, device) == "online":
                spoken = assistant.speak_on_station(answer)
        return {"ok": True, "answer": answer, "spoken": spoken}

    @api.post("/logout")
    async def logout(request: Request, response: Response):
        identity(request)
        with assistant.store.db:
            token = request.cookies.get("assistant_session")
            assistant.store.db.execute("DELETE FROM panel_sessions WHERE token=?", (token,))
            assistant.store.db.execute("DELETE FROM settings WHERE device='panel' AND name=?", (token,))
        response.delete_cookie("assistant_session", path="/assistant")
        return {"ok": True}

    return api
