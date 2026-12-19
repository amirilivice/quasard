"""Normalize spoken requests once, then leave interpretation to the existing adapters."""
from dataclasses import dataclass
import re

from .phrases import normal


@dataclass(frozen=True)
class VoiceIntent:
    text: str
    declined: bool = False
    multiple_actions: bool = False


_IMPERATIVES = {
    "включить": "включи", "выключить": "выключи", "отключить": "отключи",
    "поставить": "поставь", "установить": "установи", "запустить": "запусти",
    "начать": "начни", "продолжить": "продолжи", "возобновить": "возобнови",
    "переименовать": "переименуй",
    "остановить": "останови", "приостановить": "приостанови", "отменить": "отмени",
    "открыть": "открой", "переключить": "переключи", "выбрать": "выбери",
    "записать": "запиши", "сохранить": "сохрани", "добавить": "добавь",
    "удалить": "удали", "прочитать": "прочитай", "показать": "покажи", "найти": "найди",
    "создать": "создай", "напомнить": "напомни", "разбудить": "разбуди",
    "запомнить": "запомни", "помыть": "помой", "пропылесосить": "пропылесось",
    "убрать": "убери", "почистить": "почисти", "очистить": "очисти",
    "отправить": "отправь", "вернуть": "верни", "перемотать": "перемотай", "сделать": "сделай",
}
_REQUEST_VERB = r"(?:" + "|".join((*_IMPERATIVES, *_IMPERATIVES.values(), "оформить", "оформи")) + r")"
# Only consume an address followed by an explicit verb and its argument.
_SPOKEN_LEAD = re.compile(
    r"^(?:(?:слушай[ ,:]+)?(?:а )?(?:ты )?(?:можешь|(?:не )?мог(?:ла)? бы(?: ты)?)[ ,:]+"
    r"(?:(?:пожалуйста|мне|нам)[ ,:]+)*(?=" + _REQUEST_VERB + r"[ ,:]+\w)"
    r"|слушай[ ,:]+(?:пожалуйста[ ,:]+)?(?=(?:" + "|".join(_IMPERATIVES.values()) + r")[ ,:]+\w))", re.I)
_ASK_ABOUT = re.compile(
    r"\b(?:если|или|ли|без|почему|зачем|когда|где|как|вообще|в принципе|по расписанию|это команда)\b"
    r"|(?:[,;]\s*|\b(?:и|затем|потом)\s+)(?:" + "|".join(_IMPERATIVES) + r")\b", re.I)
_POLITE = re.compile(r"^(?:(?:ну|а теперь|теперь|пожалуйста|давай(?:-ка| же)?|будь добр(?:а)?|"
                     r"можешь|можно(?: попросить тебя)?|(?:не )?мог(?:ла)? бы ты)\b[ ,:]+)+", re.I)
_WANT = re.compile(r"^(?:(?:я )?хочу|мне (?:нужно|нужен|нужна|нужны)|нужно|надо|пора|я бы хотел(?:а)?)\b[ ,:]+", re.I)
_NEGATIVE = re.compile(r"^(?:(?:лучше|пока|пожалуйста) )?не (?:надо |нужно |стоит |хочу )?"
                       r"(?:запоминай|запоминать|ставь|отменяй|заводи|засекай|добавляй|удаляй|записывай|"
                       r"выключай|продлевай|напоминай|буди|продолжай|приостанавливай|возобновляй|снимай с паузы|"
                       r"сокращай|уменьшай|увеличивай|прибавляй|убавляй|"
                       # «Не включай, просто найди…» still belongs to the read-only catalogue.
                       r"(?:включай|запускай)(?=(?: (?:телевизор|тв|музыку|пылесос|таймер))?[.!?]*$)|"
                       + _REQUEST_VERB + r")\b", re.I)
_NO_ACTION_TAIL = re.compile(r"\b(?:(?:но|пока) )?не (?:сейчас|включай|запускай|выключай|отправляй|убирай|мой)\b", re.I)
# An infinitive can withdraw an earlier play request. Keep dictated text and searches intact.
_CANCEL_PLAY = re.compile(
    r"\b(?:не\s+(?:надо|нужно|стоит)\s+(?:включать|запускать)"
    r"|(?:включать|запускать)\s+(?:пока\s+)?не\s+(?:надо|нужно|стоит))"
    r"(?:[,\s]+пожалуйста)?[.!?\s]*$", re.I)
_PLAY_REQUEST = re.compile(r"^(?:включи|запусти|поставь (?:музыку|песню|трек|альбом|радио|сериал|фильм|видео))\b", re.I)
_SPOKEN_TAIL = re.compile(r"[,;]\s*(?:пожалуйста|блин|заебало|достало)[.!? ]*$", re.I)
# Objects whose action can come at the end of a spoken request. Never rewrite a note title.
_OBJECT_FIRST = re.compile(r"^(телевизор|телик|тв|музыку|пылесос|лоток|список покупок|список дел)"
                           r"[ ,]+(?:(?:давай|пожалуйста)[ ,]+)?(" + _REQUEST_VERB + r")(.*)$", re.I)
_DEVICE_ONLY = re.compile(r"^(?:включи|выключи|запусти|останови|поставь|приостанови|почисти|убери|помой|отправь|верни)\b", re.I)
_SUBJUNCTIVE = {
    "включила": "включи", "выключила": "выключи", "поставила": "поставь", "запустила": "запусти",
    "записала": "запиши", "напомнила": "напомни", "разбудила": "разбуди", "показала": "покажи",
    "убрала": "убери", "почистила": "почисти", "отправила": "отправь", "остановила": "останови",
}
_RESULT_PHRASES = (
    (r"(телевизор|телик|тв) (выключился|включился)", lambda m: ("выключи " if m[2] == "выключился" else "включи ") + m[1]),
    (r"(?:робот )?пылесос (?:вернулся|уехал|поехал) (?:на базу|на зарядку|домой)", lambda m: "отправь пылесос на базу"),
    (r"(?:робот )?пылесос (убрал|пропылесосил|помыл) (.+)", lambda m: ("помой " if m[1] == "помыл" else "убери ") + m[2]),
    (r"лоток (?:почистился|очистился)", lambda m: "очисти лоток"),
    (r"(?:играла музыка|музыка (?:играла|заиграла))", lambda m: "включи музыку"),
    (r"музыка (?:остановилась|замолчала)", lambda m: "останови музыку"),
)
_SECOND_ACTION = re.compile(r"(?:[,;]\s*|\s+(?:и|потом|затем)\s+)(?:(?:потом|затем)\s+)?"
                            r"(?:включи|выключи|запусти|останови|поставь|отправь|помой|убери)\b", re.I)
_SELF = re.compile(r"\b(?:я сам(?:а)?|сам(?:а)?[.!?]?$)", re.I)


_WITHDRAW_PLAY = re.compile(
    r"\b(?:нет[ ,]+(?:(?:я )?передумала?|не надо|не нужно|отбой)|я передумала?|музыку[ ,]+отбой)"
    r"(?:[ ,]+пожалуйста)?[.!?\s]*$", re.I)
_LIST_FORMS = {"таймерами": "таймеры", "будильниками": "будильники", "напоминаниями": "напоминания"}


def _schedule_list(text: str) -> str | None:
    phrase = normal(text)
    q = re.fullmatch(r"(?:а )?(?:какие|покажи|прочитай|есть ли|есть)(?: сейчас| у меня| мои| активные| есть){0,4}"
                     r" (таймеры|будильники|напоминания)", phrase)
    if q:
        if q[1] == "таймеры" and "активные" in phrase.split():
            return "активные таймеры"
        return q[1]
    q = re.fullmatch(r"(?:а )?что(?: сейчас)?(?: у меня)? с (таймерами|будильниками|напоминаниями)", phrase)
    return _LIST_FORMS[q[1]] if q else None


def media_cancel(text: str) -> bool:
    """A whole reply to an offer, never a phrase embedded in dictated text or a title."""
    # Отказ часто состоит из нескольких реплик без пунктуации в ASR.
    # Разрешаем только полный набор фраз отказа, без произвольного хвоста.
    if re.search(r'[«»"]', text):
        return False
    refusal = (r"(?:(?:отмени|останови|закрой) (?:выбор|список) (?:фильма|фильмов|вариантов)|"
               r"(?:я )?передумала?|отмена|отмени|отбой|забудь|не надо|не нужно|"
               r"(?:только |давай )?(?:пока )?(?:ничего )?не (?:включай|запускай|воспроизводи)|"
               r"не надо (?:ничего )?(?:включать|запускать)|не хочу|нет|ничего|ни то ни другое|ни од(?:ну|ин|ного|ной))")
    return bool(re.fullmatch(rf"(?:(?:ой|хотя|пожалуйста) )?{refusal}(?: {refusal}){{0,4}}(?: пожалуйста)?",
                             normal(text)))


# Rephrase only complete, bounded requests. Never rewrite a substring of a title or a note.
_MUSIC_FORMS = (
    (r"(?:приглуши|убавь|сбавь) (?:немного |чуть )?(?:музыку|звук(?: на колонке)?|громкость(?: на колонке)?)|"
     r"(?:(?:сделай|можно) )?(?:музыку (?:чуть |немного )?потише|(?:чуть |немного )?потише музыку)|"
     r"(?:сделай |можно )?(?:чуть |немного )?потише я тебя не слышу", "сделай музыку потише"),
    (r"(?:сделай )?(?:музыку (?:чуть |немного )?погромче|погромче музыку)", "сделай музыку погромче"),
    (r"переключи(?: на)? (?:другую песню|другой трек)", "следующий трек"),
    (r"(?:пропусти|скипни) (?:эту песню|этот трек|песню|трек)|"
     r"(?:переключи(?: на)?|включи|поставь|давай) (?:следующий трек|следующую песню)", "следующий трек"),
    (r"(?:верни|переключи(?: на)?|включи|поставь|давай) "
     r"(?:(?:предыдущий|прошлый) трек|(?:предыдущую|прошлую) песню)", "предыдущий трек"),
    (r"(?:музыку|песню|трек) на паузу|(?:поставь )?на паузу (?:песню|трек)|"
     r"(?:приостанови|притормози|останови|выруби|поставь на паузу) "
     r"(?:воспроизведение музыки|музыку|трек|песню)", "останови музыку"),
    (r"сними (?:музыку|песню|трек) с паузы|пусть музыка (?:играет дальше|продолжает играть)|"
     r"(?:продолжи|возобнови) (?:воспроизведение музыки|песню|трек)", "продолжи музыку"),
    (r"(?:а )?(?:(?:подскажи|напомни|скажи)(?: мне)? )?(?:что за (?:песня|трек) (?:сейчас )?играет|"
     r"как называется (?:песня|трек)(?: котор(?:ый|ая))? (?:сейчас )?играет|что сейчас за (?:трек|песня))", "что играет"),
    (r"(?:а )?(?:какая песня|какой трек|что) (?:на очереди|дальше в очереди)", "что дальше в очереди"),
    (r"(?:вруби|врубишь|включишь|поставишь) (?:мне |нам )?(?:музыку|музычку|мою волну)|"
     r"(?:я )?хочу музычки", "включи музыку"),
)
_SHOPPING_READ = re.compile(
    r"(?:а )?(?:(?:напомни|скажи|подскажи)(?: мне)? )?что (?:там )?(?:(?:мне |нам )?(?:(?:надо|нужно|осталось) )?купить|"
    r"(?:(?:у нас|у меня) )?в (?:покупках|списке покупок))|"
    r"(?:покажи|прочитай|зачитай|напомни)(?: мне| нам)? (?:покупки|список покупок)")
_ADD = r"(?:внеси|запиши|запишешь|добавь|добавишь|закинь|кинь|занеси|впиши)"
_LIST = r"в (?:список покупок|покупки)"
_WISH = re.compile(r"^(?:мне бы|нам бы|надо бы|нужно бы|мне надо бы|нам надо бы) (?=купить |таймер |будильник |напоминание )", re.I)
_FUTURE = {"напомнишь": "напомни", "разбудишь": "разбуди", "поставишь": "поставь",
           "заведешь": "заведи", "установишь": "установи", "засечешь": "засеки"}
_FUTURE_TASK = re.compile(r"(?:а )?(?:ты )?(" + "|".join(_FUTURE).replace("е", "[её]") +
                          r")[ ,]+(?:пожалуйста[ ,]+)?(?:(?:мне|нам)[ ,]+)?(.+)", re.I)
_UNCERTAIN = re.compile(r"\b(?:если|ли|или|либо|зачем|почему|когда|можно ли|в принципе|сам[а]?|вообще|"
                        r"без (?:интернета|сети|пульта|меня)|не надо|не нужно|не сейчас|не включай|не запускай)\b", re.I)


def _conversational(text: str) -> str:
    t = re.sub(r"^(?:слушай|ну|пожалуйста)[ ,]+|[, ]+пожалуйста[.!?]*$", "", text, flags=re.I)
    phrase = normal(t)
    if _SHOPPING_READ.fullmatch(phrase):
        return "список покупок"
    if re.search(r'[«»"]', t) and not re.match(r"(?:сделай заметку|в заметки|закинь в заметки)\b", t, re.I):
        return text
    for pattern, command in _MUSIC_FORMS:
        if re.fullmatch(pattern, phrase):
            return command
    if re.match(r"^(?:(?:запиши|сохрани|создай) (?:в )?(?:заметк\w*|идею)|(?:добавь|запиши) (?:дело|в (?:список )?дел))\b", t, re.I):
        return text
    if note := re.fullmatch(r"(?:и |а )?ещ[её] (?:добавь|запиши) в заметки[: ,]+(.+)", t, re.I):
        return "запиши в заметки " + note[1]
    if note := re.fullmatch(r"(?:сделай заметку|в заметки " + _ADD + "|" + _ADD +
                            r" в заметки)[: ,]+(.+)", t, re.I):
        return "запиши в заметки " + note[1]
    if _UNCERTAIN.search(t) or _SECOND_ACTION.search(t):
        return text
    if add := (re.fullmatch(rf"(?:{_LIST} {_ADD}|{_ADD} {_LIST})[: ,]+(.+)", t, re.I)
               or re.fullmatch(rf"{_ADD} (.+) {_LIST}", t, re.I)):
        return "добавь в список покупок " + add[1]
    if _WISH.match(t):
        return _WISH.sub("нужно ", t)
    if reminder := re.fullmatch(r"(?:не дай (?:мне )?забыть|не забудь (?:мне )?напомнить)(?: мне)?[ ,]+(.+)", t, re.I):
        return "напомни " + reminder[1]
    if future := _FUTURE_TASK.fullmatch(t):
        verb = _FUTURE[future[1].lower().replace("ё", "е")]
        # Keep «поставишь фильм на паузу» out of the generic title rewrite below.
        if verb == "поставь" and re.match(r"(?:(?:фильм|видео) на паузу|на паузу (?:фильм|видео))\b", normal(future[2])):
            # «Поставишь фильм на паузу?» is a direct polite request. Do not
            # generalize this to questions about titles or uncertain commands.
            if re.fullmatch(r"фильм на паузу[.!?]?", future[2], re.I):
                return "поставь фильм на паузу"
            return verb + " " + future[2]
        if verb in ("напомни", "разбуди", "засеки") or re.match(r"(?:таймер|будильник|напоминание)\b", future[2], re.I):
            return verb + " " + future[2]
    if re.search(r"\b(?:завтра|послезавтра|позже|через|сначала|потом|затем|не|нет|только|можешь|попрошу)\b", phrase):
        return text
    if play := re.fullmatch(r"(?:а )?(?:ты )?(?:вруби|врубишь|включишь|поставишь|запустишь)(?: мне| нам)? "
                            r"(кино|фильм|сериал|песню|трек|альбом|музыку) (.+)", t, re.I):
        kind = "фильм" if play[1].lower() == "кино" else play[1].lower()
        return f"включи {kind} {play[2]}"
    return text


_DEVICE_CANCEL = re.compile(
    r" (?:ой |но )?(?:хотя |все таки )?(?:нет )?(?:пока )?"
    r"(?:не надо|не нужно|не стоит|не убирай|не мой|не отправляй|не запускай|не выключай|не включай|"
    r"не останавливай|не чисти|отбой|отмена|(?:я )?передумала?)$| (?:ой|хотя) нет$")


def _device_cancel(phrase: str) -> bool:
    suffix = _DEVICE_CANCEL.search(phrase)
    if not suffix:
        return False
    from . import lotok, vacuum
    command = phrase[:suffix.start()]
    if lotok.match(command) or re.fullmatch(r"(?:включи|выключи) (?:телевизор|тв)", command):
        return True
    robot = vacuum.match(command)
    return bool(robot and (robot.room or robot.reuse_last or robot.action != "clean"))


_RETRACTED = re.compile(r"(?:\b(?:ой|нет|хотя|все таки) )+(?:не надо|не нужно|не ставь|не добавляй|"
                        r"не буди|не напоминай|не включай|отбой|отмена)$|\b(?:я )?передумала?$")
_CHANGE = re.compile(r"^(?:(?:ты |а )?(?:можешь |не могла бы ты )?)"
                     r"(?:напомни(?:шь)?|разбуди(?:шь)?|поставишь|поставь|установи|заведи|таймер|будильник|"
                     r"добавь|запиши в (?:список покупок|покупки)|включи(?:шь)?|выключи|вруби|запусти)\b")


def interpret_voice(text: str) -> VoiceIntent:
    if not re.search(r'[«»"]', text) and re.fullmatch(
            r"не переключай [а-я]{3,12}|"
            r"(?:пожалуйста )?не (?:переключай|меняй|пропускай|выключай|останавливай|приглушай|убавляй) "
            r"(?:эту |этот )?(?:музыку|песню|трек|звук|громкость)(?: пожалуйста)?", normal(text)):
        return VoiceIntent(text, declined=True)
    intent = _interpret(_conversational(text.strip()))
    phrase = normal(intent.text).removesuffix(" пожалуйста")
    if not re.search(r'[«»"“”]', text) and _device_cancel(phrase):
        return VoiceIntent(text, declined=True)
    if _CHANGE.match(phrase) and not re.search(r'[«»"]', text):
        if _RETRACTED.search(phrase) or re.search(
                r"\b(?:не ставь|не буди|не добавляй|или нет|или лучше не надо)$", phrase):
            return VoiceIntent(text, declined=True)
        if "покуп" in phrase and _SECOND_ACTION.search(intent.text):
            return VoiceIntent(text, multiple_actions=True)
        if re.search(r"\bили (?:не надо|не нужно)$", phrase):
            return VoiceIntent(text, declined=True)
        if re.search(r"\bесли\b", phrase) and not re.match(r"(?:напомни|поставь напоминание)\b", phrase):
            return VoiceIntent(text, declined=True)
        if re.search(r"\b(?:таймер|будильник|напомни|разбуди)\b", phrase) and re.search(
                r"\b(?:без интернета|без сети|если я попрошу|в принципе|это команда)\b", phrase):
            return VoiceIntent(text, declined=True)
        if (re.match(r"(?:включи|выключи|запусти|поставь) ", phrase)
                and re.search(r"\bбез (?:интернета|сети|пульта)\b", phrase) and not phrase.startswith("поставь напоминание")):
            return VoiceIntent(text, declined=True)
    if not intent.declined and not intent.multiple_actions and _PLAY_REQUEST.match(intent.text):
        if _WITHDRAW_PLAY.search(intent.text):
            return VoiceIntent(text, declined=True)
    return intent


def request_body(text: str) -> str:
    """Форма запроса для проверки структуры. Исходный текст диктовки не заменяем."""
    return _POLITE.sub("", interpret_voice(text).text)


def _interpret(text: str) -> VoiceIntent:
    raw = text.strip()
    if not raw or _SELF.search(raw):
        return VoiceIntent(raw)
    # Only skip leading questions. Preserve commands, quoted text and explicit negation.
    questions = re.split(r"(?<=\?)\s+", raw, maxsplit=1)
    if len(questions) == 2 and not re.search(_REQUEST_VERB + r"|\bне (?:надо|нужно|стоит)\b", questions[0], re.I):
        tail = _POLITE.sub("", questions[1])
        if re.match(_REQUEST_VERB + r"\b", tail, re.I) or _WANT.match(tail) or _NEGATIVE.match(tail):
            raw = questions[1]
    plain = _POLITE.sub("", raw)
    if lead := _SPOKEN_LEAD.match(raw):
        request = raw[lead.end():]
        if not _ASK_ABOUT.search(request):
            plain = request
    phrase = normal(plain)
    # Resolve contrasting objects only for an explicit pause. A bare «стоп»
    # during selection still dismisses the list without touching either player.
    if not re.search(r'[?«»"“”…]|\.{2,}', raw):
        for target, other, command in (("фильм", "музыку", "поставь фильм на паузу"),
                                       ("музыку", "фильм", "останови музыку")):
            if re.fullmatch(rf"(?:останови|приостанови|поставь на паузу) не {other} а {target}|"
                            rf"(?:останови|приостанови|поставь на паузу) {target} а не {other}|"
                            rf"поставь {target} на паузу а не {other}|"
                            rf"не (?:трогай|останавливай) {other} (?:а )?поставь {target} на паузу", phrase):
                return VoiceIntent(command)
    if re.fullmatch(r"(?:стоп|останови) я (?:имела? в виду|про) (?:музыку|песню|трек)", phrase):
        if not re.search(r'[?«»"…]', raw):
            return VoiceIntent("останови музыку")
    if re.fullmatch(r"(стоп|останови) я (?:имела? в виду|про) фильм", phrase):
        if not re.search(r'[?«»"…]', raw):
            return VoiceIntent(phrase.split()[0] + " фильм")
    if re.fullmatch(r"не (?:включай|запускай|останавливай|продолжай) фильм (?:а |но )?(?:просто )?"
                    r"(?:скажи )?сколько(?: времени)? осталось(?: до конца(?: фильма)?)?(?: пожалуйста)?", phrase):
        return VoiceIntent("сколько осталось до конца фильма")
    if re.fullmatch(r"не (?:включай|запускай|останавливай) фильм (?:а |но )?(?:просто )?"
                    r"(?:скажи )?что (?:сейчас )?идет", phrase):
        return VoiceIntent("какой фильм сейчас идет")
    if re.match(r"не (?:надо |нужно |стоит )?(?:перематывай|перематывать|отматывай|отматывать|проматывай|"
                r"проматывать|начинай|начинать|возвращай|возвращать) (?:просмотр |показ )?(?:фильм|видео)\b", phrase):
        return VoiceIntent(raw, declined=True)
    if re.match(r"не (?:надо |нужно |стоит )?(?:останавливай|останавливать|приостанавливай|ставить|"
                r"продолжать|возобновлять|включай|запускай|снимай) (?:просмотр|фильм|видео)\b", phrase):
        return VoiceIntent(raw, declined=True)
    # A prohibition on writing may be followed by a read-only note search.
    # Preserve the whole utterance for the notes handler, including the prohibition.
    if re.fullmatch(r"не добавляй(?: ничего)?[ ,:]+(?:(?:найди|покажи) (?:заметку|заметки|в заметках)|"
                    r"какие у меня заметки) .+", raw, re.I):
        return VoiceIntent(raw)
    # Resolve only a closed set of read-only tails. Never execute arbitrary text after a refusal.
    if re.fullmatch(r"я продолжу все таймеры(?: кроме .+)?", phrase):
        return VoiceIntent(raw, declined=True)
    if "таймер" in phrase or re.match(r"не (?:отменяй|продлевай|трогай) ", phrase):
        if m := re.fullmatch(r"не (?:отменяй|продлевай|трогай) ([а-яa-z-]+) (?:а |но )?(?:просто |лучше )?"
                             r"(?:скажи )?сколько(?: времени)? осталось", phrase):
            if m[1] not in ("таймер", "таймеры", "все"):
                return VoiceIntent("сколько осталось на таймере " + m[1])
        if m := re.fullmatch(r"не (?:надо |нужно )?(?:отменяй|отменять|останавливай|меняй|продлевай|трогай) "
                             r"(таймер(?: [а-яa-z0-9-]+){0,3}? |все таймеры )"
                             r"(?:а |но )?(?:просто |лучше )?(покажи таймеры|(?:скажи )?"
                             r"(?:сколько(?: времени)? осталось|(?:когда|во сколько) он сработает))", phrase):
            if m[2] == "покажи таймеры" or m[1] == "все таймеры ":
                return VoiceIntent("покажи таймеры")
            if m[2].endswith("он сработает"):
                return VoiceIntent("когда сработает " + m[1].rstrip())
            return VoiceIntent("сколько осталось на таймере" + m[1].rstrip().removeprefix("таймер"))
        if re.match(r"^(?:(?:лучше|пока|пожалуйста) )?не (?:надо |нужно |стоит |хочу )?"
                    r"(?:отменять|останавливай|останавливать|приостанавливать|продлевать|удалять|убирай|"
                    r"возобновлять|продолжать|запускать|запускай|ставить|"
                    r"переименовывай|переименовывать|называй|меняй|менять|трогай|трогать|поменяй|переименуй|назови)\b", phrase) or re.fullmatch(
                r"(?:отменять|отменить|отмени|останавливать|останови|удалять|удали|продлевать|продли|"
                r"переименовывать|переименовать|переименуй|менять|трогать|ставить) .+ (?:пока )?не (?:надо|нужно|стоит)", phrase):
            return VoiceIntent(raw, declined=True)
    if _NEGATIVE.match(plain) or re.match(
            r"^(?:(?:я )?не хочу|(?:мне )?не нужно|не надо) (?:смотреть|слушать|включать|выключать|запускать|убирать)\b", plain, re.I):
        return VoiceIntent(raw, declined=True)
    if re.fullmatch(r"(?:продолжай|продолжи|возобнови) воспроизведение(?: пожалуйста)?[.!]*", plain, re.I):
        # Without a named player, use the same ambiguity checks as for bare «продолжай».
        return VoiceIntent("продолжай")
    if listing := _schedule_list(plain):
        return VoiceIntent("покажи " + listing)
    wanted = _WANT.sub("", plain)
    wants_action = wanted != plain
    result = re.fullmatch(r"(?:сделай(?: так)?[ ,]+чтобы|пусть) (.+)", plain, re.I)
    goal = result[1] if result else wanted[6:] if wants_action and wanted.lower().startswith("чтобы ") else ""
    if goal:
        if _NO_ACTION_TAIL.search(goal):
            return VoiceIntent(raw, declined=True)
        if _SECOND_ACTION.search(goal):
            return VoiceIntent(raw, multiple_actions=True)
        for pattern, rewrite in _RESULT_PHRASES:
            if match := re.fullmatch(pattern, normal(goal)):
                return VoiceIntent(rewrite(match))
    if wants_action and (clause := re.match(r"^чтобы ты (\w+)\b", wanted, re.I)):
        verb = _SUBJUNCTIVE.get(clause[1].lower())
        if verb:
            wanted = verb + wanted[clause.end():]
    # These are viewing/listening requests. An ordinary question about a title is unchanged.
    media = re.fullmatch(r"(?:оформи(?:ть)?|начни|начать|запусти|запустить) просмотр (фильма|сериала) (.+)", wanted, re.I)
    if media:
        if _NO_ACTION_TAIL.search(media[2]) or _CANCEL_PLAY.search(media[2]):
            return VoiceIntent(raw, declined=True)
        if _SECOND_ACTION.search(media[2]):
            return VoiceIntent(raw, multiple_actions=True)
        kind = "фильм" if media[1].lower() == "фильма" else "сериал"
        return VoiceIntent(f"включи {kind} " + _SPOKEN_TAIL.sub("", media[2]))
    proposed = plain != raw or wants_action
    movie = re.fullmatch(r"(?:посмотреть|посмотрим|глянуть|глянем)\s+(.+)", wanted, re.I)
    if movie and proposed and not re.match(r"что(?:[ -]|$)", movie[1], re.I):
        if _NO_ACTION_TAIL.search(movie[1]) or _CANCEL_PLAY.search(movie[1]):
            return VoiceIntent(raw, declined=True)
        if _SECOND_ACTION.search(movie[1]):
            return VoiceIntent(raw, multiple_actions=True)
        title = _SPOKEN_TAIL.sub("", movie[1])
        title = re.sub(r"^кино\s+", "фильм ", title, flags=re.I)
        return VoiceIntent("включи " + (title if re.match(r"(?:фильм|сериал|видео)\b", title, re.I) else "видео " + title))
    music = re.fullmatch(r"(?:послушать|послушаем|слушать)\s+(.+)", wanted, re.I)
    if music and proposed:
        if _NO_ACTION_TAIL.search(music[1]) or _CANCEL_PLAY.search(music[1]):
            return VoiceIntent(raw, declined=True)
        if _SECOND_ACTION.search(music[1]):
            return VoiceIntent(raw, multiple_actions=True)
        title = _SPOKEN_TAIL.sub("", music[1])
        return VoiceIntent("включи " + (title if re.match(r"(?:песню|трек|музыку|альбом|группу|радио)\b", title, re.I) else "музыку " + title))
    schedule = re.fullmatch(r"(таймер|будильник) (на [\w :]+?)[ ,]+(?:пожалуйста[ ,]+)?(поставь|установи)[.!]?", wanted, re.I)
    if schedule:
        # Only move the verb if the entire middle phrase is a time, never a label.
        from .assistant_time import when
        due, repeat, rest = when(schedule[2])
        if due is not None and not repeat and not rest:
            wanted = f"{schedule[3]} {schedule[1].lower()} {schedule[2]}"
    first = _OBJECT_FIRST.fullmatch(wanted)
    if first:
        subject, verb, tail = first.groups()
        wanted = f"{verb} {subject}{tail}"
    read_question = re.fullmatch(r"(?:покажи|показать|скажи|сказать|расскажи|подскажи|подсказать)[ ,]+"
                                 r"((?:какие есть|который|сколько|какой|какая|какое)\b.+)", wanted, re.I)
    if read_question:
        return VoiceIntent(read_question[1])
    if normal(wanted) in ("покажи список покупок", "покажи список дел"):
        return VoiceIntent(normal(wanted).removeprefix("покажи "))
    if wants_action and normal(wanted) in ("музыку", "музыки", "музычку"):
        return VoiceIntent("включи музыку")
    if wants_action and (purchase := re.fullmatch(r"купить (.+)", wanted, re.I)):
        if "?" in raw:
            return VoiceIntent("в списке покупок есть " + purchase[1])
        return VoiceIntent("добавь в список покупок " + purchase[1])
    verb_match = re.match(_REQUEST_VERB + r"\b", wanted, re.I)
    if not verb_match:
        if wants_action and re.match(r"(?:таймер|будильник|напоминание)\b", wanted, re.I):
            return VoiceIntent("поставь " + wanted)
        return VoiceIntent(text)
    verb = verb_match[0].lower()
    rest = wanted[verb_match.end():]
    if verb not in {"запиши", "записать", "сохрани", "сохранить", "напомни", "напомнить", "запомни", "запомнить"}:
        rest = _SPOKEN_TAIL.sub("", rest)
    if _DEVICE_ONLY.match(_IMPERATIVES.get(verb, verb)) or verb in {"покажи", "показать", "установи", "установить"}:
        rest = re.sub(r"^[ ,:]+(?:(?:мне|нам)[ ,:]+)?пожалуйста[ ,:]+(?=\w)", " ", rest, flags=re.I)
    if verb in {"включи", "включить", "поставь", "поставить", "запусти", "запустить", "покажи", "показать"}:
        rest = re.sub(r"^\s+(?:мне|нам)\b", "", rest, flags=re.I)
    rendered = _IMPERATIVES.get(verb, verb) + rest
    # Check the normalized verb and the whole tail. Unsupported conditions must not
    # become titles, even when followed by «на телевизоре» or a polite suffix.
    control = re.match(r"(?:поставь (?:фильм|видео) на паузу|продолжи фильм (?:с паузы|дальше|с этого места)|"
                       r"поставь фильм (?:сначала|с начала|с самого начала)|"
                       r"поставь на паузу (?:фильм|видео))\b(.*)", normal(rendered))
    if control and not re.search(r'[«»"“”]', raw):
        if not re.fullmatch(r"(?: на телевизоре| на тв| в эмби)?(?: пожалуйста)?", control[1]):
            return VoiceIntent(raw, declined=True)
        if re.search(r"\?|…", raw):
            return VoiceIntent(raw, declined=True)
    if re.fullmatch(r"поставь[ ,]+(?:музыку на паузу|на паузу музыку)(?: пожалуйста)?[.!?]*", rendered, re.I):
        return VoiceIntent("останови музыку")
    cancel_play = _PLAY_REQUEST.match(rendered) and _CANCEL_PLAY.search(rendered)
    if _DEVICE_ONLY.match(rendered) and (_NO_ACTION_TAIL.search(rendered) or cancel_play):
        # Leave explicit catalogue 'find, don't play' and suggestions to their read-only route.
        if not re.search(r"\b(?:предложи|подбери|просто покажи)\b", rendered, re.I):
            return VoiceIntent(raw, declined=True)
    if _DEVICE_ONLY.match(rendered) and _SECOND_ACTION.search(rendered):
        return VoiceIntent(raw, multiple_actions=True)
    return VoiceIntent(rendered)


def unhandled_device_request(text: str) -> bool:
    phrase = normal(text)
    if re.match(r"(?:покажи|прочитай|найди) (?:как|почему|зачем|инструкцию)\b", phrase):
        return False
    return bool(re.match(r"(?:" + _REQUEST_VERB + r"|сделай|пусть)\b", phrase) and re.search(
        r"\b(?:пылесос\w*|лоток|лотк\w*|телевизор\w*|тв|эмби|emby|таймер\w*|будильник\w*|"
        r"фильм\w*|сериал\w*|музык\w*|трек\w*|озвучк\w*|сценари\w*|заметк\w*|покупк\w*)\b", phrase))
