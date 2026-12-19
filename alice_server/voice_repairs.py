"""Resolve short Russian corrections within one utterance or an active offer only."""
import re

from .assistant_time import ambiguous_duration, duration, interval_from, interval_words, time_answer, when
from .emby_commands import spoken_numbers
from .phrases import normal
from .voice_intent import VoiceIntent


def media_reply(text: str, *, players: bool = False) -> str:
    """Resolve one explicit choice. Player controls list music first, title choices video first."""
    if re.search(r"[«»\"]", text):
        return ""
    t = normal(text).removesuffix(" пожалуйста")
    if t in {"нет", "не надо", "отбой", "ничего", "передумал", "передумала",
             "ни то ни другое", "отмена", "не включай"}:
        return "cancel"
    t = re.sub(r"^(?:нет )?(?:я (?:имела? в виду|про)|давай(?: лучше)?|лучше|выбираю) ", "", t)
    if t in {"первый вариант", "второй вариант"}:
        return "music" if (t == "первый вариант") == players else "video"
    if re.fullmatch(r"(?:не (?:музыку|песню|трек) а )?"
                    r"(?:фильм|видео|сериал|кино|эмби|телевизор|телик|тв|на телевизоре)", t):
        return "video"
    if re.fullmatch(r"(?:не (?:фильм|видео|кино|сериал|телевизор|тв) а )?"
                    r"(?:музыка|музыку|песню|трек|згпд|на колонке)", t):
        return "music"
    return ""


_TIMER = re.compile(r"(?:(?:поставь|установи|запусти|заведи|создай|можно|можно мне) )?таймер (.+)")
_UNITS = r"секунд(?:у|ы)?|сек|минут(?:у|ы)?|мин|час(?:а|ов)?"
_UNIT = re.compile(r"\b(" + _UNITS + r")$")
_BACKWARDS = re.compile(r"(" + _UNITS + r") на (.+)")
_REPAIR = re.compile(r" (?:хотя нет|ой нет|ой|нет|точнее|вернее|лучше|или|либо)(?: давай)?(?: лучше)?(?: |$)")
_CANCEL = re.compile(r" (?:не надо|не нужно|не ставь|(?:я )?передумала?|отбой|отмена)$")
_ONE = r"один|одну|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять"
_NUMBER = re.compile(r"(?:[0-9]{1,6}|" + _ONE + r"|десять|одиннадцать|двенадцать|тринадцать|четырнадцать|"
                     r"пятнадцать|шестнадцать|семнадцать|восемнадцать|девятнадцать|"
                     r"(?:двадцать|тридцать|сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто)"
                     r"(?: (?:" + _ONE + r"))?)")


def corrected_interval(words: str, previous: str = "") -> str | None:
    words = words.removeprefix("на ")
    if words in {"полчаса", "полминуты", "полторы минуты", "полтора часа", "час с четвертью", "минуту", "секунду", "час"}:
        return words
    if ("с половиной" in words or "четверть часа" in words) and _only_interval("на " + words):
        return words
    unit = _UNIT.search(words)
    number = words[:unit.start()].strip() if unit else words
    if not unit:
        unit = _UNIT.search(previous)
    if unit and _NUMBER.fullmatch(number):
        value = spoken_numbers(number) + " " + unit[1]
        if duration(value):
            return value
    return None


def _only_interval(phrase: str) -> bool:
    seconds, rest = interval_from(phrase)
    return bool(seconds and not rest.strip())


def _reminder_reply(intent: VoiceIntent, text: str) -> VoiceIntent:
    """Replace the time when the new value is explicit. Keep a single dictated subject."""
    if first := re.fullmatch(r"(через .+?) напомни(?: мне)?( .+)?", text):
        if not _only_interval(first[1]):
            return intent
        text = "напомни " + first[1] + (first[2] or "")
        intent = VoiceIntent(text)
    if not (match := re.fullmatch(r"напомни(?: мне)? (через .+)", text)):
        return intent
    body = match[1]
    if _CANCEL.search(body):
        return VoiceIntent(intent.text, declined=True)
    repair = _REPAIR.search(body)
    if not repair:
        return intent
    seconds, subject = interval_from(body[:repair.start()].removesuffix(" хотя"))
    subject = subject.strip()
    new = body[repair.end():]
    if not seconds or (subject and not new.startswith("через ")):
        return intent
    if (repair[0].strip().split()[0] not in ("либо", "или") and new.startswith("через ")
            and interval_from(new)[0] and not _REPAIR.search(new)):
        if not subject or _only_interval(new):
            return VoiceIntent(("напомни " + new + " " + subject).strip())
    # A missing replacement must not leave the original deadline active.
    return VoiceIntent(intent.text, declined=True)


def timer_reply(intent: VoiceIntent, awaiting: bool) -> VoiceIntent | None:
    """A missing interval requests clarification. Never keep a retracted first value."""
    if intent.declined or intent.multiple_actions:
        return intent
    text = re.sub(r"[,!?…]+|(?<!\d)\.|\.(?!\d)", " ", intent.text.lower().replace("ё", "е"))
    text = " ".join(text.split()).removesuffix(" пожалуйста")
    if re.match(r"^(?:минут|часов|часа|секунд) через ", text):
        text = interval_words(text)
    if text.startswith(("через ", "напомни ")) and not re.search(r'[«»"]', text):
        return _reminder_reply(intent, text)
    if day_first := re.fullmatch(r"(сегодня|завтра|послезавтра) (?:разбуди(?:шь)?(?: меня)?|"
                                r"(?:поставь|заведи|установи) будильник) (.+)", text):
        text = f"{day_first[1]} {day_first[2]} разбуди"
    alarm = re.fullmatch(r"(.+?) (?:разбуди(?:шь)?(?: меня)?|(?:поставь|заведи|установи) будильник)", text)
    if alarm:
        due, _, rest = when(alarm[1])
        if due and not rest:
            return VoiceIntent("разбуди " + alarm[1])
    inverted = re.fullmatch(r"((?:(?:минут|часов|секунд) )?на .+?) "
                            r"(?:таймер(?: (?:поставь|установи))?|(?:поставь|установи) таймер)", text)
    if re.fullmatch(r"(?:(?:включи|запусти|поставь) )?обратный отсчет", text):
        return VoiceIntent("поставь таймер")
    elapsed = re.fullmatch(r"(?:слушай )?(?:(?:засеки|отсчитай)(?:-ка)?|(?:включи|запусти|поставь) обратный отсчет)"
                           r"(?: мне)? (?:на )?(.+)", text)
    if inverted or elapsed:
        interval = inverted[1] if inverted else "на " + elapsed[1]
        if backwards := re.fullmatch(r"(?:на )?(минут|часов|секунд) (?:на )?(.+)", interval):
            interval = "на " + backwards[2] + " " + backwards[1]
        if _only_interval(interval):
            return VoiceIntent("поставь таймер " + interval)
        if elapsed and "обратный отсчет" in text:
            return None
    # A complete replacement is a new task. A bare duration needs a current offer.
    answer = time_answer(text)
    if answer != text and not intent.text.rstrip().endswith("?"):
        replacement = _TIMER.fullmatch(answer)
        if replacement and _only_interval(replacement[1]):
            return VoiceIntent(answer)
    match = _TIMER.fullmatch(text)
    if not match:
        if awaiting and not intent.text.rstrip().endswith("?"):
            text = answer
            if text in {"отмена", "нет", "не надо", "отбой", "не ставь"}:
                return VoiceIntent(intent.text, declined=True)
            reply = interval_words(text)
            interval = reply if reply.startswith(("на ", "через ")) else "на " + reply
            if _only_interval(interval):
                return VoiceIntent("поставь таймер " + interval)
        return intent
    body = match[1]
    if re.search(r"\b(?:названием|называется)\b|[«»\"]", body):
        return intent
    if _CANCEL.search(body):
        return VoiceIntent(intent.text, declined=True)
    if ambiguous_duration(body) or re.search(r"\bна .+ через\b", body):
        return None
    if backwards := _BACKWARDS.fullmatch(body):
        value = corrected_interval(backwards[2] + " " + backwards[1])
    elif body.startswith("не на "):
        old, _, new = body[3:].partition(" а ")
        value = corrected_interval(new, old)
    elif repair := _REPAIR.search(body):
        old = body[:repair.start()]
        if not (old.startswith("на ") or corrected_interval(old)):
            return intent
        if repair[0].strip().split()[0] in {"или", "либо"}:
            return None
        value = corrected_interval(body[repair.end():], old.removesuffix(" хотя"))
    else:
        return intent
    return VoiceIntent("поставь таймер на " + value) if value else None
