"""Conservative, local-only second opinion for short timer commands."""
import asyncio
import logging
import re

from .assistant_time import normal
from .asr import ASR_RATE, _is_russian
from .timer_controls import _ordinal, _UNCERTAIN, correct_dative, valid_label

log = logging.getLogger("asr")
# Only the final word may vary. In particular a retry can never introduce
# a cancellation, a different interval, or a request to change all timers.
_EXISTING = re.compile(r"((?:приостанови|поставь на паузу) таймер |"
                       r"(?:добавь|прибавь) (?:еще )?(?:[а-я0-9]+ )?(?:минуту|минуты|минут|секунд|час) "
                       r"к таймеру )([а-яa-z]{3,24})")
_NEW = re.compile(r"(назови ([а-я0-9]+) таймер )([а-я]{4,24}а)")
_NEGATIVE = re.compile(r"нет меня ((?:все таймеры|таймер)(?: [а-яa-z0-9-]+){0,3})")


def _second_opinion(decode, pcm, phrase, names):
    if phrase == "продолжу все таймеры":
        # A statement is not a request. Require the exact imperative in
        # two different acoustic views, without extra words or uncertainty.
        for settings in (dict(pad=160), dict(speed=1.08)):
            alt = decode(pcm, **settings)
            if _UNCERTAIN.search(alt) or normal(alt) != "продолжи все таймеры":
                return None
        return alt
    if negative := _NEGATIVE.fullmatch(phrase):
        alt = decode(pcm, pad=1024)
        match = re.fullmatch(r"не (?:отменяй|отменять|отмени) (.+)", normal(alt))
        return alt if match and match[1] == negative[1] else None
    if _NEW.fullmatch(phrase):
        # No dictionary of invented names. Only accept a final inflection
        # change independently heard at both rates with identical numbering.
        a = decode(pcm, speed=.95)
        if normal(a) != phrase[:-1]:
            return None
        b = decode(pcm, speed=.88)
        return a if normal(b) == normal(a) and not _UNCERTAIN.search(a + " " + b) else None

    prefix, original = _EXISTING.fullmatch(phrase).groups()
    votes = []
    for settings in (dict(pad=320), dict(speed=.96), dict(speed=1.04)):
        alt = decode(pcm, **settings)
        m = _EXISTING.fullmatch(normal(alt))
        if _UNCERTAIN.search(alt) or not m or m[1] != prefix or m[2] == original:
            # One clipped final syllable is inconclusive, never a vote.
            if (re.fullmatch(re.escape(prefix) + r"[а-яa-z]{1,2}", normal(alt))
                    and normal(alt).removeprefix(prefix) not in names and not _UNCERTAIN.search(alt)):
                continue
            return None
        if not valid_label(m[2]) or names.count(m[2]) != 1:
            return None
        votes.append(alt)
    if len(votes) >= 2 and len({normal(v) for v in votes}) == 1:
        return votes[0]
    return None


async def refine(recognizer, pcm, text, store, device):
    if not _is_russian(recognizer.cfg.language) or not ASR_RATE // 5 <= pcm.size <= ASR_RATE * 7:
        return text
    if "таймером" in text.lower() and not store.context(device).get("pending"):
        return correct_dative(text)
    phrase = normal(text)
    negative = _NEGATIVE.fullmatch(phrase)
    existing, new = _EXISTING.fullmatch(phrase), _NEW.fullmatch(phrase)
    group = phrase == "продолжу все таймеры"
    if not negative and (not (existing or new or group) or _UNCERTAIN.search(text)):
        return text
    if store.context(device).get("pending"):
        return text
    jobs = store.jobs(device, ("timer", "pomodoro")) if not negative else []
    if group and not any(j["status"] == "paused" and j["remaining"] > 0 for j in jobs):
        return text
    names = [normal(j["label"]) for j in jobs]
    if existing and (not jobs or existing[2] in names or not valid_label(existing[2])):
        return text
    if new and (not _ordinal(new[2]) or new[3] in names or new[3][:-1] in names
                or not valid_label(new[3]) or not valid_label(new[3][:-1])):
        return text
    try:
        alternative = await asyncio.to_thread(_second_opinion, recognizer.local_variant, pcm, phrase, names)
    except Exception as exc:
        log.warning("Пропускаю перепроверку таймера (%s)", type(exc).__name__)
        return text
    if not alternative or store.context(device).get("pending"):
        return text
    if not negative and store.jobs(device, ("timer", "pomodoro")) != jobs:
        return text
    return alternative
