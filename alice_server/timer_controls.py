"""Resolve one timer command against a snapshot. Never replay a user's sentence as a new command."""
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo
import hashlib
import re

from . import schedule_followup
from .assistant_time import interval_from, normal, say_due, say_duration
from .intents import _number, _plural

_TIMER = re.compile(r"\bтаймер(?:а|у|е|ом|ы|ов|ам|ами|ах)?\b")
_LIST = re.compile(r"(?:(?:покажи|какие|перечисли|назови|прочитай|мои|список)(?: у меня| активные| все| сейчас)? "
                   r"таймер(?:ы|ов)(?: у меня| сейчас)?|сколько(?: еще| времени)? осталось на таймерах)")
_NEXT = re.compile(r"(?:какой таймер (?:сработает|прозвенит|закончится) (?:первым|раньше(?: всех)?)|"
                   r"сколько(?: еще| времени)? осталось до (?:ближайшего|следующего) таймера|"
                   r"(?:(?:когда|во сколько|через сколько)(?: сработает| прозвенит| закончится)? |какой |назови )?"
                   r"(?:ближайший|следующий) таймер)")
_PAUSED = re.compile(r"(?:(?:покажи|какие|назови|перечисли)(?: у меня)? )?таймеры(?: сейчас)? на паузе|"
                     r"покажи приостановленные таймеры")
_RUNNING = re.compile(r"какие таймеры(?: сейчас)? (?:идут|работают)|"
                      r"(?:покажи|перечисли|какие) (?:работающие|активные|запущенные) таймеры")
_RUNNING_GROUP = r"все (?:(?:работающие|активные|запущенные) )?таймеры"
_PAUSE_ALL = re.compile(r"(?:приостанови|поставь на паузу) " + _RUNNING_GROUP
                        + r"|(?:поставь )?" + _RUNNING_GROUP + " на паузу")
_RESUME_ALL = re.compile(r"(?:продолжи|продолжай|возобнови|сними с паузы) все таймеры|сними все таймеры с паузы|"
                         r"(?:продолжи|продолжай|возобнови|запусти) все (?:приостановленные таймеры|таймеры на паузе)")
# Direct object, dative, and prepositional/genitive stems.
_GROUPS = (
    ("active", r"(?:все (?:работающие|активные|запущенные) таймеры|каждый (?:работающий|активный|запущенный) таймер)",
     r"(?:всем (?:работающим|активным|запущенным) таймерам|каждому (?:работающему|активному|запущенному) таймеру)",
     r"всех (?:работающих|активных|запущенных) таймер{}"),
    ("paused", r"(?:все приостановленные таймеры|каждый приостановленный таймер)",
     r"(?:всем приостановленным таймерам|каждому приостановленному таймеру)", "всех приостановленных таймер{}"),
    ("paused", r"(?:все таймеры|каждый таймер) на паузе", r"(?:всем таймерам|каждому таймеру) на паузе", "всех таймер{} на паузе"),
    ("", r"(?:все таймеры|каждый таймер)", r"(?:всем таймерам|каждому таймеру)", "всех таймер{}"),
)
_FILTERS = ("next", "last", "running", "paused")
_ALARM = re.compile(r"(?:(?:когда|во сколько|на сколько|через сколько)(?: у меня)?"
                    r"(?: сработает| зазвонит| прозвенит| стоит| установлен| заведен| поставлен)?"
                    r"(?: мой| ближайший| следующий)? будильник|"
                    r"сколько(?: еще| времени)? осталось до(?: ближайшего| следующего)? будильника|"
                    r"(?:(?:назови|покажи) )?(?:ближайший|следующий) будильник)")
_REMINDER = re.compile(r"(?:(?:когда|какое|во сколько|через сколько)(?: у меня)? |назови |покажи )?"
                       r"(?:ближайшее|следующее) напоминание|"
                       r"сколько(?: еще| времени)? осталось до (?:ближайшего|следующего) напоминания")
_COUNT = re.compile(r"сколько(?: сейчас| у меня| активных| всего){0,3} таймеров(?: осталось| работает| запущено)?")
_READ = re.compile(r"(?:сколько(?: еще| там| времени){0,2} осталось|осталось сколько(?: времени)?|что осталось)"
                   r"(?: (?:до конца|у|по|на|для))?(?: (.+))?")
_DUE = re.compile(r"(?:(?:когда|во сколько) (?:закончится|сработает|прозвенит|истечет)|"
                  r"(?:на|в) какое время (?:поставлен|установлен|заведен)) (.+)")
_CANCEL = re.compile(r"(?:отмени|удали|выключи|останови) (.+)")
_PAUSE = re.compile(r"(?:(?:приостанови|пауза|поставь на паузу) (.+)|поставь (.+) на паузу|(таймер(?: .+)?) на паузу)")
_RESUME = re.compile(r"(?:продолжи|возобнови|сними с паузы) (.+)|сними (.+) с паузы")
_CHANGE = re.compile(r"(добавь|прибавь|продли|увеличь|сократи|уменьши|убавь|убери) (.+)")
_UNCERTAIN = re.compile(r'[?«»"“”„…]|\.{2,}|\b(?:либо|или|если|не|нет|передумала?|отбой|стоп|кроме|хотя)\b', re.I)
_REFUSE = "Таймеры не меняла. Назови действие и один таймер."
_CHANGED = "Список таймеров изменился. Повтори команду целиком."
_ORDINALS = ("перв", "втор", "трет", "четверт", "пят", "шест", "седьм", "восьм", "девят", "десят")
_NUMBERS = {stem + suffix: i for i, stem in enumerate(_ORDINALS, 1)
            for suffix in (("ий", "ьем", "ьему", "ьего") if i == 3 else ("ый", "ой", "ом", "ому", "ого"))}
_NUMBERS.update({_number(i): i for i in range(1, 11)})


@dataclass(frozen=True)
class Request:
    action: str
    target: str = ""
    delta: float = 0
    label: str = ""


_RENAME = re.compile(r"переименуй (таймер .+?|[^ ]+ таймер) (?:в|на) (.+)|"
                     r"назови ([^ ]+ таймер|таймер номер [^ ]+) (.+)")
_RESERVED = re.compile(r"\b(?:таймер\w*|номер|вариант|все\w*|стоп|отмена|пауз[аыуе]|назад|дальше|"
                       r"еще|да|нет|только|который|новое|название|на|в|под|для|до|или|и|а|но|тогда|потом|"
                       r"скажи|покажи|включи|выключи|удали|отмени|продли|поставь|переименуй|назови|добавь|"
                       r"останови|напомни|продолжи|приостанови|возобнови|запусти|сними|лучше|пожалуйста)\b")


def valid_label(label):
    return (len(label) <= 48 and re.fullmatch(r"[а-яa-z]+(?:[ -][а-яa-z]+){0,2}", label)
            and not _RESERVED.search(label) and not _UNCERTAIN.search(label)
            and not any(word in _NUMBERS for word in label.split()))


def _name_options(label):
    # A genitive can sound like a plural. Do not silently replace a new name.
    if re.fullmatch(r"[а-я]{2,}(?:[гкхшщжч]и|[бвдзлмнпрстфц]ы)", label):
        other = label[:-1] + "а"
        if valid_label(other):
            return other, label
    return ()


def _ask_name(store, device, dialog, now, jobs, target, options):
    from .assistant import Reply
    if not dialog:
        return Reply("Уточни номер таймера и новое имя командой «переименуй».")
    store.set_context(device, pending="timer_choice", action="name_choice", dialog=dialog,
                      ts=now, snapshot=_signature(jobs), target=target, options=options)
    return Reply(f"Как назвать таймер, «{options[0]}» или «{options[1]}»? Скажи нужное слово.", True)


def _seconds(body):
    body = body.removeprefix("еще ").removeprefix("на ")
    if re.search(r"[-−]|\bминус\b", body):
        return None
    seconds, rest = interval_from("через " + body)
    return seconds if seconds and not rest.strip() else None


def _group_shift(verb, body):
    # Both word orders require an explicit group and a complete interval.
    # An exception, a range, or a second action invalidates the whole phrase.
    subtract = verb in ("сократи", "уменьши", "убавь", "убери")
    # Spoken «у всех таймеров» can lose its case ending in ASR. The
    # determiner, timer noun, operation and interval must still be explicit.
    body = body.replace("у каждого таймера", "у всех таймеров")
    for status, direct, dative, other in _GROUPS:
        extra = "у " + other.format("(?:ов|ах)") if subtract else r"(?:ко? )?" + dative
        target = rf"(?:{direct}|на {other.format('ах')}|{extra})"
        match = re.fullmatch(target + r" (.+)|(.+?) " + target, body)
        if not match:
            continue
        amount = match[1] or match[2]
        each = re.sub(r"^(?:на )?по ", "", amount)
        if each != amount:
            amount = {"минуте": "минуту", "секунде": "секунду", "часу": "час"}.get(each, each)
        if not re.search(r"\b(?:не|или|либо|кроме|минус)\b|\bи$", amount):
            if seconds := _seconds(amount):
                return Request("shift_all", status, delta=-seconds if subtract else seconds)
    return Request("clarify")


def correct_dative(text):
    """Only recover «таймерам» when both quantifiers and a complete interval agree."""
    if "таймером" not in text.lower() or _UNCERTAIN.search(text):
        return text
    fixed = re.sub(r"(?<=\bвсем )таймером\b", "таймерам", text, flags=re.I)
    if fixed != text and (m := _CHANGE.fullmatch(normal(fixed))):
        if re.search(r"\bпо ", m[2]) and _group_shift(*m.groups()).action == "shift_all":
            return fixed
    return text


def _change(verb, body):
    # The interval must be contiguous and complete, so a choice number is never added to it.
    sign = -1 if verb in ("сократи", "уменьши", "убавь", "убери") else 1
    if m := re.fullmatch(r"(.+?) (?:к|ко|с|у) (.+)", body):
        seconds = _seconds(m[1])
        if seconds:
            return Request("shift", m[2], sign * seconds)
    words = re.sub(r"^(?:к|ко|у) ", "", body).split()
    for i in range(max(1, len(words) - 12), len(words)):
        if seconds := _seconds(" ".join(words[i:])):
            return Request("shift", " ".join(words[:i]), sign * seconds)
    return None


def _parse(t, offered):
    if re.fullmatch(r"какой таймер (?:сработает|прозвенит|закончится) (?:последним|позже всех)|"
                    r"(?:когда|во сколько|через сколько) (?:сработает|прозвенит|закончится) последний таймер|"
                    r"сколько(?: времени)? осталось до последнего таймера", t):
        return Request("last")
    if re.fullmatch(r"сколько(?: времени)? осталось (?:на каждом таймере|у каждого таймера|на всех таймерах)", t):
        return Request("list")
    if re.fullmatch(r"сколько(?: сейчас| у меня)? (?:работающих|запущенных) таймеров|сколько таймеров (?:идут|работают)", t):
        return Request("count", "running")
    if re.fullmatch(r"сколько(?: сейчас| у меня)? приостановленных таймеров", t):
        return Request("count", "paused")
    if _ALARM.fullmatch(t):
        return Request("alarm")
    if _REMINDER.fullmatch(t):
        return Request("reminder")
    # A misheard prohibition must never be treated as an affirmative command.
    if re.fullmatch(r"нет меня (?:все )?таймер(?:ы|а)?(?: .+)?", t):
        return Request("clarify")
    for pattern, action in ((_NEXT, "next"), (_PAUSED, "paused"), (_RUNNING, "running"),
                            (_PAUSE_ALL, "pause_all"), (_RESUME_ALL, "resume_all")):
        if pattern.fullmatch(t):
            return Request(action)
    # A qualifier, self-correction or incomplete group instruction must never
    # become a new timer, a single named timer or a player command.
    if re.match(r"^(?:поставь(?: на паузу)?|приостанови|продолж[иу]|продолжай|возобнови|запусти|сними(?: с паузы)?) "
                r"(?:все )?(?:(?:приостановленные|активные|запущенные|работающие) )?таймеры\b", t):
        return Request("clarify")
    if _LIST.fullmatch(t):
        return Request("list")
    if re.fullmatch(r"сколько(?: сейчас| у меня)? таймеров(?: сейчас)? на паузе", t):
        return Request("count", "paused")
    if _COUNT.fullmatch(t):
        running = "активных" in t.split() or t.endswith((" работает", " запущено"))
        return Request("count", "running" if running else "")
    has_timer = _TIMER.search(t)
    if not has_timer and not offered:
        return None
    if m := _RENAME.fullmatch(t):
        target, label = m[1] or m[3], m[2] or m[4]
        if (not _target(target) or not valid_label(label)
                or (m[3] and not _ordinal(_target(target)))):
            return Request("clarify")
        return Request("rename", target, label=label)
    if t.startswith("переименуй "):
        return Request("clarify")
    if m := re.fullmatch(r"(?:как называется|как назван|какое название у|назови имя) (.+)", t):
        return Request("name", m[1])
    if re.fullmatch(r"(?:отмени|удали|выключи) все таймеры", t):
        return Request("all")
    if m := _READ.fullmatch(t):
        return Request("read", m[1] or "")
    if m := _DUE.fullmatch(t):
        return Request("due", m[1])
    if m := re.fullmatch(r"(таймер(?: .+?)?) сколько(?: еще| времени)? осталось", t):
        return Request("read", m[1])
    if m := _CANCEL.fullmatch(t):
        return Request("cancel", m[1])
    if m := _RESUME.fullmatch(t):
        return Request("resume", m[1] or m[2])
    if m := _PAUSE.fullmatch(t):
        return Request("pause", m[1] or m[2] or m[3])
    if m := _CHANGE.fullmatch(t):
        if t.startswith(("добавь в ", "добавь дело ", "добавь заметку ")):
            return None
        if re.search(r"\b(?:все|всем|всех|каждый|каждому|каждого) (?:\w+ )?таймер(?:ы|ам|ов|ах|у|а|ом)?\b", m[2]):
            return _group_shift(*m.groups())
        return _change(*m.groups())
    return None


def _target(text):
    text = text.removeprefix("только ")
    text = re.sub(r"^(?:таймер[ауе]?|таймером)(?: под названием| с названием)?(?: |$)", "", text)
    return re.sub(r" (?:таймер[ауе]?|вариант)$", "", text).removeprefix("номер ").removeprefix("вариант ")


def _ordinal(target):
    return int(target) if re.fullmatch(r"\d{1,3}", target) else _NUMBERS.get(target)


def _matches(jobs, target):
    # A name may itself sound like a number or a duration. Never silently
    # choose one interpretation if it points to a different job.
    number = _ordinal(target)
    seconds = _seconds(target) if target.startswith("на ") else None
    return [j for i, j in enumerate(jobs, 1)
            if i == number or normal(j["label"]) == target
            or (seconds and abs((j["remaining"] or j["due"] - j["created"]) - seconds) < 0.25)]


def _name_stems(word):
    endings = {"а": ("", "о"), "я": ("й", "ь", "е"), "ы": ("а",), "и": ("а", "я", "ь")}
    return {word[:-1] + tail for tail in endings.get(word[-1], ())}


def _for_name(jobs, target):
    """Match «для чая» only in a question. Exact names take priority."""
    if not (m := re.fullmatch(r"(?:для|до) ([а-я]+)", target)):
        return []
    word = m[1]
    direct = [j for j in jobs if normal(j["label"]) == word]
    if direct:
        return direct
    stems = _name_stems(word)
    return [j for j in jobs if normal(j["label"]) in stems]


def _remaining(job, now):
    return job["remaining"] if job["status"] == "paused" else max(0, job["due"] - now)


def _name(job):
    return "Таймер" if normal(job["label"]) == "таймер" else "Таймер " + job["label"]


def _description(job, now):
    if job["status"] in ("ringing", "notifying"):
        return _name(job) + " уже сработал"
    paused = " на паузе." if job["status"] == "paused" else "."
    return _name(job) + paused + " Осталось " + say_duration(_remaining(job, now))


def _select(jobs, action, now):
    if action == "paused":
        return [j for j in jobs if j["status"] == "paused"]
    return [j for j in jobs if j["status"] == "active" and j["due"] > now]


def _filtered(jobs, action, now, tz, clock):
    selected = _select(jobs, action, now)
    if action == "paused":
        if not selected:
            return "Таймеров на паузе нет."
    else:
        if not selected:
            return "Сейчас ни один таймер не идёт."
        if action in ("next", "last"):
            # The store orders by due time. Report every tie, never pick a
            # follow-up target silently when several timers finish together.
            due = selected[-1 if action == "last" else 0]["due"]
            first = [_name(j) for j in selected if j["due"] == due]
            verb = "сработает" if len(first) == 1 else "сработают"
            when = say_due(due, tz) if clock else "через " + say_duration(due - now, accusative=True)
            return f"{', '.join(first)} {verb} {when}."
    return ". ".join(_description(j, now) for j in selected) + "."


def _next_event(store, device, kind, now, tz, relative):
    jobs = store.jobs(device, (kind,), ("active",))
    upcoming = [j for j in jobs if j["due"] > now]
    if not upcoming:
        return "Предстоящих будильников нет." if kind == "alarm" else "Предстоящих напоминаний нет."
    due = upcoming[0]["due"]
    if relative:
        when = "через " + say_duration(due - now, accusative=True)
    else:
        zone = ZoneInfo(tz)
        local = datetime.fromtimestamp(due, zone)
        days = (local.date() - datetime.fromtimestamp(now, zone).date()).days
        when = say_due(due, tz)
        if days in (0, 1):
            when = ("сегодня " if days == 0 else "завтра ") + when.partition(", ")[2]
        if local.second:
            when += " " + say_duration(local.second)
    if kind == "alarm":
        return f"Ближайший будильник прозвенит {when}."
    labels = ", ".join("«" + j["label"] + "»" for j in upcoming if j["due"] == due)
    return f"Напомню {when} — {labels}."


def _signature(jobs):
    return hashlib.sha256(repr([(j["created"], schedule_followup.fingerprint(j)) for j in jobs]).encode()).hexdigest()


def _affected(jobs, req, now):
    active = _select(jobs, "running", now)
    paused = [j for j in _select(jobs, "paused", now) if j["remaining"] > 0]
    if req.action == "pause_all" or req.target == "active":
        return active
    if req.action == "resume_all" or req.target == "paused":
        return paused
    return active + paused


def _except_prompt(store, device, jobs, text, t, dialog, now):
    from .assistant import Reply
    base, _, word = t.partition(" кроме ")
    word = word.removeprefix("таймера ")
    # As for an unqualified «продолжу», this can only open a question.
    # Preserve the exclusion through confirmation; never rewrite the utterance.
    req = Request("resume_all") if base == "продолжу все таймеры" else _parse(base, False)
    if not req or req.action not in ("pause_all", "resume_all", "shift_all"):
        return None
    if (not dialog or not re.fullmatch(r"[а-яa-z]{2,36}", word) or not valid_label(word)
            or _UNCERTAIN.search(re.sub(r"\bкроме\b", "", text, count=1, flags=re.I))):
        return Reply(_REFUSE)
    # Include exact AND inflected candidates. A collision must never silently
    # exclude a different timer. Irregular plurals cannot be derived by suffix.
    names = {word}
    names.update(_name_stems(word))
    if word == "яиц":
        names.add("яйца")
    matched = [j for j in jobs if normal(j["label"]) in names and valid_label(normal(j["label"]))]
    if len(matched) != 1:
        return Reply("Таймеры не меняла. Не удалось однозначно определить исключение.")
    skip = matched[0]
    targets = [j["id"] for j in _affected(jobs, req, now) if j["id"] != skip["id"]]
    if not targets:
        return Reply("Таймеры не меняла. Других подходящих таймеров нет.")
    verb = {"pause_all": "Приостановить", "resume_all": "Возобновить",
            "shift_all": "Продлить" if req.delta > 0 else "Сократить"}[req.action]
    amount = " на " + say_duration(abs(req.delta), accusative=True) if req.delta else ""
    n = len(targets)
    prompt = (f"Таймеры не меняла. Пропущу таймер «{skip['label']}». "
              f"{verb} {_number(n) if n < 100 else n} {_plural(n, 'таймер', 'таймера', 'таймеров')}{amount}?")
    store.set_context(device, pending="timer_choice", dialog=dialog, ts=now, snapshot=_signature(jobs),
                      action="confirm_except", operation=req.action, target=req.target, delta=req.delta,
                      skip=skip["id"], targets=targets, prompt=prompt)
    return Reply(prompt, True)


def receipt(device, dialog, event, text):
    return hashlib.sha256(repr((device, dialog, event, text)).encode()).digest()


def respond(assistant, device, text, t, dialog, prior, now, ttl):
    from .assistant import Reply
    store = assistant.store
    t = t.removeprefix("а ").removeprefix("давай ")
    t = " ".join(re.sub(r"(?<!\d),|,(?!\d)", " ", t).split())
    if prior and t in ("нет", "отбой", "не надо", "не меняй", "отмена", "передумал", "передумала", "забудь"):
        return Reply("Хорошо, таймеры не меняю.")
    repeat = prior and t in ("еще раз", "повтори", "повтори варианты", "повтори список")
    if "таймером" in t and not _UNCERTAIN.search(text):
        t = correct_dative(t)
    req = _parse(t, bool(prior))
    explicit = bool(_TIMER.search(t))
    if not prior and not req:
        return None
    # Even an empty list or a failed lookup ends the previous selection.
    # Otherwise «первый» could play a movie, or «ещё минуту» edit an unrelated job.
    ctx = store.context(device)
    if ctx.get("pending") in ("media_choice", "emby_episode") or ctx.get("schedule_focus"):
        store.set_context(device)
    if req and req.action in ("alarm", "reminder"):
        relative = t.startswith(("через сколько", "сколько "))
        return Reply(_next_event(store, device, req.action, now, assistant.tz, relative))
    jobs = store.jobs(device, ("timer", "pomodoro"))
    if req and req.action in _FILTERS:
        return Reply(_filtered(jobs, req.action, now, assistant.tz, t.startswith("во сколько ")))
    exclude_id = None
    if explicit and " кроме " in t:
        question = _except_prompt(store, device, jobs, text, t, dialog, now)
        if question:
            return question
    if prior and prior["action"] == "confirm_except":
        if repeat or t in ("да", "да подтверждаю", "подтверждаю"):
            req = Request(prior["operation"], prior["target"], prior["delta"])
            exclude_id = prior["skip"]
            targets = [j["id"] for j in _affected(jobs, req, now) if j["id"] != exclude_id]
            if (not dialog or prior["dialog"] != dialog or not 0 <= now - prior["ts"] < ttl
                    or prior["snapshot"] != _signature(jobs) or prior["targets"] != targets):
                return Reply(_CHANGED)
            if _UNCERTAIN.search(text):
                return Reply(_REFUSE)
            if repeat:
                store.set_context(device, **prior)
                return Reply(prior["prompt"], True)
        elif not explicit:
            return Reply(_REFUSE) if req else None
        elif not req:
            return None
        prior = None
    if prior and prior["action"] == "confirm_resume" and (not explicit or not req):
        if t in ("да", "возобнови", "да возобнови", "да продолжи", "продолжи") or repeat:
            if (not dialog or prior["dialog"] != dialog or not 0 <= now - prior["ts"] < ttl
                    or prior["snapshot"] != _signature(jobs)):
                return Reply(_CHANGED)
            if repeat:
                store.set_context(device, **prior)
                return Reply("Возобновить все таймеры на паузе?", True)
            if _UNCERTAIN.search(text):
                return Reply(_REFUSE)
            req = Request("resume_all")
        elif not req:
            return None
        else:
            return Reply(_REFUSE)
        prior = None
    if req and req.action == "clarify":
        if (t == "продолжу все таймеры" and dialog and not _UNCERTAIN.search(text)
                and any(j["status"] == "paused" and j["remaining"] > 0 for j in jobs)):
            store.set_context(device, pending="timer_choice", dialog=dialog, ts=now,
                              snapshot=_signature(jobs), action="confirm_resume")
            return Reply("Таймеры не меняла. Возобновить все таймеры на паузе?", True)
        return Reply(_REFUSE)
    if prior and prior["action"] == "name_choice" and (not explicit or not req):
        # Only the actual word is an answer. “Да” or a number cannot change a name.
        if repeat or t in prior["options"] or t in ("да", "первый", "второй", "первое", "второе", "1", "2"):
            if (not dialog or prior["dialog"] != dialog or not 0 <= now - prior["ts"] < ttl
                    or prior["snapshot"] != _signature(jobs)):
                return Reply(_CHANGED)
            if repeat or t not in prior["options"]:
                return _ask_name(store, device, dialog, prior["ts"], jobs, prior["target"], prior["options"])
            if not valid_label(t) or _UNCERTAIN.search(text):
                return Reply(_REFUSE)
            req = Request("rename", prior["target"], label=t)
        elif not req and not explicit:
            return None
        else:
            return Reply(_REFUSE)
        prior = None
    if prior:
        # A new command with its own subject takes precedence over a pending question.
        if repeat:
            req = Request(prior["action"], delta=prior["delta"])
        elif req is None and t in ("торой", "фторой") and not _matches(jobs, t):
            # A clipped initial consonant is recoverable only for a read-only
            # list. Never infer a number to cancel, move or pause a timer.
            if prior["action"] != "list" or _UNCERTAIN.search(text):
                return Reply(_REFUSE)
            req = Request("read", "второй")
        elif req is None and (
                _matches(jobs, _target(t)) or t.startswith(("номер ", "вариант ")) or t in _NUMBERS):
            req = Request("read" if prior["action"] == "list" else prior["action"], t, prior["delta"])
        elif not req:
            if re.fullmatch(r"(?:(?:только |не )?(?:номер |вариант )?\w+ ){1,4}\w+", t):
                words = t.split()
                if all(word in _NUMBERS or word.isdecimal() or word in ("номер", "вариант", "а", "не", "только", "или")
                       for word in words):
                    return Reply(_REFUSE)
            if t in ("пауза", "дальше", "назад", "продолжи", "еще", "ещё"):
                return Reply(_REFUSE)
            return None
        elif not explicit and _ordinal(_target(req.target)) is None:
            return None
        if not (req.action in ("count", "list") and not repeat) and (
                prior["dialog"] != dialog or not 0 <= now - prior["ts"] < ttl or prior["snapshot"] != _signature(jobs)):
            return Reply(_CHANGED)
    if not jobs:
        return Reply("Активных таймеров нет.")
    if req.action == "count":
        count = len(_select(jobs, req.target, now)) if req.target else len(jobs)
        if not count:
            return Reply("Таймеров на паузе нет." if req.target == "paused" else "Нет работающих таймеров.")
        number = _number(count) if count < 100 else count
        prefix = {"paused": "На паузе", "running": "Сейчас в работе"}.get(req.target, "Сейчас")
        return Reply(f"{prefix} {number} {_plural(count, 'таймер', 'таймера', 'таймеров')}.")
    if req.action not in ("list", "read", "due", "name") and _UNCERTAIN.search(text):
        return Reply(_REFUSE)
    if req.action == "shift_all":
        try:
            count = store.shift_timers(device, jobs, now, req.delta, status=req.target, exclude_id=exclude_id)
        except ValueError:
            return Reply("Таймеры не меняла. Для одного из них получится недопустимое время.")
        if count is None:
            return Reply(_CHANGED)
        if not count:
            return Reply("Нет таймеров, у которых можно изменить время.")
        verb = "Продлила" if req.delta > 0 else "Сократила"
        number = _number(count) if count < 100 else count
        amount = say_duration(abs(req.delta), accusative=True)
        return Reply(f"{verb} {number} {_plural(count, 'таймер', 'таймера', 'таймеров')} на {amount}.")
    if req.action in ("pause_all", "resume_all"):
        pause = req.action == "pause_all"
        count = store.set_timers_paused(device, jobs, now, paused=pause, exclude_id=exclude_id)
        if count is None:
            return Reply(_CHANGED)
        if not count:
            return Reply("Нет работающих таймеров." if pause else "Таймеров на паузе нет.")
        verb = "Приостановила" if pause else "Возобновила"
        number = _number(count) if count < 100 else count
        return Reply(f"{verb} {number} {_plural(count, 'таймер', 'таймера', 'таймеров')}.")
    if req.action == "all":
        selected = jobs
    else:
        target = _target(req.target)
        selected = _matches(jobs, target) if target else jobs
        if not selected and req.action in ("read", "due", "name"):
            selected = _for_name(jobs, target)
        if not selected:
            return Reply("Такого таймера нет. Скажи «покажи таймеры».")
        if req.action == "rename":
            # Never carry a proposed name into an unrelated follow-up or let an
            # ordinal win over a different timer with that name.
            if len(selected) != 1 or not target or re.search(r"[;:]|[.!]\s+\S", text):
                return Reply(_REFUSE)
            if t.startswith("назови ") and (options := _name_options(req.label)):
                return _ask_name(store, device, dialog, now, jobs, req.target, options)
            if any(normal(j["label"]) == req.label for j in jobs):
                return Reply("Такое имя уже есть. Таймеры не меняла.")
        if req.action == "list" or len(selected) != 1 or repeat:
            store.set_context(device, pending="timer_choice", dialog=dialog, ts=prior["ts"] if repeat else now,
                              snapshot=_signature(jobs), action=req.action, delta=req.delta)
            prompt = "Таймеры" if req.action == "list" else "Какой таймер?"
            options = "; ".join(f"{i}: {_description(j, now)}" for i, j in enumerate(jobs, 1))
            return Reply(f"{prompt}: {options}." if req.action == "list" else f"{prompt} {options}.",
                         bool(dialog) or req.action != "list")
    job = selected[0]
    if req.action == "name":
        if normal(job["label"]) == "таймер":
            return Reply("У этого таймера нет имени.")
        return Reply("Этот таймер называется «" + job["label"] + "».")
    if req.action in ("read", "due"):
        schedule_followup.remember(store, device, job["id"], dialog, now)
        if job["status"] == "active" and req.action == "due":
            return Reply(f"{_name(job)} сработает {say_due(job['due'], assistant.tz)}.")
        return Reply(_description(job, now) + ".")
    if req.action in ("all", "cancel"):
        values = dict(status="cancelled")
        answer = f"Отменено таймеров: {len(jobs)}." if req.action == "all" else f"Отменила: {job['label']}."
    else:
        remaining = _remaining(job, now)
        if job["status"] not in ("active", "paused") or remaining <= 0:
            return Reply("Таймер уже сработал.")
        if req.action == "rename":
            values = dict(label=req.label)
            answer = f"{_name(job)} теперь называется «{req.label}»."
        elif req.action == "pause":
            if job["status"] == "paused":
                return Reply(_description(job, now) + ".")
            values = dict(status="paused", remaining=remaining)
            answer = f"{_name(job)} на паузе. Осталось {say_duration(remaining)}."
        elif req.action == "resume":
            if job["status"] != "paused":
                return Reply("Этот таймер уже работает.")
            values = dict(status="active", due=now + remaining)
            answer = f"Продолжаю. Осталось {say_duration(remaining)}."
        elif req.action == "shift":
            remaining += req.delta
            if not 0 < remaining <= 366 * 86400:
                return Reply("Время не меняла. Назови другой срок.")
            values = dict(remaining=remaining, due=now + remaining)
            answer = f"{_name(job)}. Теперь осталось {say_duration(remaining)}."
        else:
            return Reply(_REFUSE)
    if not store.change_timers(device, jobs, selected, **values):
        return Reply(_CHANGED)
    if req.action in ("all", "cancel"):
        if device in assistant.ringing and any(j["id"] == assistant.ringing[device][0] for j in selected):
            assistant.ringing.pop(device, None)
        store.set_context(device)
    else:
        schedule_followup.remember(store, device, job["id"], dialog, now)
    return Reply(answer)
