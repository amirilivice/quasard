"""Составные задания: многошаговые поручения с зависимостями и ожиданием устройств.

Поручение вида «завтра после восьми убери кухню, потом коридор, а когда закончишь —
напомни вынести мусор» разбирается детерминированно; при сложной формулировке
подключается модель, но только как парсер намерения в строгом JSON-формате.
Выполнение идёт через уже существующие адаптеры (пылесос, лоток, Emby, музыка,
напоминания) и никогда не даёт модели произвольного кода, SQL или shell.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import TYPE_CHECKING

import httpx
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .assistant import Reply

from .assistant_time import interval_from, normal, when
from .emby_commands import Command
from .vacuum import ROOM_ALIASES, VacuumCommand

log = logging.getLogger("plans")

STEP_KINDS = ("vacuum", "vacuum_dock", "lotok", "tv", "music_pause", "remind", "notify", "wait_vacuum")
PHYSICAL = ("vacuum", "vacuum_dock", "lotok", "tv", "music_pause", "wait_vacuum")
ROOMS = set(ROOM_ALIASES.values()) | {"все"}

# «после <час>» -> «в HH» для when(); разговорные формы родительного падежа
_AFTER_HOUR = {
    "после обеда": 14, "после ужина": 19, "после завтрака": 9, "после полудня": 13, "после полдника": 16,
    "после двух": 14, "после трех": 15, "после четырёх": 16, "после четырех": 16, "после пяти": 17,
    "после шести": 18, "после семи": 19, "после восьми": 20, "после девяти": 21, "после десяти": 22,
    "после одиннадцати": 23, "после полуночи": 0,
}
# Без якоря: глагол может стоять после фразы времени («завтра в восемь убери кухню»).
# Для проверки начала куска используется .match() — он привязан к началу строки.
_ACTION_START = re.compile(
    r"(?:убери|уберись|убирай|прибери|пропылесось|пропылесоси|помой|помыть|вымой|"
    r"отправь|верни|выключи|включи|поставь|останови|напомни|скажи|сообщи|объяви|жд[уе]|"
    r"почисти|очисти|запусти|начни|мой)")
_COMPLETION = re.compile(r"\b(?:а\s+)?(?:когда\s+(?:закончишь|закончит|закончится|он\s+закончит|ты\s+закончишь)"
                         r"|как\s+(?:закончишь|закончит)|по\s+окончании|после\s+уборки)\b")
_SEQ = re.compile(r"\b(?:и\s+потом|потом|затем|после\s+этого|а\s+потом|и\s+затем)\b")
_PARALLEL = re.compile(r"^(?:одновременно|параллельно|пока)\s+")


def _rewrite_after_hour(text: str) -> str:
    for phrase, hour in _AFTER_HOUR.items():
        text = re.sub(r"\b" + re.escape(phrase) + r"\b", f"в {hour}", text)
    return text


def _room_of(clause: str) -> str | None:
    t = clause.strip(" ,;-")
    t = re.sub(r"^(?:в|на)\s+", "", t)
    t = re.sub(r"\s+(?:комнату|пол|уборку|уборка)$", "", t)
    if t in ("везде", "все комнаты", "всю квартиру", "во всей квартире", "вся квартира", "все"):
        return "все"
    return ROOM_ALIASES.get(t)


def parse_clause(clause: str, prev_mode: str | None = None) -> dict | None:
    """Один кусочек фразы -> шаг {"kind","params"} или None, если не разобран."""
    t = normal(clause)
    t = re.sub(r"^(?:а|и|но|затем|потом|после|уже|пожалуйста)\s+", "", t).strip()
    if not t:
        return None
    if re.search(r"\bлоток\b", t) and re.search(r"(?:убери|почисти|очисти|очист|запусти|начни|чистк)", t):
        return {"kind": "lotok", "params": {}}
    if t == "лоток":  # продолжение после «и»: «убери кухню и лоток»
        return {"kind": "lotok", "params": {}}
    if re.search(r"(?:отправь|верни|вернись|езжай|поставь)\s+(?:робота|робот)?\s*пылесос\s+(?:на\s+)?(?:базу|зарядку|домой)|пылесос\s+на\s+базу", t):
        return {"kind": "vacuum_dock", "params": {}}
    mop = bool(re.search(r"(?:помой|помыть|вымой|вымыть|мокрой|влажн|мыть)", t))
    m = re.search(r"(?:убери|уберись|убирай|прибери|пропылесось|пропылесоси|помой|помыть|вымой|начни\s+уборку|запусти\s+уборку|сделай\s+уборку)\s+(.+)", t)
    if m:
        room = _room_of(m.group(1))
        if room is None:
            for word in re.findall(r"[а-яё]+", m.group(1)):
                if word in ROOM_ALIASES:
                    room = ROOM_ALIASES[word]
                    break
        if room:
            return {"kind": "vacuum", "params": {"room": room, "mode": "mop" if mop else "vacuum"}}
        return None
    room = _room_of(t)
    if room is not None and prev_mode is not None:
        return {"kind": "vacuum", "params": {"room": room, "mode": "mop" if mop else prev_mode}}
    if re.search(r"(?:выключи|останови|погаси)\s+телевизор|телевизор\s+(?:выключи|стоп)", t):
        return {"kind": "tv", "params": {"on": False}}
    if re.search(r"включи\s+телевизор|телевизор\s+включи", t):
        return {"kind": "tv", "params": {"on": True}}
    if re.search(r"(?:поставь|останови|выключи|сделай|приостанови)\s+(?:музыку\s+)?(?:на\s+)?паузу|(?:останови|выключи|приостанови)\s+музыку|музыку\s+(?:на\s+паузу|останови|выключи)", t):
        return {"kind": "music_pause", "params": {}}
    m = re.search(r"напомни(?:\s+мне)?\s+(.+)", t)
    if m:
        text = m.group(1).strip(" ,.")
        delay, rest = interval_from("напомни " + text)
        if delay:
            text = re.sub(r"^напомни\s+", "", rest).strip(" ,.")
        return {"kind": "remind", "params": {"text": text, "delay": delay or 0}}
    m = re.search(r"(?:скажи|сообщи|объяви|произнеси)\s+(.+)", t)
    if m:
        return {"kind": "notify", "params": {"text": m.group(1).strip(" ,.")}}
    if re.search(r"(?:когда|пока|после)\s+пылесос\s+(?:закончит|верн[её]тся|верн[её]ться)|жд[уе]\s+пылесос|пылесос\s+(?:закончит|верн[её]тся)", t):
        return {"kind": "wait_vacuum", "params": {}}
    return None


def _looks_like_clause(rest: str) -> bool:
    rest = rest.strip(" ,;-")
    if not rest:
        return False
    if _ACTION_START.match(rest):
        return True
    if parse_clause(rest) is not None:
        return True
    return _room_of(normal(rest)) is not None


def _split_clauses(text: str) -> list[tuple[str, bool, bool]]:
    """Фраза -> [(кусочек, «ждём завершения», «sequencing connector»)]. «и» делит только перед действием."""
    marks: list[tuple[int, int, bool, bool]] = []
    for regex, gated, seq in ((_COMPLETION, True, False), (_SEQ, False, True)):
        for m in regex.finditer(text):
            marks.append((m.start(), m.end(), gated, seq))
    for m in re.finditer(r",?\s+\bи\b\s+", text):
        if _looks_like_clause(text[m.end():]) and not any(s <= m.start() < e for s, e, _, _ in marks):
            marks.append((m.start(), m.end(), False, False))
    marks.sort()
    clauses, pos = [], 0
    pending_gated, pending_seq = False, False
    for start, end, gated, seq in marks:
        piece = text[pos:start]
        if piece.strip(" ,;-"):
            clauses.append((piece, pending_gated, pending_seq))
        pos = end
        pending_gated, pending_seq = gated, seq
    tail = text[pos:]
    if tail.strip(" ,;-"):
        clauses.append((tail, pending_gated, pending_seq))
    return [(c.strip(" ,;-"), g, s) for c, g, s in clauses if c.strip(" ,;-")]


def parse_plan(text: str, now: float | None = None, tz: str = "Europe/Moscow") -> dict | None:
    """Естественная фраза -> план шагов или None (не составное / не разобрано детерминированно)."""
    now = time.time() if now is None else now
    t = normal(text)
    t = re.sub(r"^(?:алиса|слушай алиса)\b[\s,]*", "", t)
    t = _rewrite_after_hour(t)
    action = _ACTION_START.search(t)
    if not action:
        return None
    head = t[: action.start()]
    # маркер параллельности стоит перед глаголом и принадлежит первому кусочку, а не «времени»
    marker = ""
    m = re.search(r"(?:одновременно|параллельно|пока)\s+$", head)
    if m:
        marker = m.group(0)
        head = head[: m.start()]
    due, recurrence, _ = when(head, now=now, tz=tz)
    if recurrence:
        return None  # повторяющиеся составные задания пока не поддерживаются
    clauses = _split_clauses(marker + t[action.start():])
    if len(clauses) < 2:
        return None
    steps, prev_mode, parallel_seen = [], None, False
    for clause, gated, seq in clauses:
        parallel = bool(_PARALLEL.match(clause))
        if parallel:
            clause = _PARALLEL.sub("", clause)
            parallel_seen = True
        elif seq:
            parallel_seen = False  # «потом» возвращает последовательность
        step = parse_clause(clause, prev_mode)
        if step is None:
            return None
        step["gated"] = gated
        step["parallel"] = parallel or parallel_seen
        step.setdefault("wait", False)
        if step["kind"] == "vacuum":
            prev_mode = step["params"]["mode"]
        steps.append(step)
    if not any(s["kind"] in PHYSICAL for s in steps):
        return None
    # «когда закончишь» — предыдущие уборки должны завершиться фактически
    for i, step in enumerate(steps):
        if step["gated"]:
            for prev in steps[:i]:
                if prev["kind"] == "vacuum":
                    prev["wait"] = True
    return {"due": due or now, "steps": steps, "label": make_label(steps), "gated": False}


def make_label(steps: list[dict]) -> str:
    parts = []
    for s in steps:
        kind = s["kind"]
        if kind == "vacuum":
            mode = "влажная" if s["params"].get("mode") == "mop" else "сухая"
            parts.append(f"{mode} уборка: {s['params'].get('room') or 'все комнаты'}")
        elif kind == "vacuum_dock":
            parts.append("пылесос на базу")
        elif kind == "lotok":
            parts.append("очистка лотка")
        elif kind == "tv":
            parts.append("телевизор " + ("включить" if s["params"].get("on") else "выключить"))
        elif kind == "music_pause":
            parts.append("музыка на паузу")
        elif kind == "remind":
            parts.append(f"напоминание: {s['params'].get('text', '')}")
        elif kind == "notify":
            parts.append(f"сообщение: {s['params'].get('text', '')}")
        elif kind == "wait_vacuum":
            parts.append("ожидание пылесоса")
    return ", ".join(parts)[:300]


# ------------------------------------------------------------------ разбор моделью

_PLAN_SYSTEM = (
    "Ты разбираешь домашнее поручение на шаги. Верни ТОЛЬКО JSON: "
    '{"start": null или фразы времени вроде "завтра в 20:00", "steps": [...]}. '
    "Каждый шаг — объект с полем kind и параметрами. Допустимые kind: "
    'vacuum {room: "кухня"|"спальня"|"коридор"|"кабинет"|"прихожая"|"гостиная"|"все"|null, mode: "vacuum"|"mop"}, '
    "vacuum_dock {}, lotok {}, tv {on: true|false}, music_pause {}, "
    'remind {text: строка, delay_sec: число или null}, notify {text: строка}, wait_vacuum {}. '
    "Не больше 10 шагов. Никакого кода, SQL, команд и пояснений — только JSON. "
    "Если это не многошаговое домашнее задание, верни {\"steps\": []}."
)


async def llm_parse(assistant, text: str) -> dict | None:
    """Модель как парсер намерения: строгий JSON, whitelist действий, без выполнения."""
    dialog = assistant.svc.dialog
    try:
        chunks: list[str] = []
        tokens = dialog._tokens(
            [{"role": "system", "content": _PLAN_SYSTEM}, {"role": "user", "content": text[:600]}],
            fallback=bool(assistant.svc.cfg.llm.fallback_base_url
                         and time.monotonic() < dialog._primary_retry_at),
            max_tokens=500, json_mode=True)
        try:
            async with asyncio.timeout(25):
                async for chunk in tokens:
                    chunks.append(chunk)
                    if sum(map(len, chunks)) > 4000:
                        raise ValueError("plan parse too long")
        finally:
            await tokens.aclose()
        raw = re.sub(r"<think>.*?</think>", "", "".join(chunks), flags=re.S)
        data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        steps_raw = data.get("steps")
        if not isinstance(steps_raw, list) or not 1 <= len(steps_raw) <= 10:
            return None
        steps = []
        for s in steps_raw:
            if not isinstance(s, dict) or s.get("kind") not in STEP_KINDS:
                return None
            kind = s["kind"]
            base = {"kind": kind, "gated": False, "parallel": bool(s.get("parallel")), "wait": False}
            if kind == "vacuum":
                room = s.get("room")
                if room is not None and room not in ROOMS:
                    return None
                mode = s.get("mode", "vacuum")
                if mode not in ("vacuum", "mop"):
                    return None
                base["params"] = {"room": room, "mode": mode}
                base["wait"] = bool(s.get("wait"))
            elif kind == "tv":
                base["params"] = {"on": bool(s.get("on"))}
            elif kind in ("remind", "notify"):
                text_step = str(s.get("text") or "").strip()[:300]
                if not text_step:
                    return None
                if kind == "remind":
                    delay = s.get("delay_sec")
                    delay = float(delay) if isinstance(delay, (int, float)) and 0 <= delay <= 7 * 86400 else 0
                    base["params"] = {"text": text_step, "delay": delay}
                else:
                    base["params"] = {"text": text_step}
            else:
                base["params"] = {}
            steps.append(base)
        if not any(s["kind"] in PHYSICAL for s in steps):
            return None
        start = data.get("start")
        due = None
        if isinstance(start, str) and start.strip():
            due, recurrence, _ = when(_rewrite_after_hour(start.strip()), tz=assistant.tz)
            if recurrence or (due and due < time.time() - 60):
                return None
        return {"due": due, "steps": steps, "label": make_label(steps), "gated": False, "via_llm": True}
    except Exception:
        log.exception("Модель не смогла разобрать составное поручение")
        return None


# ------------------------------------------------------------------ исполнение

class PlanEngine:
    """Планировщик шагов: зависимости, ожидание устройств, восстановление после аварии."""

    POLL_INTERVAL = 15

    def __init__(self, assistant):
        self.a = assistant
        self.store = assistant.store
        self.svc = assistant.svc
        self._poll: dict[int, dict] = {}
        self._lock = asyncio.Lock()

    async def tick(self, now: float) -> None:
        if not self.store.plans_active():
            return
        async with self._lock:
            for plan in self.store.plans_active():
                try:
                    await self._tick_plan(plan, now)
                except Exception:
                    log.exception("Ошибка планировщика составного задания %s", plan["id"])

    async def _tick_plan(self, plan: dict, now: float) -> None:
        device = plan["device"]
        if plan["status"] == "planned":
            if plan["due"] > now:
                return
            self.store.update_plan(plan["id"], device, status="running")
            if now - plan["created"] > 60:
                self.store.enqueue(device, f"Приступаю к заданию: {plan['label']}.", None, now)
            plan["status"] = "running"
        steps = self.store.steps(plan["id"])
        if not steps:
            self.store.update_plan(plan["id"], device, status="done")
            return
        statuses = {s["status"] for s in steps}
        if statuses & {"failed", "unknown"}:
            if plan["status"] != "failed":
                self.store.update_plan(plan["id"], device, status="failed")
            return
        done_ids = {s["id"] for s in steps if s["status"] in ("done", "cancelled")}
        if done_ids == {s["id"] for s in steps}:
            self.store.update_plan(plan["id"], device, status="done")
            self.store.enqueue(device, f"Задание выполнено: {plan['label']}.", None, now)
            return
        for step in steps:
            if step["status"] == "waiting":
                self.a.background_task(("plan-poll", step["id"]), self._poll_step(plan, step, now))
        for step in steps:
            if step["status"] != "pending" or step["due"] > now:
                continue
            deps = json.loads(step["deps"])
            if not all(d in done_ids for d in deps):
                continue
            # Статус фиксируется синхронно, чтобы следующий тик не отправил шаг дважды.
            attempts = (step["attempts"] or 0) + 1
            self.store.update_step(step["id"], status="running", started=now, attempts=attempts)
            running = dict(step, status="running", started=now, attempts=attempts)
            self.a.background_task(("plan-step", step["id"]), self._execute_step(plan, running, now))

    async def _execute_step(self, plan: dict, step: dict, now: float) -> None:
        # Статус running уже зафиксирован планировщиком ДО отправки команды:
        # после аварии шаг не повторяется вслепую.
        device = plan["device"]
        kind, params = step["kind"], json.loads(step["params"])
        try:
            if kind == "vacuum":
                speech = await self.svc.vacuum.execute(VacuumCommand(params.get("room"), params.get("mode", "vacuum"), "clean"))
                if params.get("wait") or step["wait_after"]:
                    self.store.update_step(step["id"], status="waiting", result=speech)
                    self._poll[step["id"]] = {"seen": False, "since": now, "last": 0.0}
                else:
                    self.store.update_step(step["id"], status="done", finished=now, result=speech)
            elif kind == "vacuum_dock":
                speech = await self.svc.vacuum.execute(VacuumCommand(None, "vacuum", "dock"))
                self.store.update_step(step["id"], status="done", finished=now, result=speech)
            elif kind == "lotok":
                speech = await self.svc.lotok.clean()
                ok = speech.startswith(("Начинаю", "Лоток уже"))
                self.store.update_step(step["id"], status="done" if ok else "failed", finished=now, result=speech)
                if not ok:
                    self._report_problem(device, plan, step, speech)
            elif kind == "tv":
                speech = await self.svc.emby.execute(Command("on" if params.get("on") else "off"), device)
                self.store.update_step(step["id"], status="done", finished=now, result=speech)
            elif kind == "music_pause":
                speech = await self.a.action(device, "music_off")
                ok = "пауз" in speech
                self.store.update_step(step["id"], status="done" if ok else "failed", finished=now, result=speech)
                if not ok:
                    self._report_problem(device, plan, step, speech)
            elif kind == "remind":
                delay = float(params.get("delay") or 0)
                jid = self.store.add_job(device, "reminder", params.get("text") or "Пора", now + delay)
                self.store.update_step(step["id"], status="done", finished=now, result=f"job {jid}")
            elif kind == "notify":
                self.store.enqueue(device, params.get("text") or "", None, now)
                self.store.update_step(step["id"], status="done", finished=now)
            elif kind == "wait_vacuum":
                state = await self._vacuum_state()
                if self._docked(state) or state == "idle":
                    self.store.update_step(step["id"], status="done", finished=now, result=f"state {state}")
                else:
                    self.store.update_step(step["id"], status="waiting", result=f"state {state}")
                    self._poll[step["id"]] = {"seen": state == "cleaning", "since": now, "last": 0.0, "wait_only": True}
            else:
                self.store.update_step(step["id"], status="failed", finished=now, result="неизвестный шаг")
        except Exception:
            log.exception("Шаг %s задания %s не выполнен", step["id"], plan["id"])
            self.store.update_step(step["id"], status="failed", finished=now, result="ошибка выполнения")
            self._report_problem(device, plan, step, "Не получилось выполнить шаг. Проверь устройство.")

    def _report_problem(self, device, plan, step, speech):
        self.store.enqueue(device, f"Проблема в задании «{plan['label']}»: {speech}", None, time.time())

    async def _vacuum_state(self) -> str:
        try:
            async with httpx.AsyncClient(timeout=4) as c:
                r = await c.get(self.svc.vacuum.base_url + "/status")
                r.raise_for_status()
                return str(r.json().get("state", "")).lower()
        except (httpx.HTTPError, OSError, ValueError):
            return "unavailable"

    @staticmethod
    def _docked(state: str) -> bool:
        return any(x in state for x in ("charg", "dock", "заряжается"))

    async def _poll_step(self, plan: dict, step: dict, now: float) -> None:
        meta = self._poll.get(step["id"], {"seen": False, "since": now, "last": 0.0})
        if now - meta.get("last", 0) < self.POLL_INTERVAL:
            return
        meta["last"] = now
        self._poll[step["id"]] = meta
        state = await self._vacuum_state()
        waited = now - meta.get("since", now)
        if state == "cleaning":
            meta["seen"] = True
            return
        if state in ("unavailable", "offline", ""):
            if waited > 600:
                self._fail_wait(plan, step, now, "Пылесос не отвечает уже десять минут. Проверь устройство.")
            return
        if state == "error":
            self._fail_wait(plan, step, now, "Пылесос сообщил об ошибке. Проверь приложение Roborock.")
            return
        if meta.get("wait_only"):
            if self._docked(state) or state == "idle":
                self.store.update_step(step["id"], status="done", finished=now, result=f"state {state}")
                self._poll.pop(step["id"], None)
            return
        if self._docked(state) or state == "idle":
            if meta.get("seen"):
                self.store.update_step(step["id"], status="done", finished=now, result=f"state {state}")
                self._poll.pop(step["id"], None)
            elif waited > 300:
                self._fail_wait(plan, step, now, "Пылесос так и не начал уборку.")
            return
        if state == "paused" and waited > 3600:
            self._fail_wait(plan, step, now, "Уборка слишком долго стоит на паузе.")

    def _fail_wait(self, plan, step, now, message):
        self.store.update_step(step["id"], status="failed", finished=now, result=message)
        self._poll.pop(step["id"], None)
        self._report_problem(plan["device"], plan, step, message)

    # ------------------------------------------------------------ управление речью

    def active_plans(self, device: str) -> list[dict]:
        return self.store.plans(device, statuses=("planned", "running", "failed"))

    def status_text(self, device: str) -> str:
        plans = self.active_plans(device)
        if not plans:
            return "Сейчас ничего не выполняется."
        parts = []
        for p in plans:
            steps = self.store.steps(p["id"])
            state = {"planned": "запланировано", "running": "выполняется", "failed": "требует внимания"}.get(p["status"], p["status"])
            cur = next((s for s in steps if s["status"] in ("running", "waiting")), None)
            detail = f", сейчас: {self.describe_step(cur)}" if cur else ""
            parts.append(f"{p['label']} — {state}{detail}")
        return "; ".join(parts) + "."

    def list_text(self, device: str) -> str:
        plans = self.active_plans(device)
        if not plans:
            return ""
        parts = [f"{p['label']} — {self.step_progress(p)}" for p in plans]
        return "Составные задания: " + "; ".join(parts) + "."

    def step_progress(self, plan: dict) -> str:
        steps = self.store.steps(plan["id"])
        done = sum(1 for s in steps if s["status"] in ("done", "cancelled"))
        state = {"planned": "запланировано", "running": f"выполняется, шагов завершено {done} из {len(steps)}",
                 "failed": "остановлено с ошибкой"}.get(plan["status"], plan["status"])
        return state

    @staticmethod
    def describe_step(step: dict) -> str:
        params = step["params"] if isinstance(step["params"], dict) else json.loads(step["params"])
        names = {"vacuum": "уборка " + str(params.get("room") or "всех комнат"),
                 "vacuum_dock": "пылесос на базу", "lotok": "очистка лотка",
                 "tv": "телевизор " + ("включим" if params.get("on") else "выключим"),
                 "music_pause": "музыка на паузу", "remind": "напоминание: " + str(params.get("text") or ""),
                 "notify": "сообщение", "wait_vacuum": "ожидание пылесоса"}
        base = names.get(step["kind"], step["kind"])
        if step["status"] == "waiting":
            return base + " (ждём завершения устройства)"
        return base

def date_only_due(phrase: str, current_due: float, tz: str) -> float | None:
    """«перенеси на завтра» без времени: дата из фразы, час — как у плана."""
    now = datetime.now(ZoneInfo(tz))
    target = None
    for word, offset in (("послезавтра", 2), ("завтра", 1), ("сегодня", 0)):
        if phrase.startswith(word):
            target = now.date() + timedelta(days=offset)
            break
    if target is None:
        weekdays = {"понедельник": 0, "вторник": 1, "среда": 2, "среду": 2, "четверг": 3, "пятницу": 4,
                    "субботу": 5, "воскресенье": 6, "воскресенью": 6}
        for word, wd in weekdays.items():
            if word in phrase:
                offset = (wd - now.weekday()) % 7 or 7
                target = now.date() + timedelta(days=offset)
                break
    if target is None:
        return None
    current = datetime.fromtimestamp(current_due, ZoneInfo(tz))
    due = datetime(target.year, target.month, target.day, current.hour, current.minute, tzinfo=ZoneInfo(tz))
    return due.timestamp() if due.timestamp() > time.time() else None


# ------------------------------------------------------------------ голос

_ORDINALS = {"первый": 1, "второй": 2, "третий": 3, "четвертый": 4, "пятый": 5,
             "шестой": 6, "седьмой": 7, "восьмой": 8, "девятый": 9, "десятый": 10}
_ACTION_WORD = re.compile(r"\b(?:убери|уберись|убирай|прибери|пропылесось|пропылесоси|помой|помыть|вымой|"
                          r"отправь|верни|выключи|включи|поставь|останови|напомни|скажи|сообщи|объяви|"
                          r"почисти|очисти|запусти|начни)\b")
_ROOM_WORD = re.compile(r"(коридор\w*|кабинет\w*|прихож\w+|кухн\w+|спальн\w+|гостин\w+|"
                        r"всю\s+квартиру|все\s+комнаты|везде)")
_COMPOUND_GATE = re.compile(r"(потом|затем|после этого|одновременно|параллельно|когда закончит|когда закончишь|а когда)")


def _canonical_room(word: str) -> str | None:
    word = word.strip().lower()
    if _ROOM_WORD.fullmatch(word) or re.fullmatch(r"(?:в|на)\s+" + _ROOM_WORD.pattern, word):
        word = re.sub(r"^(?:в|на)\s+", "", word)
        if word.startswith(("всю", "все", "везде")):
            return "все"
        return ROOM_ALIASES.get(word)
    return None


def _ordinal(t: str) -> int | None:
    n = spoken_numbers_safe(t)
    if n.isdigit():
        return int(n)
    return _ORDINALS.get(t)


def spoken_numbers_safe(text: str) -> str:
    from .emby_commands import spoken_numbers
    return spoken_numbers(text)


def _find_plan(assistant, device, t, ctx):
    """Целевой план: контекст -> единственный активный -> уточнение."""
    store = assistant.store
    if ctx.get("plan_id"):
        plan = store.plan(ctx["plan_id"], device)
        if plan and plan["status"] in ("planned", "running", "failed"):
            return plan, None
    active = assistant.plans.active_plans(device)
    if len(active) == 1:
        return active[0], None
    if len(active) > 1:
        return None, "plan_choice"
    return None, None


def create_plan(assistant, device, parsed) -> "Reply":
    from .assistant import Reply
    from .assistant_time import say_due
    store = assistant.store
    now = time.time()
    due = parsed.get("due") or now
    label = parsed["label"]
    plan_id = store.add_plan(device, label, due)
    prev = None
    for i, step in enumerate(parsed["steps"]):
        deps = [] if step.get("parallel") or prev is None else [prev]
        prev = store.add_step(plan_id, i, step["kind"], step.get("params"),
                              wait_after=bool(step.get("wait")), deps=deps)
    store.set_context(device, plan_id=plan_id)
    start = "начинаю сейчас" if due <= now + 5 else "начнём " + say_due(due, assistant.tz)
    steps_desc = "; ".join(assistant.plans.describe_step({"kind": s["kind"], "params": s.get("params"), "status": "pending"})
                           for s in parsed["steps"])
    note = " (разобрала моделью)" if parsed.get("via_llm") else ""
    return Reply(f"Записала план{note}: {label}. {start.capitalize()}. Шаги: {steps_desc}.")


async def handle_voice(assistant, device: str, t: str, original: str, ctx: dict):
    """Голосовое управление составными заданиями. None — фраза не про планы."""
    from .assistant import Reply

    store = assistant.store
    engine = assistant.plans

    # продолжение уточнения «какой план?»
    if ctx.get("pending") == "plan_choice":
        number = spoken_numbers_safe(t)
        if not number.isdigit():
            return None
        idx = int(number) - 1
        ids = ctx.get("ids") or []
        if not 0 <= idx < len(ids):
            return Reply("Номера нет в списке. Скажи номер или «отмена».", True)
        plan = store.plan(ids[idx], device)
        if not plan:
            store.set_context(device)
            return Reply("Такого плана уже нет.", True)
        return await _apply_action(assistant, device, plan, ctx.get("action") or {}, ctx.get("args") or {})

    # что выполняется
    if re.fullmatch(r"(?:что|какое|какая|что там)\s+(?:сейчас\s+)?(?:выполняется|в\s+работе|делается|идет|идёт)", t) or \
            re.fullmatch(r"какой\s+шаг\s+сейчас", t) or t == "что по заданиям" or \
            re.fullmatch(r"что\s+(?:там\s+)?с\s+(?:моим|этим|твой)?\s*(?:заданием|планом|уборкой)", t) or \
            re.fullmatch(r"(?:статус|состояние)\s+(?:задания|плана|уборки)", t):
        return Reply(engine.status_text(device))

    # список планов
    if re.search(r"\b(?:план|планы|плана|составн\w+)\b", t) and re.match(r"(?:покажи|какие|что|есть)\b", t):
        text = engine.list_text(device)
        return Reply(text or "Составных заданий нет.")

    # отмена плана
    m = re.fullmatch(r"(?:отмени|удали|выключи|stop|приостанови)\s+(?:план|составное задание|задание)(?:\s+(.+))?", t)
    if m:
        plan, problem = _find_plan(assistant, device, t, ctx)
        if problem == "plan_choice":
            active = assistant.plans.active_plans(device)
            store.set_context(device, pending="plan_choice", ids=[p["id"] for p in active],
                              action={"type": "cancel_plan"})
            return Reply("Какой план отменить? " + "; ".join(f"{i + 1}: {p['label']}" for i, p in enumerate(active)), True)
        if plan is None:
            return Reply("Активных составных заданий нет.") if m.group(1) else None
        return await _apply_action(assistant, device, plan, {"type": "cancel_plan"}, {})

    # отмена шага
    m = re.fullmatch(r"(?:отмени|удали|выкинь|убери)\s+(?:(\d+)|(первый|второй|третий|четвертый|пятый|шестой|седьмой|восьмой|девятый|десятый))?\s*-?(?:й|ой|ю)?\s*шаг(?:а)?(?:\s+(?:плана|задания|уборки)(?:\s+(.+))?)?", t)
    if m:
        ordinal = int(m.group(1)) if m.group(1) else _ORDINALS.get(m.group(2))
        if not ordinal:
            return Reply("Какой шаг отменить? Скажи, например: «отмени второй шаг».", True)
        plan, problem = _find_plan(assistant, device, t, ctx)
        if problem == "plan_choice":
            active = assistant.plans.active_plans(device)
            store.set_context(device, pending="plan_choice", ids=[p["id"] for p in active],
                              action={"type": "cancel_step", "ord": ordinal})
            return Reply("В каком плане отменить шаг? " + "; ".join(f"{i + 1}: {p['label']}" for i, p in enumerate(active)), True)
        if plan is None:
            return None
        return await _apply_action(assistant, device, plan, {"type": "cancel_step", "ord": ordinal}, {})

    # перенос
    m = re.fullmatch(r"перенеси\s+(?:план|задание|уборку)?\s*(?:на|в|через)\s+(.+)", t) or \
        re.fullmatch(r"перенеси\s+(?:план|задание)?\s*(.+?)\s+(?:на|в|через)\s+(.+)", t)
    if m:
        when_text = m.groups()[-1]
        plan, problem = _find_plan(assistant, device, t, ctx)
        if problem == "plan_choice":
            active = assistant.plans.active_plans(device)
            store.set_context(device, pending="plan_choice", ids=[p["id"] for p in active],
                              action={"type": "reschedule", "when": when_text})
            return Reply("Какой план перенести? " + "; ".join(f"{i + 1}: {p['label']}" for i, p in enumerate(active)), True)
        if plan is None:
            return None
        return await _apply_action(assistant, device, plan, {"type": "reschedule", "when": when_text}, {})

    # замена/удаление комнаты в плане
    m = re.fullmatch(r"(?:убери|исключи|выкинь|удали)\s+(" + _ROOM_WORD.pattern + r")\s+из\s+(?:задания|плана|уборки)(?:\s*,\s*(?:а|и)?\s*вместо\s+(?:него|нее|этого|них)?\s*(" + _ROOM_WORD.pattern + r"))?", t)
    if m:
        room = _canonical_room(m.group(1))
        replacement = _canonical_room(m.group(3)) if m.group(3) else None
        plan, problem = _find_plan(assistant, device, t, ctx)
        if problem == "plan_choice":
            active = assistant.plans.active_plans(device)
            store.set_context(device, pending="plan_choice", ids=[p["id"] for p in active],
                              action={"type": "replace_room", "room": room, "replacement": replacement})
            return Reply("В каком плане? " + "; ".join(f"{i + 1}: {p['label']}" for i, p in enumerate(active)), True)
        if plan is None:
            return None
        return await _apply_action(assistant, device, plan,
                                   {"type": "replace_room", "room": room, "replacement": replacement}, {})
    m = re.fullmatch(r"(?:замени|поменяй)\s+(" + _ROOM_WORD.pattern + r")\s+на\s+(" + _ROOM_WORD.pattern + r")\s+в\s+(?:задании|плане|уборке)(?:\s+(.+))?", t)
    if m:
        plan, problem = _find_plan(assistant, device, t, ctx)
        if problem == "plan_choice":
            active = assistant.plans.active_plans(device)
            store.set_context(device, pending="plan_choice", ids=[p["id"] for p in active],
                              action={"type": "replace_room", "room": _canonical_room(m.group(1)),
                                      "replacement": _canonical_room(m.group(2))})
            return Reply("В каком плане? " + "; ".join(f"{i + 1}: {p['label']}" for i, p in enumerate(active)), True)
        if plan is None:
            return None
        return await _apply_action(assistant, device, plan,
                                   {"type": "replace_room", "room": _canonical_room(m.group(1)),
                                    "replacement": _canonical_room(m.group(2))}, {})

    # продолжение после ошибки
    if re.fullmatch(r"продолжи\s+(?:план|задание|уборку)(?:\s+(.+))?", t) or \
            (t in ("продолжи", "возобнови") and ctx.get("plan_id") and
             (store.plan(ctx["plan_id"], device) or {}).get("status") == "failed"):
        plan = store.plan(ctx.get("plan_id", 0), device) if ctx.get("plan_id") else None
        if plan is None:
            failed = [p for p in store.plans(device, statuses=("failed",))]
            plan = failed[-1] if len(failed) == 1 else None
        if plan is None:
            return None
        return await _apply_action(assistant, device, plan, {"type": "resume"}, {})

    # создание составного задания
    gate_words = _COMPOUND_GATE.search(t)
    gate = bool(gate_words) or len(_ACTION_WORD.findall(t)) >= 2 or re.search(r"\bи\s+(?:лоток|пылесос\w*)", t)
    if not gate:
        return None
    parsed = parse_plan(original, now=time.time(), tz=assistant.tz)
    if parsed is None and gate_words:
        # сложная формулировка — модель как парсер намерения, строгий JSON и whitelist
        parsed = await llm_parse(assistant, original)
    if parsed is not None:
        return create_plan(assistant, device, parsed)
    if gate_words:
        return Reply("Не поняла порядок действий. Скажи проще, например: «завтра в восемь убери кухню, "
                     "потом коридор и напомни вынести мусор».", True)
    return None


async def _apply_action(assistant, device, plan, action, ctx) -> str:
    from .assistant import Reply
    from .assistant_time import when
    store = assistant.store
    kind = action.get("type")
    steps = store.steps(plan["id"])
    if kind == "cancel_plan":
        for s in steps:
            if s["status"] in ("pending",):
                store.update_step(s["id"], status="cancelled")
        store.update_plan(plan["id"], device, status="cancelled")
        store.set_context(device)
        return Reply(f"Отменила задание: {plan['label']}.")
    if kind == "cancel_step":
        ordinal = action.get("ord")
        target = steps[ordinal - 1] if ordinal and 0 < ordinal <= len(steps) else None
        if target is None:
            return Reply(f"В этом плане {len(steps)} шагов, шага {ordinal} нет.")
        if target["status"] in ("running", "waiting"):
            return Reply(f"Шаг «{assistant.plans.describe_step(target)}» уже выполняется — отменить его нельзя. "
                         "Дождись завершения или останови устройство вручную.")
        if target["status"] in ("done", "cancelled"):
            return Reply(f"Шаг «{assistant.plans.describe_step(target)}» уже { 'выполнен' if target['status'] == 'done' else 'отменен' }.")
        store.update_step(target["id"], status="cancelled")
        return Reply(f"Отменила шаг: {assistant.plans.describe_step(target)}. Остальные шаги выполняются.")
    if kind == "reschedule":
        if plan["status"] == "running":
            return Reply("Задание уже выполняется — перенести его нельзя. Отмени и создай новое.")
        when_text = action.get("when", "")
        due, recurrence, _ = when(when_text, tz=assistant.tz)
        if not due and not recurrence:
            due = date_only_due(normal(when_text), plan["due"], assistant.tz)
        if not due or recurrence:
            return Reply("Когда перенести? Например: «на завтра» или «на вечер».", True)
        store.update_plan(plan["id"], device, due=due)
        from .assistant_time import say_due
        return Reply(f"Перенесла на {say_due(due, assistant.tz)}.")
    if kind == "replace_room":
        room, replacement = action.get("room"), action.get("replacement")
        target = None
        for s in steps:
            if s["kind"] == "vacuum" and json.loads(s["params"]).get("room") == room and s["status"] == "pending":
                target = s
                break
        if target is None:
            return Reply(f"В задании нет невыполненного шага с комнатой «{room}».")
        if replacement:
            params = json.loads(target["params"])
            params["room"] = replacement
            store.update_step(target["id"], params=params)
            store.update_plan(plan["id"], device,
                              label=re.sub(rf"{room}", replacement, plan["label"], count=1))
            return Reply(f"Заменила: вместо «{room}» буду убирать «{replacement}».")
        store.update_step(target["id"], status="cancelled")
        return Reply(f"Убрала «{room}» из задания. Остальные шаги выполняются.")
    if kind == "resume":
        retried = 0
        for s in steps:
            if s["status"] == "failed":
                store.update_step(s["id"], status="pending", result=None)
                retried += 1
        if not retried:
            return Reply("Ошибок в этом задании нет — все шаги выполнены или отменены.")
        store.update_plan(plan["id"], device, status="running", due=time.time())
        return Reply(f"Продолжаю задание: {plan['label']}. Повторяю неудачные шаги.")
    return Reply(engine_status(assistant, device))


def engine_status(assistant, device) -> str:
    return assistant.plans.status_text(device)
