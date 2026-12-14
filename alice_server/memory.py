"""Долговременная память: явные записи, смысловой поиск, исправления и очистка.

Записи появляются только от явных команд пользователя (голос/панель) — разговор
сам по себе в память не пишется, поэтому приватный режим не нарушается по построению.
Смысловой поиск: локальные эмбеддинги через Ollama (/api/embed); если модель
недоступна, поиск переходит на совпадение по словам, без выдуманных совпадений.
"""
from __future__ import annotations

import json
import logging
import re
import time

import httpx
import numpy as np

log = logging.getLogger("memory")

KINDS = ("fact", "decision", "preference", "movie", "place", "idea", "rejected", "other")
KIND_LABELS = {"fact": "факт", "decision": "решение", "preference": "предпочтение",
               "movie": "кино", "place": "место", "idea": "идея", "rejected": "не показывать",
               "other": "запись"}
SOURCE_LABELS = {"voice": "голос", "panel": "панель", "note": "заметка", "explicit": "голос"}
# «Свежесть» записи для голосового уточнения («нет, в нижнем ящике») и местоименные
# объекты, по которым ничего не удаляется без явного названия.
FRESH_NOTE_TTL_S = 300.0
VAGUE_OBJECTS = frozenset({"", "это", "то", "их", "там", "все", "всё",
                           "это самое", "всё это", "то самое", "наше"})
# «нет, не надо» — отказ, а не коррекция свежей записи.
_CORRECTION_DECLINE_RE = re.compile(r"^(?:не\s+(?:надо|нужно|важно)|ничего|спасибо|потом)$")

_STOP = frozenset("""и в во не что он на с по к от из за у вы то бы был была было будут ему ее её
ей вы мы вас нас мой моя мое мои там тут так как если но или же бы лишь просто бы то есть""".split())


def normalize(text: str) -> str:
    text = text.lower().replace("ё", "е")
    text = re.sub(r"[^a-zа-я0-9]+", " ", text)
    return " ".join(text.split())


def tokens(text: str) -> list[str]:
    return [w for w in normalize(text).split() if w not in _STOP and len(w) > 1]


def _trigrams(word: str) -> set[str]:
    return {word[i:i + 3] for i in range(max(0, len(word) - 2))}


def _common_prefix_len(a: str, b: str) -> int:
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return i


def lexical_score(query: str, row: dict) -> float:
    """0..1 — совпадение по словам (с учителем морфологии) и триграммам."""
    q_tokens, q_tri = tokens(query), set()
    for w in q_tokens:
        q_tri |= _trigrams(w)
    haystack = f"{row['title']} {row.get('body', '')}"
    h_tokens = tokens(haystack)
    if not q_tokens or not h_tokens:
        return 0.0
    h_set = set(h_tokens)
    hits, total = 0.0, len(q_tokens)
    for w in q_tokens:
        if w in h_set:
            hits += 1.0
            continue
        # морфология: общее начало (окончания слов: «дача»/«дачу») или триграммы
        best = 0.0
        for hw in h_set:
            lcp = _common_prefix_len(w, hw)
            if lcp >= 4:
                best = max(best, 0.8)
            elif lcp >= 3 and min(len(w), len(hw)) <= 4:
                best = max(best, 0.7)
            elif lcp == 0 and len(w) >= 5 and len(hw) >= 5:
                inter = len(q_tri & _trigrams(hw))
                if inter:
                    best = max(best, min(0.7, inter / max(1, min(len(q_tri), len(_trigrams(hw))))) * 0.7)
        hits += best
    word_score = hits / total
    dice_a, dice_b = set(q_tokens), h_set
    inter = dice_a & dice_b
    dice = 2 * len(inter) / (len(dice_a) + len(dice_b)) if inter else 0.0
    return max(word_score, dice)


class Embedder:
    """Локальные эмбеддинги через Ollama /api/embed. Отказ -> None (поиск по словам)."""

    def __init__(self, base_url: str, model: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._fail_until = 0.0

    async def embed(self, texts: list[str]) -> np.ndarray | None:
        if not texts:
            return None
        if time.monotonic() < self._fail_until:
            return None
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await client.post(self.base_url + "/api/embed",
                                      json={"model": self.model, "input": texts})
                r.raise_for_status()
                data = r.json().get("embeddings")
                if not isinstance(data, list) or len(data) != len(texts):
                    raise ValueError("unexpected embeddings response")
                return np.asarray(data, dtype=np.float32)
        except Exception:
            self._fail_until = time.monotonic() + 60
            log.warning("эмбеддинги недоступны, поиск по словам", exc_info=True)
            return None


class Memory:
    def __init__(self, store, embedder: Embedder | None = None):
        self.store = store
        self.embedder = embedder

    # ---------------------------------------------------------------- записи
    def add(self, device, kind, title, body="", source="voice", provenance="explicit", meta=None) -> int:
        if kind not in KINDS:
            kind = "other"
        return self.store.add_memory(device, kind, title, body, source, provenance, meta)

    def active(self, device, kinds=None) -> list[dict]:
        return self.store.memories(device, kinds)

    async def embed_row(self, row: dict) -> bool:
        if self.embedder is None:
            return False
        vec = await self.embedder.embed([f"{row['title']}. {row.get('body', '')}".strip()])
        if vec is None or vec.shape[0] != 1:
            return False
        self.store.set_memory_vec(row["id"], self.embedder.model, int(vec.shape[1]),
                                  vec[0].astype(np.float32).tobytes())
        return True

    async def rebuild(self, device=None) -> dict:
        """Перестроить индекс и сверить с исходными записями."""
        if self.embedder is None:
            return {"indexed": 0, "rows": 0, "mismatch": 0, "reason": "эмбеддинги выключены"}
        rows = self.store.memories(device) if device else [dict(r) for r in self.store.db.execute(
            "SELECT * FROM memory WHERE status='active'")]
        indexed = 0
        batch, batch_rows = [], []
        for row in rows:
            batch.append(f"{row['title']}. {row.get('body', '')}".strip())
            batch_rows.append(row)
            if len(batch) >= 32:
                indexed += await self._embed_batch(batch, batch_rows)
                batch, batch_rows = [], []
        if batch:
            indexed += await self._embed_batch(batch, batch_rows)
        total_active = self.store.db.execute("SELECT COUNT(*) FROM memory WHERE status='active'").fetchone()[0]
        vec_count = self.store.memory_vec_count(self.embedder.model)
        return {"indexed": indexed, "rows": total_active, "vec_count": vec_count,
                "mismatch": max(0, total_active - vec_count)}

    async def _embed_batch(self, texts: list[str], rows: list[dict]) -> int:
        vecs = await self.embedder.embed(texts)
        if vecs is None:
            return 0
        done = 0
        for row, vec in zip(rows, vecs):
            self.store.set_memory_vec(row["id"], self.embedder.model, int(vec.shape[0]),
                                      vec.astype(np.float32).tobytes())
            done += 1
        return done

    # ---------------------------------------------------------------- поиск
    async def search(self, device, query: str, kinds=None, limit: int = 5) -> list[dict]:
        """[{row, score, method}] по убыванию; пустой список, если совпадений нет."""
        rows = self.active(device, kinds)
        if not rows:
            return []
        query_norm = normalize(query)
        if not query_norm:
            return []
        lex = [(row, lexical_score(query, row)) for row in rows]
        lex_by_id = {row["id"]: score for row, score in lex}
        scored: dict[int, dict] = {}
        use_vec = False
        if self.embedder is not None:
            model = self.embedder.model
            stored = self.store.memory_vecs(model)
            q_vec = await self.embedder.embed([query])
            if q_vec is not None:
                q = q_vec[0]
                qn = float(np.linalg.norm(q)) or 1.0
                for row in rows:
                    blob = stored.get(row["id"])
                    if blob is None:
                        continue
                    v = np.frombuffer(blob, dtype=np.float32)
                    if v.size == 0:
                        continue
                    vn = float(np.linalg.norm(v)) or 1.0
                    cos = float(np.dot(q, v) / (qn * vn))
                    use_vec = True
                    lex_score = lex_by_id.get(row["id"], 0.0)
                    scored[row["id"]] = {"row": row, "score": 0.75 * max(0.0, cos) + 0.25 * lex_score,
                                         "method": "semantic"}
        for row, score in lex:
            if row["id"] in scored:
                scored[row["id"]]["score"] = max(scored[row["id"]]["score"], 0.6 * score)
                continue
            if score >= 0.45:  # точное совпадение слов без эмбеддингов
                scored[row["id"]] = {"row": row, "score": score, "method": "lexical"}
        if not use_vec:
            for item in scored.values():
                if item["method"] == "semantic":
                    item["score"] *= 0.5
        # Свежие записи слегка поднимаются: «что я говорил вчера» должно находить вчерашнее.
        now = time.time()
        for item in scored.values():
            age_days = max(0.0, (now - item["row"]["created"]) / 86400)
            item["score"] *= 1.0 + 0.15 / (1.0 + age_days)
        threshold = 0.22 if use_vec else 0.45
        results = [item for item in scored.values() if item["score"] >= threshold]
        results.sort(key=lambda item: -item["score"])
        return results[:limit]

    # ---------------------------------------------------------------- исправление и очистка
    def supersede(self, old_row: dict, device, kind, title, body="", source="voice") -> int:
        """Новая версия записи: старая помечается устаревшей, история сохраняется."""
        new_id = self.add(device, kind, title, body, source)
        self.store.update_memory(old_row["id"], device, status="superseded", superseded_by=new_id)
        return new_id

    def forget(self, device, row_id: int) -> bool:
        row = self.store.memory(row_id, device)
        if not row:
            return False
        self.store.delete_memory(row_id, device)
        return True


# ------------------------------------------------------------------ голос

def _stamp(assistant, row: dict) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    d = datetime.fromtimestamp(row["created"], ZoneInfo(assistant.tz))
    return f"{d:%d.%m.%Y %H:%M}"


def _fmt(assistant, row: dict) -> str:
    return f"«{row['title']}» (записано {_stamp(assistant, row)}, источник: {SOURCE_LABELS.get(row.get('source'), 'голос')})"


def _search_reply(assistant, results: list[dict], none_text: str):
    from .assistant import Reply
    if not results:
        return Reply(none_text)
    if len(results) == 1:
        return Reply("Нашла: " + _fmt(assistant, results[0]["row"]) + ".")
    lines = [f"{i + 1}: " + _fmt(assistant, item["row"]) for i, item in enumerate(results)]
    return Reply("Нашла несколько записей. " + "; ".join(lines) + ". Если что-то устарело, скажи «исправь».")


async def handle_voice(assistant, device: str, t: str, ctx: dict | None = None,
                       dialog: str | None = None):
    """Голосовые команды памяти. t — нормализованная фраза; None — фраза не про память."""
    from .assistant import Reply
    from .emby_commands import spoken_numbers

    store = assistant.store
    mem = assistant.memory
    ctx = ctx or {}

    # Уточнение свежей записи: «нет, в нижнем ящике» правит только последнюю запись
    # того же голосового диалога; чужой или просроченный контекст — короткое уточнение.
    if ctx.get("pending") == "memory_fresh":
        m = re.fullmatch(r"(?:нет|наоборот|лучше|точнее|извини|вернее)\b(?:[, ]+(.+))?", t)
        correction = (m.group(1) or "").strip(" ,.") if m else ""
        if correction and _CORRECTION_DECLINE_RE.match(correction):
            correction = ""
        own = ctx.get("dialog")
        if own and own != dialog:
            store.set_context(device)
            ctx = {}
            if correction:
                return Reply("Запись из другого разговора — скажи, что поправить, и я запишу отдельно.", True)
        elif time.time() - float(ctx.get("ts") or 0) > FRESH_NOTE_TTL_S:
            store.set_context(device)
            ctx = {}
            if correction:
                return Reply("Запись устарела — скажи, что поправить, и я запишу отдельно.", True)
        else:
            row = store.memory(ctx.get("id"), device)
            if row and correction:
                new_id = mem.supersede(row, device, row["kind"], correction[:120],
                                       f"{row['title']}: {correction}")
                assistant.remember_background(new_id)
                # Исправленная запись становится свежей: уточнения могут идти подряд.
                if dialog:
                    store.set_context(device, pending="memory_fresh", id=new_id,
                                      dialog=dialog, ts=time.time())
                else:
                    store.set_context(device)
                return Reply(f"Исправила: было «{row['title']}», теперь «{correction}».")
            if not row and correction:
                store.set_context(device)
                return Reply("Свежей записи для исправления нет — скажи, что записать.", True)
            # Не уточнение: фраза идёт дальше обычным маршрутом, контекст сохраняется.

    if ctx.get("pending") == "memory_fix":
        number = spoken_numbers(t)
        ids = ctx.get("ids") or []
        if not number.isdigit() or not 0 < int(number) <= len(ids):
            return None
        row = store.memory(ids[int(number) - 1], device)
        if not row:
            store.set_context(device)
            return Reply("Такой записи уже нет.", True)
        new_id = mem.supersede(row, device, row["kind"], ctx.get("new", row["title"])[:120], ctx.get("new", row["title"]))
        assistant.remember_background(new_id)
        store.set_context(device)
        return Reply(f"Исправила: было «{row['title']}», теперь «{ctx.get('new', '')}».")

    async def save(kind, title, body, source="voice", meta=None):
        jid = mem.add(device, kind, title, body, source=source, meta=meta)
        assistant.remember_background(jid)
        if dialog and (not ctx or ctx.get("pending") == "memory_fresh"):
            store.set_context(device, pending="memory_fresh", id=jid,
                              dialog=dialog, ts=time.time())
        return jid

    # ------------------------------------------------------------ запись
    # ASR ставит запятые («запомни, что ...») — внутренняя пунктуация не ломает разбор.
    m = re.fullmatch(r"(?:запомни факт|запиши в память|запомни)(?:[,:\s]+что)?[,:\s]+(.+)", t)
    if m:
        value = m.group(1).strip(" ,.")
        kind = "decision" if re.match(r"(?:мы )?(?:решили|договорились)", value) else "fact"
        await save(kind, value[:120], value)
        return Reply("Запомнила: " + value + ".")
    m = re.fullmatch(r"(?:мы )?(?:решили|договорились)(?:[,:\s]+что)?[,:\s]+(.+)", t)
    if m:
        value = m.group(1).strip(" ,.")
        await save("decision", value[:120], value)
        return Reply("Записала решение: " + value + ".")
    m = re.fullmatch(r"(?:я )?(?:забраковал|вычеркнул|отменил)\s+фильм\s+(.+)", t) or \
        re.fullmatch(r"фильм\s+(.+?)\s+не\s+(?:понравился|зашел|зашёл|зашел)", t)
    if m:
        title = m.group(1).strip(" ,.")
        await save("movie", f"фильм «{title}»", f"забракован: {title}", meta={"rating": "bad"})
        return Reply(f"Записала: фильм «{title}» не понравился.")
    m = re.fullmatch(r"(?:мне )?понравился\s+фильм\s+(.+)", t)
    if m:
        title = m.group(1).strip(" ,.")
        await save("movie", f"фильм «{title}»", f"понравился: {title}", meta={"rating": "good"})
        return Reply(f"Записала: фильм «{title}» понравился.")
    m = re.fullmatch(r"(?:больше\s+)?не\s+(?:предлагай|упоминай|советуй|рекомендуй)\s+(.+)", t)
    if m:
        value = m.group(1).strip(" ,.")
        await save("preference", f"не предлагать: {value[:80]}", f"не предлагать: {value}", meta={"negative": True})
        return Reply(f"Записала: не буду предлагать «{value}».")
    m = re.fullmatch(r"(?:я\s+)?(?:оставил|положил|убрал|спрятал|поставил|занес)\s+(.+?)\s+(?:в|на)\s+(.+)", t)
    if m:
        thing, place = m.group(1).strip(" ,."), m.group(2).strip(" ,.")
        await save("place", f"{thing} — в {place[:60]}", f"{thing} лежит/стоит в {place}")
        return Reply(f"Записала: {thing} — в {place}.")

    # ------------------------------------------------------------ запросы
    m = re.fullmatch(r"что мы решили(?:\s+насчёт|\s+про|\s+о)?\s*(.*)", t)
    if m is not None:
        topic = m.group(1).strip()
        rows = mem.active(device, kinds=["decision"])
        if topic:
            results = [r for r in rows if lexical_score(topic, r) >= 0.3] or \
                (await mem.search(device, topic, kinds=["decision"], limit=3))
            if not results:
                return Reply(f"Про «{topic}» решений не записано.")
            if isinstance(results[0], dict) and "row" in results[0]:
                return _search_reply(assistant, results, "")
            return Reply("Решения по «" + topic + "»: " + "; ".join(_fmt(assistant, r) for r in results[:5]) + ".")
        if not rows:
            return Reply("Решений пока не записано. Скажи, например: «мы решили купить полку».")
        return Reply("Записанные решения: " + "; ".join(_fmt(assistant, r) for r in rows[-8:]) + ".")
    if re.fullmatch(r"(?:какой|какие)\s+фильм\w*\s+я\s+(?:забраковал|вычеркнул|не понравился)|что я забраковал", t):
        rows = [r for r in mem.active(device, kinds=["movie"]) if json.loads(r.get("meta") or "{}").get("rating") == "bad"]
        return Reply("Забракованных фильмов нет." if not rows else
                     "Забраковал: " + "; ".join(r["title"] for r in rows[-5:]) + ".")
    if re.fullmatch(r"что я просил не предлагать|что не предлагать|мои запреты", t):
        rows = [r for r in mem.active(device, kinds=["preference"])]
        return Reply("Запретов нет." if not rows else "Не предлагаю: " + "; ".join(r["title"] for r in rows) + ".")
    m = re.fullmatch(r"(?:продолжим|давай продолжим|вернемся)\s+идею(?:\s+с|\s+про)?\s*(.+)|что я думал(?:\s+про|\s+насчёт)?\s*(.+)", t)
    if m:
        topic = (m.group(1) or m.group(2) or "").strip()
        results = await mem.search(device, topic, kinds=["idea", "other", "fact"], limit=4) if topic else []
        notes = [r for r in store.items(device, "note") if topic and topic in normalize(r["title"])]
        if not results and not notes:
            return Reply(f"Про «{topic}» ничего не записано." if topic else "Идей не записано.")
        parts = [_fmt(assistant, item["row"]) for item in results]
        parts += [f"заметка «{n['title']}» от {_stamp(assistant, n)}" for n in notes[:3]]
        return Reply("По этой теме: " + "; ".join(parts) + ".")
    m = re.fullmatch(r"что ты помнишь(?:\s+про|\s+о)?\s+(.+)", t)
    if m:
        results = await mem.search(device, m.group(1).strip(), limit=5)
        return _search_reply(assistant, results, f"Про «{m.group(1).strip()}» ничего не записано.")
    m = re.fullmatch(r"(?:а\s+|ну\s+)?(?:где|куда)\s+(?:лежит|лежат|я положил|я положила|я убрал|я убрала|мой|моя|мои)?\s*(.+)", t)
    if m:
        query = m.group(1).strip()
        if query:
            results = await mem.search(device, query, kinds=["place", "fact"], limit=3)
            if results:
                return _search_reply(assistant, results, "")
            legacy = [r for r in store.items(device, "note") if query and query in normalize(r["title"])]
            if legacy:
                return Reply("Из заметок: " + "; ".join(r["title"] for r in legacy[-3:]) + ".")
            return Reply(f"Про «{query}» ничего не записано.")
        return None

    # ------------------------------------------------------------ исправление и очистка
    m = re.fullmatch(r"(?:исправь|обнови|замени)\s+(?:память|запись|факт)\s*:?\s*(.+?)\s+(?:на|теперь)\s+(.+)", t)
    variant = 1
    if m is None:
        m = re.fullmatch(r"(?:исправь|обнови)\s*:\s*(.+?)\s+(?:на|теперь)\s+(.+)", t)
        variant = 2
    if m:
        old_part, new_part = m.group(1).strip(" ,."), m.group(2).strip(" ,.")
        new_title = new_part[:120] if variant == 1 else f"{old_part} теперь {new_part}"[:120]
        number = spoken_numbers(old_part)
        rows = mem.active(device)
        if number.isdigit() and 0 < int(number) <= len(rows):
            row = rows[int(number) - 1]
            new_id = mem.supersede(row, device, row["kind"], new_title, new_title)
            assistant.remember_background(new_id)
            return Reply(f"Исправила: было «{row['title']}», теперь «{new_part}».")
        candidates = await mem.search(device, old_part, limit=6)
        exact = [c for c in candidates if lexical_score(old_part, c["row"]) >= 0.45] or candidates
        if len(exact) == 1:
            row = exact[0]["row"]
            new_id = mem.supersede(row, device, row["kind"], new_title, new_title)
            assistant.remember_background(new_id)
            return Reply(f"Исправила: было «{row['title']}», теперь «{new_part}».")
        if len(exact) > 1:
            store.set_context(device, pending="memory_fix", ids=[c["row"]["id"] for c in exact], new=new_part, original=t)
            return Reply("Какая запись? " + "; ".join(f"{i + 1}: {c['row']['title']}" for i, c in enumerate(exact[:5])), True)
        await save("fact", new_title, new_title)
        return Reply("Такой записи не нашла — записала как новую: " + new_part + ".")
    m = re.fullmatch(r"забудь(?:\s+то)?, что я говорил(?:\s+про|\s+о)?\s*(.+)|забудь\s+(?:что\s+|наш разговор про\s+|про\s+)?(.+)", t)
    if m:
        topic = (m.group(1) or m.group(2) or "").strip()
        if topic in VAGUE_OBJECTS:
            return Reply("Что именно забыть? Назови запись — например «забудь корм».", True)
        results = await mem.search(device, topic, limit=10)
        if not results:
            return Reply(f"Про «{topic}» ничего не записано — стирать нечего.")
        for item in results:
            mem.forget(device, item["row"]["id"])
        return Reply(f"Забыла {len(results)}: " + "; ".join(item["row"]["title"] for item in results[:5]) + ".")
    m = re.fullmatch(r"удали из памяти(?:\s+номер)?\s*(.+)", t)
    if m:
        if m.group(1).strip() in VAGUE_OBJECTS:
            return Reply("Что именно удалить? Назови запись.", True)
        number = spoken_numbers(m.group(1))
        rows = mem.active(device)
        if number.isdigit() and 0 < int(number) <= len(rows):
            row = rows[int(number) - 1]
            mem.forget(device, row["id"])
            return Reply("Удалила: " + row["title"] + ".")
        results = await mem.search(device, m.group(1).strip(), limit=10)
        if not results:
            return Reply("Такой записи в памяти нет.")
        for item in results:
            mem.forget(device, item["row"]["id"])
        return Reply(f"Удалила {len(results)} записей по запросу.")
    if t in ("очисти память", "удали всю память", "очисти всю память обо мне"):
        rows = mem.active(device)
        for row in rows:
            mem.forget(device, row["id"])
        return Reply(f"Явная память очищена ({len(rows)} записей).")
    if re.fullmatch(r"(?:перестрой|проверь|обнови)\s+(?:индекс\s+)?памяти|перестрой память|проверь память", t):
        report = await mem.rebuild(device)
        if report.get("reason"):
            return Reply("Индекс памяти сейчас не перестроить: " + report["reason"] + ". Записи целы, поиск работает по словам.")
        if report["mismatch"]:
            return Reply(f"Перестроила индекс: {report['indexed']} записей, но {report['mismatch']} без эмбеддинга. Повтори команду позже.")
        return Reply(f"Индекс памяти проверен: {report['rows']} записей, расхождений нет.")
    if re.fullmatch(r"(?:покажи|что ты)\s+(?:мою\s+)?память|что ты помнишь обо мне|моя память|покажи память", t):
        rows = mem.active(device)
        if not rows:
            return Reply("В долговременной памяти пока ничего нет.")
        return Reply("Я помню: " + "; ".join(f"{i + 1}: [{KIND_LABELS.get(r['kind'], r['kind'])}] {r['title']}"
                                              for i, r in enumerate(rows[-12:])) + ".")
    return None