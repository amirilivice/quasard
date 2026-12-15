"""Локальные команды, которые выполняем без LLM (быстро и надёжно)."""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field

from .protocol import client_action
from .phrases import strip_wake_word

_NUMS = {
    "ноль": 0, "один": 1, "одна": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5,
    "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "максимум": 10, "минимум": 1,
}


@dataclass
class IntentResult:
    text: str = ""  # что сказать (пусто — молча)
    directives: list[dict] = field(default_factory=list)
    reset_dialog: bool = False
    end_dialog: bool = False
    kind: str = ""  # "" — обычный ответ; "queue" — read-only вопрос об очереди; "music" — встроенная муз. команда


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е")).split())


# Only an entire request can end speech. A song, task or quote may contain the same words.
# Vosk sometimes splits «нахуй» or transcribes «не пизди» with a final «е».
_END_DIALOG = re.compile(
    r"(?:(?:ну|эй|пожалуйста|алиса) )*"
    r"(?:(?:(?:да|но|ты|уже) ){0,2}заткнись(?: заткнись){0,2}(?: уже| ты| алиса)?|"
    r"завали ебало|ебало завали|не пизд[ие]|(?:иди|пошла) на ?хуй|"
    r"замолчи|выключись|стоп|stop)(?: пожалуйста)?"
)


def is_end_dialog(text: str) -> bool:
    return _END_DIALOG.fullmatch(_norm(strip_wake_word(text))) is not None


def _volume(text: str, t: str) -> IntentResult | None:
    """Меняем уровень только по полной команде, без поиска первого числа в тексте."""
    if not re.search(r"\bгромкост[ьи]\b", t):
        return None
    if re.search(r"\bне\b", t):
        return IntentResult("Хорошо, громкость не меняю.")
    request = re.fullmatch(
        r"(?P<verb>сделай |поставь |установи |выставь |задай |измени |поменяй |можно )?"
        r"(?:уровень громкости|громкость)(?: на колонке)? (?:на |до )?"
        r"(?P<value>\w+)(?P<percent> процент(?:а|ов)?)?", t)
    # Короткий вопрос о текущем уровне ничего не меняет.
    if request and not request["verb"] and text.rstrip().endswith("?"):
        request = None
    if request and not re.search(r"[-−]\s*\d", text):
        value = request["value"]
        digits = int(value) if re.fullmatch(r"[0-9]{1,3}", value) else None
        if request["percent"] or "%" in text:
            # Сохраняем точное соответствие уровня и процентов. Без округления.
            if digits is None:
                level = next((i for i in range(10) if _number(i * 10) == value), None)
                if value == "сто":
                    level = 10
            else:
                level = digits // 10 if digits % 10 == 0 else None
        else:
            level = digits if digits is not None else _NUMS.get(value)
            if value == "полную":
                level = 10
        if level is not None and 0 <= level <= 10:
            return IntentResult(directives=[client_action("sound_set_level",
                                                          {"new_level": level, "new_percent_level": level * 10})])
    return IntentResult("Громкость не меняю. Можно задать уровень от нуля до десяти, например «громкость на пять».")


def match(text: str, timezone: str = "Europe/Moscow") -> IntentResult | None:
    t = _norm(strip_wake_word(strip_wake_word(text)))
    t = re.sub(r"^(алиса|слушай алиса)\s+", "", t)
    words = t.split()
    if not words:
        return None

    if is_end_dialog(t):
        return IntentResult(end_dialog=True)

    if re.fullmatch(r"(?:включи|выключи|приглуши|погаси)(?: основной|главный|верхний)? (?:свет|лампу|светильник|люстру)(?: пожалуйста)?", t):
        return IntentResult("Светильник пока не подключён к голосовому управлению.")

    clock_query = re.sub(r"^(?:(?:пожалуйста|скажи|подскажи) )+| пожалуйста$", "", t)
    date_query = " ".join(re.sub(r"\b(?:сегодня|сейчас)\b", " ", clock_query).split())
    if re.fullmatch(r"(?:(?:какая|какое|какой) (?:дата|число)|какой день(?: недели)?|дат[ау]|сегодняшн(?:яя|юю) дат[ау]|число)", date_query):
        now = datetime.now(ZoneInfo(timezone))
        weekdays = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
        months = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
        return IntentResult(f"Сегодня {weekdays[now.weekday()]}, {_day_words(now.day)} {months[now.month - 1]} {_year_words(now.year)} года.")
    if re.fullmatch(r"(?:сейчас )?(?:который (?:сейчас )?час|сколько (?:сейчас )?(?:времени|время)(?: сейчас)?|какое (?:сейчас )?время|текущее время|время(?: сейчас)?)", clock_query):
        now = datetime.now(ZoneInfo(timezone))
        return IntentResult(f"Сейчас {_number(now.hour)} {_plural(now.hour, 'час', 'часа', 'часов')} "
                            f"{_number(now.minute, feminine=True)} {_plural(now.minute, 'минута', 'минуты', 'минут')}.")

    if re.fullmatch(r"(хватит|молчи|отмена|тихо|помолчи)( пожалуйста)?", t):
        return IntentResult()

    polite = " ".join(re.sub(r"\bпожалуйста\b", " ", t).split())
    volume = " ".join(re.sub(r"\b(?:чуть|немного|чуточку|слегка)\b", " ", polite).split())
    if not text.rstrip().endswith("?"):
        correction = re.fullmatch(r"не (?:по)?(громче|тише) а (?:по)?(тише|громче)", volume)
        if correction and correction[1] != correction[2]:
            volume = correction[2]
    _what = r"( музыку| музыка| звук| громкость| песню| трек)?"
    if re.fullmatch(r"(музыку|звук|громкость),? (?:потише|тише)(?:,? пожалуйста)?", volume):
        return IntentResult(directives=[client_action("sound_quiter")])
    if re.fullmatch(r"(музыку|звук),? (?:погромче|громче)(?:,? пожалуйста)?", volume):
        return IntentResult(directives=[client_action("sound_louder")])
    if re.fullmatch(r"приглуши(?: музыку| звук| громкость| телевизор| колонку)?(?:,? пожалуйста)?", volume):
        return IntentResult(directives=[client_action("sound_quiter")])
    if re.fullmatch(r"(убавь|прибавь)(?: звук| громкость| музыку)?(?: на колонке)?(?:,? пожалуйста)?", volume):
        return IntentResult(directives=[client_action("sound_quiter" if volume.startswith("убавь") else "sound_louder")])
    if re.fullmatch(rf"(сделай|сделать|поставь|можно)?{_what} ?(погромче|громче|прибавь|увеличь громкость|еще громче)"
                    rf"{_what}", volume):
        return IntentResult(directives=[client_action("sound_louder")])
    if re.fullmatch(rf"(сделай|сделать|поставь|можно)?{_what} ?(потише|тише|убавь|уменьши громкость|еще тише)"
                    rf"{_what}", volume):
        return IntentResult(directives=[client_action("sound_quiter")])  # именно quiter — так у Яндекса
    if result := _volume(text, polite):
        return result

    if re.search(r"\b(включи|запусти)\b.*\b(блютуз|bluetooth)\b", t):
        return IntentResult("Включаю блютуз.", [client_action("start_bluetooth")])
    if re.search(r"\b(выключи|отключи)\b.*\b(блютуз|bluetooth)\b", t):
        return IntentResult("Выключаю блютуз.", [client_action("stop_bluetooth")])

    if re.fullmatch(r"(давай )?(начнем сначала|новый (диалог|разговор)|забудь (все|наш разговор)|сбрось (диалог|контекст))", t):
        return IntentResult("Хорошо, начнём заново.", reset_dialog=True)
    return None


def route(text: str, timezone: str = "Europe/Moscow") -> IntentResult | None:
    """Единый диспетчер встроенных маршрутов для ОБОИХ каналов.

    Голос (uniproxy) ходит через match()/match_music() напрямую — они остаются
    совместимыми обёртками. Панель/чат (/assistant/ask) и любой будущий потребитель
    вызывают route(): сначала общий match(), затем match_music(); результат один,
    фразы «что дальше в очереди ЗГПД?» одинаково распознаются во всех каналах.

    «queue» возвращается не пустым текстом (панель не уходит в LLM и не озвучивает
    служебный маркер), а kind="queue" — вызывающий слой сам строит ответ об очереди
    (голос уже умеет в uniproxy._queue_preview).
    """
    r = match(text, timezone)
    if r is not None:
        return r
    m = match_music(text)
    if m is None:
        return None
    action, query = m
    if action == "queue":
        return IntentResult(text="Вопрос об очереди обрабатывается голосовым слоем.", kind="queue")
    if action in ("wave", "search", "next", "prev", "pause", "resume", "what", "like", "dislike", "enqueue"):
        reply = "Музыкальная команда колонке: " + action + ((" «" + query + "»") if query else "")
        return IntentResult(text=reply + ". Её запускает колонка голосом — панель плеером не управляет.", kind="music")
    return None


def _plural(n: int, one: str, few: str, many: str) -> str:
    return many if 11 <= n % 100 <= 14 else one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def _number(n: int, feminine: bool = False) -> str:
    units = ["ноль", "одна" if feminine else "один", "две" if feminine else "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять",
             "десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать"]
    if n < 20:
        return units[n]
    return ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят", "девяносто"][n // 10] + (" " + units[n % 10] if n % 10 else "")


def _day_words(day: int) -> str:
    first = ("", "первое", "второе", "третье", "четвёртое", "пятое", "шестое", "седьмое", "восьмое", "девятое",
             "десятое", "одиннадцатое", "двенадцатое", "тринадцатое", "четырнадцатое", "пятнадцатое",
             "шестнадцатое", "семнадцатое", "восемнадцатое", "девятнадцатое")
    if day < 20:
        return first[day]
    if day in (20, 30):
        return "двадцатое" if day == 20 else "тридцатое"
    return _number(day // 10 * 10) + " " + first[day % 10]


def _year_words(year: int) -> str:
    # Родительный падеж: «две тысячи двадцать шестого года». Никаких цифр в TTS.
    thousands = ("", "тысяча", "две тысячи", "три тысячи", "четыре тысячи", "пять тысяч",
                 "шесть тысяч", "семь тысяч", "восемь тысяч", "девять тысяч")
    hundreds = ("", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот")
    first = ("", "первого", "второго", "третьего", "четвёртого", "пятого", "шестого", "седьмого", "восьмого", "девятого",
             "десятого", "одиннадцатого", "двенадцатого", "тринадцатого", "четырнадцатого", "пятнадцатого",
             "шестнадцатого", "семнадцатого", "восемнадцатого", "девятнадцатого")
    tens = {20: "двадцатого", 30: "тридцатого", 40: "сорокового", 50: "пятидесятого", 60: "шестидесятого",
            70: "семидесятого", 80: "восьмидесятого", 90: "девяностого"}
    k, h, rest = year // 1000, year % 1000 // 100, year % 100
    if rest:
        ending = first[rest] if rest < 20 else tens[rest] if rest % 10 == 0 else _number(rest // 10 * 10) + " " + first[rest % 10]
        return " ".join(x for x in (thousands[k], hundreds[h], ending) if x)
    if h:
        ending = ("", "сотого", "двухсотого", "трёхсотого", "четырёхсотого", "пятисотого",
                  "шестисотого", "семисотого", "восьмисотого", "девятисотого")[h]
        return " ".join(x for x in (thousands[k], ending) if x)
    return ("", "тысячного", "двухтысячного", "трёхтысячного", "четырёхтысячного", "пятитысячного",
            "шеститысячного", "семитысячного", "восьмитысячного", "девятитысячного")[k]


# ------------------------------------------------------------------ музыка

_PLAY = r"(включи|включай|поставь|запусти|сыграй|играй|давай послушаем|хочу послушать)"
_WAVE = r"(музыку|музычку|что нибудь|что-нибудь|мою волну|волну|мою музыку|любимое|радио)"


def resume_after_return(text: str) -> bool:
    back = r"я (?:вернул(?:ся|ась)|снова здесь)"
    resume = r"(?:давай )?(?:дальше|продолжай|продолжим)(?: давай)?"
    return not text.rstrip().endswith("?") and bool(re.fullmatch(
        rf"(?:ну )?(?:{resume} {back}|{back} {resume})(?: пожалуйста)?", _norm(text)))


def volume_request(text: str) -> bool:
    return bool(re.match(r"поставь (?:пожалуйста )?(?:громкость|уровень громкости|(?:по)?громче|(?:по)?тише)\b",
                         _norm(text)))


def named_song(text: str) -> bool:
    return bool(re.fullmatch(_PLAY + r" (?:пожалуйста )?(?:песню|трек|композицию) .+", _norm(text)))


def match_music(text: str) -> tuple[str, str] | None:
    """Музыкальная команда -> (действие, запрос).

    Действия: wave, search, next, prev, pause, resume, what, like, dislike."""
    t = _norm(strip_wake_word(strip_wake_word(text)))
    if not t:
        return None
    # «мне нравится», «эта песня мне не нравится»… — короткая фраза-оценка, а не вопрос («что тебе нравится?»)
    words = t.split()
    is_rating = len(words) <= 6 and words[0] not in ("что", "кто", "почему", "как", "какая", "какой", "какие") \
        and "тебе" not in words and not text.strip().endswith("?")
    if re.fullmatch(r"(поставь )?дизлайк|дизлайкни|убери (эту песню|этот трек)|не надо такое", t) or \
            (is_rating and re.search(r"\bне (нравится|понравилось|нравятся)\b", t) and not (re.search(r"\b(фильм\w*|сериал\w*|телевизор\w*|кино)\b", t) and not re.search(r"\b(песн\w*|трек\w*|саундтрек\w*|музык\w*)\b", t))):
        return "dislike", ""
    if re.fullmatch(r"(поставь )?лайк|лайкни|добавь в (любимые|избранное|понравившиеся|мне нравится)|"
                    r"(классная|крутая|отличная) (песня|музыка|песенка)", t) or \
            (is_rating and re.search(r"\b(нравится|понравилось|нравятся)\b", t) and not (re.search(r"\b(фильм\w*|сериал\w*|телевизор\w*|кино)\b", t) and not re.search(r"\b(песн\w*|трек\w*|саундтрек\w*|музык\w*)\b", t))):
        return "like", ""
    if re.fullmatch(r"(дальше|следующий( трек)?|следующую( песню)?|следующая( песня)?|переключи( трек| песню)?|"
                    r"другую( песню)?|пропусти(?: эту)?(?: песню| трек)?|включи следующ\w+( трек| песню)?|некст)( пожалуйста)?", t):
        return "next", ""
    # «включи музыку дальше», «музыку дальше» — следующий трек, а не поиск по слову «дальше»
    if re.fullmatch(_PLAY + r" (?:пожалуйста )?(?:музыку|музычку|музыка|волну|мою волну|трек|песню)?"
                    r"(?: пожалуйста)? дальше(?: пожалуйста)?", t):
        return "next", ""
    if re.fullmatch(r"(музыку|музычку|музыка|волну|мою волну)( пожалуйста)? дальше(?: пожалуйста)?", t):
        return "next", ""
    if re.fullmatch(r"(назад|предыдущ\w+( трек| песн\w+)?|верни( предыдущ\w+)?( трек| песню)?|включи предыдущ\w+( трек| песню)?)"
                    r"( пожалуйста)?", t):
        return "prev", ""
    if re.fullmatch(r"стоп (?:выключи|останови) (?:музыку|песню|трек)(?: пожалуйста)?", t):
        return "pause", ""
    if re.fullmatch(r"(?:стоп|хватит)(?: музыку| играть| песню| трек)?|пауза|на паузу|поставь на паузу(?: музыку| песню| трек)?|останови( музыку)?|выключи музыку( пожалуйста)?", t):
        return "pause", ""
    if re.fullmatch(r"(продолжи|продолжить|продолжим|продолжай|играй дальше|сними с паузы|возобнови|возобновить)( музыку)?( пожалуйста)?", t):
        return "resume", ""
    if re.fullmatch(r"(что|кто)(?: у меня)?(?: сейчас| это)?(?:(?: за (?:песня|трек))(?: играет| поет| звучит)?|(?: играет| поет| звучит))(?: сейчас)?(?: на колонке)?|"
                    r"(?:что|кто) за (?:песня|трек)(?: сейчас)?(?: играет| поет| звучит)?(?: на колонке)?|"
                    r"(?:какой|какая) (?:трек|песня)(?: сейчас)?(?: играет| поет| звучит)?(?: на колонке)?|"
                    r"как называется (эта )?(песня|трек)|"
                    r"(какая|сколько) (уже )?минут\w*(?: уже)?(?: играет| проиграл| пошло)?|(?:на|в) какой минуте", t):
        return "what", ""
    # «Что дальше в очереди ЗГПД?», «Какие три песни дальше?», «А после этой что?» —
    # read-only вопрос об очереди; одиночное «дальше» остаётся переключением трека.
    if re.fullmatch(r"что(?: сейчас| вообще| будет)?(?: дальше| ещё| еще)(?: в очереди)?(?: в згпд| згпд)?|"
                    r"что(?: сейчас| вообще)?(?: будет)? в очереди(?: что)?(?: сейчас)?(?: в згпд| згпд)?|"
                    r"что (?:после|за) (?:этой|этого|текущей|нее|ней)(?: песни| трека| композиции)?(?: будет| играет)?|"
                    r"(?:а |ну )?после (?:этой|этого|текущей|нее|ней|этих)(?: песни| трека| композиции)? что(?: дальше| будет)?|"
                    r"какие(?: \w+){0,2} (?:песн\w*|трек\w*|композици\w*|следующ\w*|дальше)(?: \w+)?(?: дальше| будут| ещё)?", t):
        return "queue", ""
    if re.fullmatch(r"(?:музыку|музычку) (?:какую нибудь|какую то|любую) "
                    r"(?:поставь|включи|запусти)(?: пожалуйста)?", t):
        return "wave", ""
    m = re.fullmatch(_PLAY + r"( пожалуйста)?( " + _WAVE + r")?( пожалуйста)?", t)
    if m:
        return "wave", ""
    # без глагола — частый ответ в продолжении диалога: «Музыку», «Мою волну давай»
    if re.fullmatch(r"(давай |ну )?(музыку|музычку|мою волну|волну|музыка)( давай| включи| пожалуйста)?", t):
        return "wave", ""
    # «поставь песню X следующим», «добавь X в очередь» — вставка в текущую очередь
    m = re.fullmatch(r"(?:поставь|добавь|запиши|положи)\s+(.+?)\s+"
                     r"(?:в очередь|очередью|следующим треком|следующей песней|следующим|следующей|"
                     r"после текущ\w+)(?: в згпд)?( пожалуйста)?", t)
    if m:
        return "enqueue", re.sub(r"(?:^|\s)пожалуйста(?:\s|$)", " ", m.group(1)).strip()
    m = re.fullmatch(r"(?:добавь|положи|запиши) в очередь\s+(.+?)(?: пожалуйста)?$", t)
    if m:
        return "enqueue", re.sub(r"\s+пожалуйста$", "", m.group(1)).strip()
    if volume_request(t):
        return None
    m = re.fullmatch(_PLAY + r"( пожалуйста)?( песню| песни| трек| композицию| альбом| группу| исполнителя| плейлист)? (.+)", t)
    if m:
        query = re.sub(r"\s+пожалуйста$", "", m.group(4)).strip()
        if not m.group(3):
            _adv = re.match(r"(погромче|потише)\s+(.+)", query)
            if _adv:
                query = _adv[2].strip()
            elif query in ("погромче", "потише"):
                return None
        _guard_q = query
        if not m.group(3):
            _mods = {"новый", "новая", "новое", "старый", "старая", "старое", "мой", "моя", "мое", "мои",
                     "мне", "весь", "вся", "все", "этот", "эта", "это", "тот", "та", "те",
                     "самый", "самая", "самое", "самые", "мою", "моего", "моей", "меня",
                     "твой", "твоя", "твое", "свой", "своя", "свое"}
            _toks = _guard_q.split()
            _strip_n = 0
            while _toks and _toks[0].lower() in _mods and _strip_n < 2:
                _toks.pop(0)
                _strip_n += 1
            _guard_q = " ".join(_toks)
        if not m.group(3) and re.fullmatch(r"(помодоро|пылесос\w*|робот\w*|сценари\w*|напоминани\w*|уборк\w*|лоток|фильм\w*|сериал\w*|субтитр\w*)\b.*", _guard_q):
            return None
        if query.startswith("на паузу") and "таймер" in query:
            return None
        if query and (m.group(3) or not re.fullmatch(r"(свет|блютуз|bluetooth|телевизор|будильник|таймер|все таймеры)\b.*", _guard_q)):
            return "search", query
    return None
