"""Диалог с LLM через OpenAI-совместимый Chat Completions API.

Ответ режется на фразы по знакам препинания, чтобы озвучка начиналась с первой фразы,
пока модель ещё пишет остальное.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .agent import STAY_SILENT
from .config import ROOT, LlmCfg
from .reply_marks import in_open_mark, split_mark

_TOOL_MARKUP_RE = re.compile(r"｜DSML｜|<tool_call|<\|tool", re.I)
_THINK_RE = re.compile(r"^\s*<think>.*?(?:</think>|\Z)", re.S)
TOOL_MARKUP_REPLY = "Не получилось, повтори, пожалуйста."

log = logging.getLogger("llm")

_MD_RE = re.compile(r"[*_#`>|]+")
_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
# конец фразы: . ! ? … ; или перевод строки, за которыми пробел/конец
_SENT_END = re.compile(r"([.!?…;]+[»\")]*|\n)(\s+|$)")
_SOFT_END = re.compile(r"[,:—–](\s+)")


def clean_for_speech(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)  # markdown-ссылки
    text = _MD_RE.sub("", text)
    text = re.sub(r"^\s*([-•]|\d+[.)])\s+", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


class SentenceSplitter:
    """Копит поток токенов и отдаёт законченные фразы."""

    def __init__(self, first_min: int = 12, soft_max: int = 120) -> None:
        self.buf = ""
        self.first_min = first_min  # первая фраза может быть короткой — быстрее старт озвучки
        self.soft_max = soft_max  # длинную фразу без точки режем по запятой
        self.count = 0

    def feed(self, chunk: str) -> list[str]:
        self.buf += chunk
        out = []
        while True:
            need = self.first_min if self.count == 0 else 2
            cut = next((
                m.end() for m in _SENT_END.finditer(self.buf)
                if len(self.buf[:m.end()].strip()) >= need
                and (m.group(1) != "\n" or not in_open_mark(self.buf[:m.start()]))
            ), None)
            if cut is None and len(self.buf) > self.soft_max:
                soft = [s for s in _SOFT_END.finditer(self.buf) if s.end() >= 30]
                if soft:
                    cut = soft[-1].end()
            if cut is None:
                break
            sentence = self.buf[:cut].strip()
            self.buf = self.buf[cut:]
            if sentence:
                out.append(sentence)
                self.count += 1
        return out

    def flush(self) -> list[str]:
        rest, self.buf = self.buf.strip(), ""
        return [rest] if rest else []


class Dialog:
    def __init__(self, cfg: LlmCfg, tz: str = "Europe/Moscow") -> None:
        self.cfg = cfg
        self.tz = tz
        self._history: dict[str, list[dict]] = {}
        self._last: dict[str, float] = {}
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(cfg.timeout_s, connect=10))
        self._extra_ok = True  # сервер принимает доп. поля (reasoning и т.п.)
        self._prompt_mtime: float | None = None
        self._prompt_text = ""

    def reset(self, key: str) -> None:
        self._history.pop(key, None)

    def _system_prompt(self) -> str:
        """Промпт из файла (перечитывается при изменении) или из конфига."""
        path = Path(self.cfg.system_prompt_file)
        if not path.is_absolute():
            path = ROOT / path
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return self.cfg.system_prompt
        if mtime != self._prompt_mtime:
            self._prompt_text = path.read_text(encoding="utf-8-sig").strip()
            self._prompt_mtime = mtime
            log.info("Системный промпт загружен из %s", path)
        return self._prompt_text or self.cfg.system_prompt

    def _messages(self, key: str, text: str) -> list[dict]:
        if time.time() - self._last.get(key, 0) > self.cfg.history_ttl_s:
            self._history[key] = []
        hist = self._history.setdefault(key, [])
        dt = datetime.now(ZoneInfo(self.tz))
        now = f"{_WEEKDAYS[dt.weekday()]}, {dt:%d.%m.%Y %H:%M}"
        system = f"{self._system_prompt()}\nТекущие дата и время: {now} ({self.tz})."
        return [{"role": "system", "content": system}, *hist, {"role": "user", "content": text}]

    def _remember(self, key: str, text: str, answer: str) -> None:
        answer, _ = split_mark(answer)
        if not answer:
            return
        hist = self._history.setdefault(key, [])
        hist += [{"role": "user", "content": text}, {"role": "assistant", "content": answer}]
        del hist[: max(0, len(hist) - 2 * self.cfg.history_turns)]
        self._last[key] = time.time()

    async def _post(self, url: str, body: dict, headers: dict) -> httpx.Response:
        async def fetch():
            return await self._client.post(url, json=body, headers=headers)

        if self.cfg.hedge_after_s <= 0:
            return await fetch()

        primary = asyncio.create_task(fetch())
        tasks = [primary]
        try:
            done, _ = await asyncio.wait(tasks, timeout=self.cfg.hedge_after_s)
            if primary in done:
                return primary.result()
            tasks.append(asyncio.create_task(fetch()))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            return next(task for task in tasks if task in done).result()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _tokens(self, messages: list[dict]) -> AsyncIterator[str]:
        body: dict = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
        }
        using_extra = self._extra_ok and bool(self.cfg.extra_body)
        if using_extra:
            body.update(self.cfg.extra_body)
        body["stream"] = self.cfg.stream
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.cfg.api_key or os.environ.get('GROQ_API_KEY', 'none')}"}
        if not self.cfg.stream:
            r = await self._post(url, body, headers)
            if r.status_code == 400 and using_extra:
                self._disable_extra(r.text)
                async for token in self._tokens(messages):
                    yield token
                return
            if r.status_code >= 400:
                raise RuntimeError(f"LLM HTTP {r.status_code}: {r.text[:300]}")
            try:
                data = r.json()
            except ValueError as exc:
                raise RuntimeError(f"LLM: не JSON в ответе: {r.text[:200]}") from exc
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            if content := msg.get("content"):
                yield content
            return

        async with self._client.stream("POST", url, json=body, headers=headers) as r:
            if r.status_code == 400 and using_extra:
                self._disable_extra((await r.aread()).decode(errors="replace"))
                async for t in self._tokens(messages):
                    yield t
                return
            if r.status_code >= 400:
                raise RuntimeError(f"LLM HTTP {r.status_code}: {(await r.aread()).decode(errors='replace')[:300]}")
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    delta = json.loads(data)["choices"][0].get("delta") or {}
                except (ValueError, KeyError, IndexError):
                    continue
                if delta.get("content"):  # reasoning_content и т.п. пропускаем
                    yield delta["content"]

    def _disable_extra(self, error: str) -> None:
        log.warning("Сервер не принял extra_body (%s), повторяю без него: %.200s", list(self.cfg.extra_body), error)
        self._extra_ok = False

    async def _complete(self, messages: list[dict], tools: list[dict], tool_choice: str = "auto") -> dict:
        body = {
            "model": self.cfg.model, "messages": messages, "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens, "stream": False, "tools": tools, "tool_choice": tool_choice,
        }
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.cfg.api_key or os.environ.get('GROQ_API_KEY', 'none')}"}
        for attempt in (1, 2):
            using_extra = self._extra_ok and bool(self.cfg.extra_body)
            try:
                payload = {**self.cfg.extra_body, **body} if using_extra else body
                response = await self._client.post(url, json=payload, headers=headers)
                if response.status_code == 400 and using_extra:
                    self._disable_extra(response.text)
                    response = await self._client.post(url, json=body, headers=headers)
                if response.status_code >= 400:
                    raise RuntimeError(f"LLM HTTP {response.status_code}: {response.text[:300]}")
                return (response.json().get("choices") or [{}])[0].get("message") or {}
            except (httpx.TimeoutException, httpx.ReadError) as exc:
                if attempt == 2:
                    raise
                log.warning("Шлюз LLM не ответил, повторяю запрос: %r", exc)
                await asyncio.sleep(0.5)

    async def stream_tools(
        self, key: str, text: str, tools: list[dict], execute: Callable[[str, dict], Awaitable[str]],
        extra_system: str = "", max_rounds: int = 5,
        played: Callable[[], str | None] | None = None,
    ) -> AsyncIterator[str]:
        """Выполняет вызовы инструментов до лимита и отдаёт фразы финального ответа."""
        messages = self._messages(key, text)
        if extra_system:
            messages[0]["content"] += "\n" + extra_system
        allowed = {tool["function"]["name"] for tool in tools}

        for round_no in range(1, max_rounds + 1):
            reply = await self._complete(messages, tools)
            calls = reply.get("tool_calls") or []
            if not calls:
                break
            if STAY_SILENT in allowed and any(
                (call.get("function") or {}).get("name") == STAY_SILENT for call in calls
            ):
                await execute(STAY_SILENT, {})
                return
            messages.append({"role": "assistant", "content": reply.get("content") or "", "tool_calls": calls})
            for call in calls:
                function = call.get("function") or {}
                name = function.get("name")
                raw = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    args = None
                log.info("Раунд %d. Инструмент: %s", round_no, name)
                if name in allowed and isinstance(args, dict):
                    result = await execute(name, args)
                    if played is not None and (label := played()):
                        self.remember_played(key, text, label)
                        return
                else:
                    result = "неизвестный инструмент или неверные аргументы"
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        else:
            reply = await self._complete(messages, tools, tool_choice="none")

        content = reply.get("content") or ""
        if _TOOL_MARKUP_RE.search(content) or reply.get("tool_calls"):
            log.warning("Модель вернула вызов инструмента вместо финального ответа")
            yield TOOL_MARKUP_REPLY
            return

        splitter = SentenceSplitter()
        full = []
        for phrase in (*splitter.feed(_THINK_RE.sub("", content)), *splitter.flush()):
            if sentence := clean_for_speech(phrase):
                full.append(sentence)
                yield sentence
        self._remember(key, text, " ".join(full))

    def remember_played(self, key: str, text: str, label: str) -> None:
        self._remember(key, text, f"(включено: {label})")

    async def stream(self, key: str, text: str) -> AsyncIterator[str]:
        """Отдаёт фразы ответа по мере генерации (уже очищенные для озвучки)."""
        if self.cfg.base_url == "echo":  # отладка без LLM
            for s in (f"Вы сказали: {text}", "Это тестовый ответ."):
                yield s
            return
        t0 = time.monotonic()
        splitter = SentenceSplitter()
        full: list[str] = []
        state, pending = "start", ""  # вырезаем <think>…</think> в начале ответа на лету
        async for tok in self._tokens(self._messages(key, text)):
            if state != "normal":
                pending += tok
                head = pending.lstrip()
                if state == "start":
                    if head.startswith("<think>"):
                        state = "think"
                    elif head and not "<think>".startswith(head):
                        state, tok = "normal", pending
                if state == "think":
                    if "</think>" not in pending:
                        continue
                    state, tok = "normal", pending.split("</think>", 1)[1]
                if state != "normal":
                    continue
            for s in splitter.feed(tok):
                s = clean_for_speech(s)
                if s:
                    if not full:
                        log.info("LLM первая фраза через %.2fs", time.monotonic() - t0)
                    full.append(s)
                    yield s
        for s in splitter.flush():
            s = clean_for_speech(s)
            if s:
                full.append(s)
                yield s
        answer = " ".join(full)
        log.info("LLM %.2fs: %r -> %r", time.monotonic() - t0, text, answer)
        if answer:
            self._remember(key, text, answer)
