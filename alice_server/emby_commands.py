"""Русские команды ТВ/Emby. Разбор не выполняет действий и не обращается к LLM."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .phrases import normal, strip_wake_word


@dataclass(frozen=True)
class Command:
    action: str
    title: str = ""
    kind: str = ""
    value: float = 0
    season: int = 0
    episode: int = 0
    from_start: bool = False
    item_id: str = ""



def audio_name(text: str) -> str:
    key = normal(text).replace(" ", "")
    if key in {"redheadsound", "редхедсаунд", "рэдхэдсаунд", "редхэдсаунд", "рэдхедсаунд", "рхс", "rhs"}:
        return "redheadsound"
    return {"винмедиа": "winmedia", "тивишоус": "tvshows"}.get(key, key)


_ONES = "ноль один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать".split()
_NUMBERS = dict(zip(_ONES, range(20)))
_NUMBERS.update(dict(zip("двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто".split(), range(20, 100, 10))))
_NUMBERS.update(dict(zip("сто двести триста четыреста пятьсот шестьсот семьсот восемьсот девятьсот".split(), range(100, 1000, 100))))
_NUMBERS.update({"одну": 1, "одна": 1, "две": 2})
_NUMBERS.update({"одного": 1, "одной": 1, "двух": 2, "трех": 3, "четырех": 4, "пяти": 5,
                 "шести": 6, "семи": 7, "восьми": 8, "девяти": 9, "десяти": 10,
                 "двадцати": 20, "тридцати": 30, "сорока": 40, "двухсот": 200, "ста": 100})
for _value, _forms in enumerate((
    "первый первую первая первого первой", "второй вторую вторая второго", "третий третью третья третьего третьей",
    "четвертый четвертую четвертая четвертого четвертой", "пятый пятую пятая пятого пятой",
    "шестой шестую шестая шестого", "седьмой седьмую седьмая седьмого",
    "восьмой восьмую восьмая восьмого", "девятый девятую девятая девятого девятой", "десятый десятую десятая десятого десятой",
), 1):
    _NUMBERS.update(dict.fromkeys(_forms.split(), _value))
for _value, _stem in ((11, "одиннадцат"), (11, "одинадцат"), (12, "двенадцат"), (13, "тринадцат"), (14, "четырнадцат"),
                      (15, "пятнадцат"), (16, "шестнадцат"), (17, "семнадцат"), (18, "восемнадцат"),
                      (19, "девятнадцат"), (20, "двадцат"), (30, "тридцат"), (40, "сороков"),
                      (50, "пятидесят"), (60, "шестидесят"), (70, "семидесят"), (80, "восьмидесят"), (90, "девяност")):
    _NUMBERS.update({_stem + ending: _value for ending in ("ый", "ую", "ая", "ого", "ой")})


def spoken_numbers(text: str) -> str:
    out, value, thousands = [], None, 0
    for word in text.split() + [""]:
        if word in _NUMBERS:
            value = (value or 0) + _NUMBERS[word]
        elif word in ("тысяча", "тысячи", "тысяч", "тысячу"):
            thousands += (value or 1) * 1000
            value = 0
        else:
            if value is not None:
                out.append(str(thousands + value))
                value, thousands = None, 0
            if word:
                out.append(word)
    return " ".join(out)


def _text(text: str) -> str:
    text = re.sub(r"(?<=\d)[.,](?=\d)", " decimalpoint ", text)
    text = re.sub(r"(?<=\d):(?=\d)", " timecolon ", text)
    text = normal(strip_wake_word(text)).replace(" decimalpoint ", ".").replace(" timecolon ", ":")
    text = re.sub(r"\b(\d+)\s+(?:го|й|ю|ый|ой|ая|ого)\b", r"\1", text)
    text = re.sub(r"^(?:(?:пожалуйста|можешь) )+| пожалуйста$", "", text)
    verb, _, rest = text.partition(" ")
    verb = {"включить": "включи", "выключить": "выключи", "поставить": "поставь",
            "запустить": "запусти", "продолжить": "продолжи", "продолжим": "продолжи", "возобновить": "возобнови",
            "остановить": "останови", "приостановить": "приостанови", "перемотать": "перемотай",
            "открыть": "открой", "закрыть": "закрой", "пропустить": "пропусти",
            "прибавить": "прибавь", "убавить": "убавь", "отметить": "отметь",
            "добавить": "добавь", "удалить": "удали", "выбрать": "выбери", "вернуть": "верни"}.get(verb, verb)
    return verb + (" " + rest if rest else "")


def _duration(text: str) -> float | None:
    text = text.replace("полторы минуты", "90 секунд").replace("полминуты", "30 секунд").replace("полчаса", "30 минут")
    text = spoken_numbers(text)
    if text in ("секунду", "минуту", "час"):
        text = "1 " + text
    parts = list(re.finditer(r"(\d+(?:\.\d+)?)\s*(час\w*|минут\w*|мин|секунд\w*|сек)\b", text))
    if not parts or re.sub(r"\s|\bи\b", "", re.sub(r"\d+(?:\.\d+)?\s*(?:час\w*|минут\w*|мин|секунд\w*|сек)\b", "", text)):
        return None
    return sum(float(p[1]) * (3600 if p[2].startswith("час") else 60 if p[2].startswith("мин") else 1) for p in parts)


def _speed(text: str) -> float | None:
    if text in ("полтора", "полторы", "один с половиной", "одна с половиной"):
        return 1.5
    text = re.sub(r"\b(?:целая|целых|точка|запятая)\b", " dot ", text)
    text = spoken_numbers(text)
    text = re.sub(r" (?:сотых|десятых|раза|раз)$", "", text)
    text = text.replace(" dot ", ".")
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    return None


# Match complete controls before «поставь фильм <название>». A quoted title stays a title.
_MOVIE_CONTROL = {
    "pause": re.compile(r"(?:поставь )?(?:фильм|просмотр(?: фильма)?|видео) на паузу|"
                        r"поставь на паузу (?:фильм|просмотр(?: фильма)?|видео)|"
                        r"приостанови (?:фильм|просмотр(?: фильма)?|видео)|останови фильм"),
    "duration": re.compile(r"сколько(?: времени)? (?:длится|идет по времени) фильм|какая (?:длина|длительность) фильма"),
    "rate": re.compile(r"какая (?:сейчас )?скорость (?:просмотра )?фильма|на какой скорости (?:сейчас )?идет фильм"),
    "middle": re.compile(r"(?:перемотай|промотай|переведи) фильм (?:на середину|до середины)|перейди к середине фильма"),
    "start": re.compile(r"(?:начни|поставь|перемотай) фильм (?:сначала|с начала|с самого начала|в начало)|"
                        r"(?:вернись|перейди) (?:к началу|в начало) фильма"),
    "resume": re.compile(r"(?:продолжи|возобнови) фильм (?:дальше|с этого места)|"
                         r"сними (?:фильм|видео|просмотр(?: фильма)?) с паузы|"
                         r"(?:продолжи|возобнови) (?:просмотр фильма|фильм с паузы)|"
                         r"(?:продолжи|возобнови) смотреть фильм"),
    "stop": re.compile(r"(?:стоп|выключи) фильм|(?:заверши|закончи|останови) просмотр фильма"),
    "what": re.compile(r"какой фильм (?:сейчас )?идет|что (?:сейчас )?за фильм|"
                       r"что за фильм(?: сейчас)?(?: идет)?|какой фильм (?:я|мы) (?:сейчас )?смотр(?:ю|им)"),
    "remaining": re.compile(r"сколько(?: еще| времени){0,2} осталось (?:до конца фильма|смотреть фильм)|"
                            r"сколько (?:еще )?до конца фильма|через сколько закончится фильм"),
    "position": re.compile(r"на какой минуте (?:сейчас )?фильм|на какой минуте (?:мы|я) остановил(?:ись|ся|ась)|"
                           r"сколько (?:я|мы) уже смотр(?:ю|им) фильм|сколько (?:уже )?прошло с начала фильма"),
}


def _movie_seek(phrase):
    m = re.fullmatch(r"(отмотай|промотай|верни|перемотай|мотни) фильм"
                     r"(?: (вперед|назад))?(?: на)? (.+?)(?: (вперед|назад))?", phrase)
    if not m:
        return None
    if re.match(r"перемотай фильм (?:на отметку|к отметке|на момент) ", phrase):
        return None
    verb, first, amount, last = m.groups()
    implied = {"отмотай": "назад", "верни": "назад", "промотай": "вперед"}.get(verb)
    if amount in ("вперед", "назад") and not first and not last:
        last, amount = amount, "30 секунд"
    direction = first or last or implied
    if not direction or (first and last) or (implied and direction != implied):
        return Command("clarify")
    # Import lazily because assistant_time uses spoken_numbers from this module.
    from .assistant_time import interval_from
    if not re.fullmatch(r"[а-я0-9 ]+(?:\.\d+ [а-я]+)?", amount) or re.search(r"\b(?:минус|или|либо|не)\b|\bи$", amount):
        return Command("clarify")
    seconds, tail = interval_from("через " + amount)
    if tail.strip():
        return Command("clarify")
    if not seconds or seconds > 86400:
        return Command("clarify")
    return Command("seek", kind="current", value=seconds if direction == "вперед" else -seconds)


def current_video(phrase: str) -> Command | None:
    for action, pattern in _MOVIE_CONTROL.items():
        if pattern.fullmatch(phrase):
            return Command(action, kind="current")
    return _movie_seek(phrase)


def match(text: str, active: bool = False) -> Command | None:
    n = _text(text)
    aliases = r"(?:emby|эмби|эмбы|емби)"
    context = r"(?:на телевизоре|на тв|в телевизоре|в " + aliases + ")"
    explicit = bool(re.search(r"\b(?:телевизор\w*|тв|телик|фильм|сериал|видео|просмотр|воспроизведение|серию|серия|серии|сезон|субтитр\w*|озвучк\w*|(?:звуковую|звуковые|голосовую|голосовые) дорожк\w*)\b|\b" + aliases + r"\b", n))
    n = re.sub(r"^" + context + r"\s+|\s+" + context + r"$", "", n)
    if re.fullmatch(r"(?:включи|запусти) (?:телевизор|тв|телик)", n) or re.fullmatch(r"(?:включи|запусти|открой) " + aliases, n):
        return Command("on")
    if re.fullmatch(r"выключи (?:телевизор|тв|телик)", n):
        return Command("off")
    if re.search(r"\sи\s+(?:музык\w*|свет\w*|таймер\w*|радио|волн\w*|пылесос\w*|лоток|сценари\w*)", n) and not re.search(r'[«»"“”]', text):
        return None
    if not re.search(r'[«»"“”]', text) and (video := current_video(n)):
        if video.action in ("pause", "resume", "stop", "start", "middle", "seek") and re.search(
                r"\?|…|\.{2,}|[-−–]\s*\d|\d\s*[-−–]\s*\d", text):
            return Command("clarify")
        return video
    # Selectors do not depend on the position of the series title.
    request = re.fullmatch(r"(включи|поставь|запусти|найди|поищи|покажи|хочу посмотреть|давай посмотрим) (.+)", n)
    wish = re.fullmatch(r"хочу (.+)", n) if request is None else None
    if request or wish:
        rest = request[2] if request else wish[1]
        negative = r"\b(?:но\s+)?(?:не включай|не запускай|не воспроизводи|без запуска|просто покажи варианты)\b"
        lookup = bool(request and request[1] in ("найди", "поищи", "покажи")) or bool(re.search(negative, rest))
        rest = spoken_numbers(re.sub(negative, " ", rest))
        # A standalone «хочу» is a command only in the explicit «хочу 9 серию
        # ...» form with both numbers and a title. Do not route a wish like
        # «хочу сериал» or a discussion about an episode.
        if wish and not re.match(r"^\d+ (?:сери[юия]|эпизод)\b", rest):
            return None
        values = {}
        number = r"(?:\d+|последн\w*)"
        noun = r"(?:сезон\w*|сери[юия]|эпизод\w*)"
        pattern = r"(?:(?:\bна|\bс)\s+)?\b(" + number + r")\s+(" + noun + r")\b|\b(" + noun + r")\s+(" + number + r")\b"
        def extract(selector):
            value, word = (selector[1], selector[2]) if selector[1] else (selector[4], selector[3])
            key = "season" if word.startswith("сезон") else "episode"
            if key in values:
                return selector[0]
            values[key] = -1 if value.startswith("последн") else int(value)
            return " "
        bare = re.search(r"\b(\d+)\s+из\s+(\d+)\s+сезон\w*\b", rest)
        if bare:
            # «девятую из одиннадцатого сезона»: номер серии без существительного.
            values["episode"] = int(bare.group(1))
            values["season"] = int(bare.group(2))
            rest = rest[:bare.start()] + " " + rest[bare.end():]
        rest = re.sub(pattern, extract, rest)
        if values:
            rest = re.sub(context, " ", rest)
            rest = re.sub(r"\b(?:сериала|сериал|просто|варианты)\b", " ", rest)
            rest = re.sub(r"\bиз\b", " ", rest)
            title = " ".join(rest.split()).strip(" ,")
            if wish and (not title or not {"season", "episode"} <= values.keys()):
                return None
            return Command("find" if lookup else "episode" if "episode" in values else "season",
                           title, "Series", **values)
    numbered = spoken_numbers(n)
    episode = re.fullmatch(r"(?:включи|поставь|запусти) (\d+) (?:серию|эпизод)(?: (\d+) сезона)?(?: сериала (.+))?", numbered)
    if episode:
        return Command("episode", title=episode[3] or "", kind="Series", season=int(episode[2] or 0), episode=int(episode[1]))
    season = re.fullmatch(r"(?:включи|поставь|запусти) (\d+) сезон(?: (\d+) серию)?(?: сериала (.+))?", numbered)
    if season:
        return Command("episode" if season[2] else "season", title=season[3] or "", kind="Series", season=int(season[1]), episode=int(season[2] or 0))
    found = re.fullmatch(r"(?:включи|поставь|запусти|продолжи) (фильм|сериал|видео) (.+)", n)
    if found:
        title = found[2]
        start = re.search(r" (?:сначала|с начала|с самого начала)$", title)
        if start:
            title = title[:start.start()]
        kind = {"фильм": "Movie", "сериал": "Series", "видео": "Movie,Series"}[found[1]]
        if DENY_RE.search(title):
            return Command("find", normal(DENY_RE.sub(" ", title)).removesuffix(" но").strip(), kind)
        return Command("play", normal(title), kind, from_start=bool(start))
    if re.search(r"\bhdmi\b|\bвход(?:а|ы)?\b", n) and re.search(r"(?:переключ|перейди|смени|выбери|включ)", n):
        return Command("input")
    # Поиск без запуска: только при явном Эмби/ТВ-слове или слове «фильм/сериал»,
    # чтобы не перехватывать «найди заметку ...» и «найди песню ...».
    fm = re.fullmatch(r"(?:найди|поищи|покажи|ищи)\s+(?:в\s+(?:эмби|эмбы|емби|emby)\s+)?(.+)", n)
    if fm and (explicit or re.match(r"(?:про\s+)?(?:фильм|сериал)\w*", fm.group(1))) and not re.match(r"(?:про\s+)?(?:песн\w*|трек\w*|саундтрек\w*)", fm.group(1)):
        rest = " ".join(re.sub(context, " ", fm.group(1)).split())
        rest = re.sub(r"^просто\s+", "", rest)
        rest = re.sub(r"[,\s]+(?:не включай|не запускай|не воспроизводь|чтобы не включала|чтоб не включала|"
                      r"без запуска|просто так)\s*[.!]?$", "", rest).strip(" ,.")
        kind = ""
        km = re.fullmatch(r"(фильм\w*|сериал\w*)\s*(?:про\s+)?(.*)", rest)
        if km:
            kind = "Movie" if km.group(1).startswith("фильм") else "Series"
            rest = km.group(2).strip()
        # Пара «сезон/серия» ищется по цифрам: числа словами и в естественном, и в прямом порядке.
        season = episode = 0
        numbered = spoken_numbers(rest)
        m = re.search(r"\b(\d+)\s+сери[юия]\b|\bсери[юия]\s+(\d+)\b", numbered)
        if m:
            episode = int(m.group(1) or m.group(2))
            numbered = f"{numbered[:m.start()]} {numbered[m.end():]}"
        m = re.search(r"\b(\d+)\s+сезон\w*\b|\bсезон\w*\s+(\d+)\b", numbered)
        if m:
            season = int(m.group(1) or m.group(2))
            numbered = f"{numbered[:m.start()]} {numbered[m.end():]}"
        if season or episode:
            kind = kind or "Series"
        return Command("find", normal(numbered if (season or episode) else rest), kind,
                       season=season, episode=episode)
    if not (active or explicit):
        return None
    n = re.sub(r"\b(?:телевизор|телевизоре|тв|телик|фильм|сериал|видео)\b", " ", n)
    n = " ".join(n.split())
    actions = {
        "pause": ("пауза", "на паузу", "останови", "приостанови", "поставь на паузу", "поставь воспроизведение на паузу"),
        "resume": ("продолжи", "продолжай", "возобнови", "продолжи просмотр", "продолжи воспроизведение", "продолжи смотреть", "играй", "сними с паузы"),
        "stop": ("стоп", "выключи", "останови просмотр", "останови воспроизведение", "закончи просмотр", "закрой", "выключи воспроизведение"),
        "next": ("следующая серия", "следующую серию", "включи следующую серию", "следующий", "дальше"),
        "prev": ("предыдущая серия", "предыдущую серию", "включи предыдущую серию", "предыдущий"),
        "what": ("что идет", "что играет", "что играет сейчас", "что сейчас идет", "что сейчас играет", "какой сейчас играет", "что я смотрю"),
        "remaining": ("сколько осталось", "сколько осталось до конца", "сколько до конца"),
        "start": ("сначала", "начни сначала", "включи сначала", "с самого начала"),
        "mute": ("выключи звук", "без звука"), "unmute": ("включи звук", "верни звук"),
        "louder": ("громче", "погромче", "сделай громче", "сделай погромче", "прибавь громкость"),
        "quieter": ("тише", "потише", "сделай тише", "сделай потише", "убавь громкость"),
        "volume_get": ("какая громкость", "какая сейчас громкость", "скажи громкость"),
        "sub_off": ("выключи субтитры", "убери субтитры", "без субтитров"),
        "sub_on": ("включи субтитры",),
        "audio_list": ("какие есть озвучки", "какие есть звуковые дорожки", "какие есть голосовые дорожки", "список озвучек"),
        "sub_list": ("какие есть субтитры", "список субтитров"),
        "chapter_next": ("следующая глава", "следующую главу", "пропусти главу"),
        "chapter_prev": ("предыдущая глава", "предыдущую главу"),
        "intro": ("пропусти заставку", "пропусти вступление", "пропусти интро"),
        "home": ("главная страница", "открой главную"), "back": ("назад", "вернись назад"),
        "search": ("открой поиск",), "select": ("выбери", "нажми ок", "нажми окей", "нажми о кей", "нажми ok", "окей", "о кей", "ok"),
        "up": ("вверх",), "down": ("вниз",), "left": ("влево",), "right": ("вправо",),
        "settings": ("открой настройки",),
        "favorite": ("добавь в избранное", "добавь в любимое"),
        "unfavorite": ("убери из избранного", "удали из избранного"),
        "watched": ("отметь просмотренным", "я это посмотрел", "я это посмотрела"),
        "unwatched": ("отметь непросмотренным", "отметь не просмотренным"),
        "help": ("что ты умеешь", "помощь", "что можно делать", "что ты умеешь делать", "список команд"),
        "restart": ("перезапусти эмби", "перезагрузи эмби", "перезапусти emby", "перезагрузи emby", "перезапуск эмби"),
    }
    for action, phrases in actions.items():
        if n in phrases:
            return Command(action)
    seek = re.fullmatch(r"(?:(?:перемотай|перемотка|промотай|отмотай|мотни) )?(вперед|назад)(?: на)? (.+)", n)
    reverse = re.fullmatch(r"(?:(?:перемотай|промотай|отмотай|мотни) )?(?:на )?(.+) (вперед|назад)", n)
    if seek or reverse:
        direction, amount = (seek[1], seek[2]) if seek else (reverse[2], reverse[1])
        seconds = _duration(amount)
        if seconds is not None:
            return Command("seek", value=seconds if direction == "вперед" else -seconds)
    default_seek = re.fullmatch(r"(?:перемотай|промотай|отмотай) (вперед|назад)", n)
    if default_seek:
        return Command("seek", value=30 if default_seek[1] == "вперед" else -30)
    absolute = re.fullmatch(r"(?:(?:перемотай|перейди) )?(?:на отметку|к отметке|на момент) (.+)", n)
    if absolute:
        payload = absolute[1]
        if re.fullmatch(r"\d+:\d{1,2}(?::\d{1,2})?", payload):
            seconds = 0
            for part in payload.split(":"):
                seconds = seconds * 60 + int(part)
        else:
            seconds = _duration(payload)
        if seconds is not None:
            return Command("seek_absolute", value=seconds)
    speed = re.fullmatch(r"(?:поставь |установи |сделай )?скорость (.+)", n)
    if speed:
        value = _speed(speed[1])
        if value is not None:
            return Command("speed", value=value)
    if n in ("обычная скорость", "нормальная скорость", "верни обычную скорость"):
        return Command("speed", value=1)
    numbered = spoken_numbers(n)
    volume = re.fullmatch(r"(?:сделай |установи |поставь )?громкость (\d+)(?: процентов)?", numbered)
    if volume:
        # Keep a question or minus sign from becoming an absolute volume on the active TV.
        if (re.search(r"[-−]\s*\d", text) or len(volume[1]) > 3 or int(volume[1]) > 100
                or (n.startswith("громкость ") and text.rstrip().endswith("?"))):
            return None
        return Command("volume", value=int(volume[1]))
    languages = {"русскую": "rus", "русский": "rus", "русские": "rus", "русском": "rus",
                 "английскую": "eng", "английский": "eng", "английские": "eng", "английском": "eng"}
    audio = re.fullmatch(r"(?:включи |переключи на )?(русскую|английскую) (?:озвучку|звуковую дорожку)|(?:включи )?(русский|английский) звук|(?:включи )?звук на (русском|английском)", n)
    if audio:
        return Command("audio", title=languages[next(g for g in audio.groups() if g)])
    subtitle = re.fullmatch(r"(?:включи )?(русские|английские) субтитры", n)
    if subtitle:
        return Command("sub_eng" if languages[subtitle[1]] == "eng" else "sub_on", title=languages[subtitle[1]])
    stream = re.fullmatch(r"(?:включи |выбери )?(\d+) (?:озвучку|(?:звуковую|голосовую) дорожку)", numbered)
    if stream:
        return Command("audio_index", value=int(stream[1]))
    named_audio = re.fullmatch(r"(?:включи|выбери|поставь|переключи(?: на)?|смени(?: на)?) "
                               r"(?:озвучку|(?:(?:звуковую|голосовую) )?дорожку) (?:на )?(.{1,80})", n)
    if named_audio:
        return Command("audio_name", title=named_audio[1])
    stream = re.fullmatch(r"(?:включи |выбери )?(\d+) (?:субтитры|дорожку субтитров)", numbered)
    if stream:
        return Command("subtitle_index", value=int(stream[1]))
    title = re.fullmatch(r"(?:включи|поставь|запусти) (.+)", n)
    if active and title and (re.search(r'[«»"“”]', text) or not re.search(r"\b(?:музык\w*|музычку|песн\w*|трек\w*|альбом\w*|плейлист\w*|группу|исполнителя|волну|радио|свет|блютуз|bluetooth|пылесос\w*|робот\w*|будильник|таймер|сценари\w*|лоток|напоминани\w*|погромче|потише)\b", title[1])):
        _t, _kind = title[1], "Movie,Series"
        _sm = re.match(r"сери[юия]\s+(.+)", _t)
        if _sm:
            _t, _kind = _sm[1], "Series"
        return Command("play", normal(_t), _kind)
    if explicit and re.match(r"(?:включи|выключи|перемотай|останови|продолжи|поставь|выбери)\b", n):
        return Command("clarify")
    return None


# ------------------------------------------------------------------ подбор в Emby

# Закрытый список действий: исполнение признаёт только эти значения плана,
# всё остальное считается вне схемы и не выполняется.
PLAN_ACTIONS = ("suggest", "find", "clarify", "refuse")

GENRES = {"комедия": "Comedy", "боевик": "Action", "фантастика": "Science Fiction",
          "триллер": "Thriller", "ужасы": "Horror", "драма": "Drama", "мультфильм": "Animation"}

EMBY_MARK = re.compile(r"(?:эмби|эмбы|емби|emby)")

# Отрицание важнее любых предположений модели: «пока не включай», «просто предложи сначала».
DENY_RE = re.compile(r"не\s+включай|не\s+запускай|не\s+воспроизвод\w*|пока\s+не\s+включ\w*|"
                     r"без\s+запуска|чтоб\w*\s+не\s+включ\w*|чтобы\s+не\s+включ\w*|"
                     r"просто\s+покажи|просто\s+предложи|сначала\s+просто|пока\s+просто|ничего\s+не\s+включай")

_SELECT_RE = re.compile(r"что\s+нибуд\w*|что\s+то\b|что\s+угодно|что\s+либо|ничего\s+конкретного|"
                        r"чем\s+посмотреть|что\s+посмотреть|что\s+включить|вариант\w*|"
                        r"подбер\w*|предлож\w*|посовет\w*|глян\w*|посмотр\w*")

# Слова-наполнители фразы подбора: если после них остаётся хоть одно слово —
# это конкретное название, и правила его не типизируют; ход даёт модель.
_FILLER = re.compile(
    r"(?:эмби|эмбы|емби|emby|подбер\w*|предлож\w*|посовет\w*|глян\w*|посмотр\w*|вариант\w*|"
    r"фильм\w*|сериал\w*|мульт\w*|комед\w*|боевик\w*|фантаст\w*|триллер\w*|ужа\w*|драм\w*|"
    r"вечер\w*|ноч\w*|утр\w*|дн[яье]м|дня|день|выходн\w*|сегодня|сейчас|ничего|конкретного|"
    r"угодно|либо|нибудь|что|чем|то|новое|новенькое|интересное|разное|всякое|свежее|"
    r"включай|включи|включать|запускай|запусти|поставь|давай|"
    r"давайте|можно|хочу|хочется|сначала|просто|пока|не|но|чтоб|чтобы|мне|нам|тебе|"
    r"пожалуйста|ну|а|и|в|на|за|для|бы)")

_GENRE_PATTERNS = ((re.compile(r"комед\w*"), "комедия"), (re.compile(r"боевик\w*|экшн\w*"), "боевик"),
                   (re.compile(r"фантаст\w*"), "фантастика"), (re.compile(r"триллер\w*"), "триллер"),
                   (re.compile(r"ужа\w*|хоррор\w*"), "ужасы"), (re.compile(r"драм\w*"), "драма"),
                   (re.compile(r"мульт\w*|анимаци\w*"), "мультфильм"))


@dataclass(frozen=True)
class EmbyRequest:
    """Типизированный запрос на подбор в Emby: цель, предпочтения, ограничения и разрешение.

    goal — из закрытого списка PLAN_ACTIONS; deny_play — ограничение («пока не включай»),
    allow_action — разрешение на действие; оба важнее любых предположений модели."""
    goal: str = "suggest"
    kind: str = ""               # "Movie" | "Series" | ""
    genre: str = ""              # ключ GENRES или ""
    title: str = ""              # название дословно из фразы или ""
    season: int = 0
    episode: int = 0
    mood: str = ""               # предпочтение: "вечер", "ночь", ...
    deny_play: bool = False
    allow_action: bool = False


_AVAILABILITY_Q = re.compile(
    r"(?:(?:скажи|подскажи|проверь(?: ка)?|посмотри|глянь|узнай)(?: пожалуйста)? )?"
    r"(?:есть ли|где найти|где посмотреть|найдется ли|можно ли посмотреть) (.+)"
)


def availability_question(text: str) -> Command | None:
    """Самостоятельный вопрос о доступности точной серии, без запуска."""
    question = _AVAILABILITY_Q.fullmatch(_text(text))
    if not question:
        return None
    # Нормализация разбила «9-я серия» на «9 я серия». Восстанавливаем только этот селектор.
    target = re.sub(r"\b(\d+) я (?=серия\b)", r"\1 ", question[1])
    # Явная вторая команда не становится частью названия сериала.
    if re.search(r"\b(?:и|затем|потом|то|сразу) (?:включи|запусти|поставь|воспроизведи)\b", target):
        return None
    command = match("найди " + target)
    if not command or command.action != "find" or not command.title or not command.season or not command.episode:
        return None
    return command


_ASK_EMBY = r"(?:в|на) (?:emby|эмби|эмбы|емби)"
_NO_PLAY = (
    r"(?:без (?:запуска|воспроизведения)(?: (?:тв|телевизора|видео))?|"
    r"(?:(?:на тв|на телевизоре) )?не (?:включай|запускай|воспроизводи)"
    r"(?: (?:сейчас|пока|на тв|на телевизоре|тв|телевизор))?)"
)
_LOOKUP_FILLER = r"(?:(?:мне|пожалуйста|просто|только) )+"


def episode_read_only_request(text: str) -> Command | None:
    """Точная серия, когда говорят разговорно или прямо просят не запускать."""
    original = n = _text(text)
    head = re.match(r"^(?:(?:пока|только) )?" + _NO_PLAY + r" ", n)
    tail = re.search(r" (?:(?:но|а) )?(?:(?:только|пока|сразу|сейчас) )*" + _NO_PLAY + r"$", n)
    if head or tail:
        n = n[head.end() if head else 0:tail.start() if tail else None].strip()
    leading_filler = re.match(_LOOKUP_FILLER, n)
    if leading_filler:
        n = n[leading_filler.end():]
    if head or tail:
        question = availability_question(n)
        if question and question.season > 0 and question.episode > 0:
            return Command("find_readonly", title=question.title, kind="Series",
                           season=question.season, episode=question.episode)
    parsed = re.fullmatch(r"(?:найди|поищи|покажи) (.+)", n)
    if not parsed:
        return None
    target = parsed[1]
    if re.search(r"\b(?:и|затем|потом|то|сразу) (?:включи|включить|запусти|"
                 r"запустить|поставь|воспроизведи|выключи)\b", target):
        return None
    filler = re.match(_LOOKUP_FILLER, target)
    if filler:
        target = target[filler.end():]
    source_first = re.match(_ASK_EMBY + r" ", target)
    source_last = re.search(r" " + _ASK_EMBY + r"$", target)
    if not (head or tail):
        # Do not change the usual find-and-select dialogue. This branch is for
        # explicit Emby lookups with added conversational lead-in or «на Эмби».
        if not (source_first or source_last) or not (
                filler or leading_filler or (source_first or source_last)[0].strip().startswith("на ")):
            return None
    if source_first:
        target = target[source_first.end():]
    elif source_last:
        target = target[:source_last.start()]
    target = re.sub(r"\b(\d+) я (?=серия\b)", r"\1 ", target)
    cmd = match("найди " + target)
    if not cmd or cmd.action != "find" or not cmd.title or cmd.season < 1 or cmd.episode < 1:
        return None
    legacy = match(text)
    plain_denial = re.search(r" (?:но )?не включай$", original) and not re.search(
        r"\b(?:только|пока|на телевизоре|на тв) не включай$", original)
    if plain_denial and not head and legacy and (legacy.action, legacy.title, legacy.season, legacy.episode) == (
            "find", cmd.title, cmd.season, cmd.episode):
        # Keep a working catalogue-confirmed follow-up and its deny-play
        # constraint. Only repair utterances that previously parsed badly.
        return None
    return Command("find_readonly", title=cmd.title, kind="Series",
                   season=cmd.season, episode=cmd.episode)


def season_catalog_question(text: str) -> Command | None:
    """Номера сезонов только из явно названного локального каталога Emby."""
    intent = re.fullmatch(
        r"(?:(?:скажи|подскажи|посмотри|проверь|узнай)(?: пожалуйста)? )?"
        r"(?:какие сезоны|сколько сезонов|(?:покажи|назови|перечисли) (?:(?:список )?сезонов|сезоны)) (.+)",
        _text(text),
    )
    if not intent:
        return None
    target = intent[1]
    source = r"(?:в|из) (?:(?:каталоге|каталога|библиотеке|библиотеки) )?(?:emby|эмби|эмбы|емби)"
    tail = re.fullmatch(r"(.+?) (?:(?:есть|доступны) )?" + source + r"(?: (?:есть|доступны))?", target)
    head = re.fullmatch(source + r" (?:есть |доступны )?(.+)", target) if not tail else None
    if not tail and not head:
        return None
    title = re.sub(r"^(?:у )?(?:сериала? )?", "", (tail or head)[1]).strip()
    if not title or title in {"этого", "этого сериала", "него", "нее", "неё"} or len(title) > 160:
        return None
    if re.search(r"\b(?:включи|запусти|поставь|воспроизведи|выключи|а потом)\b", title):
        return None
    return Command("seasons", title=title, kind="Series")


def episode_catalog_question(text: str) -> Command | None:
    """Номера серий явно выбранного сезона, только из локального каталога Emby."""
    n = _text(text)
    lead = r"(?:(?:скажи|подскажи|посмотри|проверь|узнай)(?: пожалуйста)? )?"
    source = r"(?:в|из) (?:(?:каталоге|каталога|библиотеке|библиотеки) )?(?:emby|эмби|эмбы|емби)"
    n = re.sub(r"^" + lead, "", n)
    prefix = re.match(source + r" ", n)
    if prefix:
        n = re.sub(r"^" + lead, "", n[prefix.end():])
    else:
        suffix = re.search(r" (?:(?:есть|доступны) )?" + source + r"(?: (?:есть|доступны))?$", n)
        if not suffix:
            return None
        n = n[:suffix.start()]
    question = re.fullmatch(
        r"(?:какие (?:серии|эпизоды)|сколько (?:серий|эпизодов)|"
        r"(?:покажи|назови|перечисли) (?:(?:список )?(?:серий|эпизодов)|серии|эпизоды)) (.+)",
        n,
    )
    if not question:
        return None
    target = question[1]
    direct = re.fullmatch(r"(?:в |из )?(.{1,40}?) сезон(?:а|е)? (.+?)(?: (?:есть|доступны))?", target)
    reverse = re.fullmatch(r"(.+?) (?:(?:есть|доступны) )?(?:в|из) (.{1,40}?) сезон(?:а|е)?", target)
    if direct:
        number, raw_title = direct.groups()
    elif reverse:
        raw_title, number = reverse.groups()
    else:
        return None
    title = re.sub(r"^(?:у )?(?:сериала? )?", "", raw_title).strip()
    if not title or title in {"этого", "этого сериала", "него", "нее", "неё"} or len(title) > 160:
        return None
    if re.search(r"\b(?:включи|включить|запусти|запустить|поставь|поставить|"
                 r"воспроизведи|выключи|а потом)\b", title):
        return None
    words = []
    for word in number.split():
        if word == "третьем":
            word = "третьего"
        elif word.endswith("ом") and word[:-2] + "ого" in _NUMBERS:
            word = word[:-2] + "ого"
        words.append(word)
    season = spoken_numbers(" ".join(words))
    if not re.fullmatch(r"[1-9][0-9]{0,2}", season):
        return None
    return Command("season_episodes", title=title, kind="Series", season=int(season))


def _mood(t: str) -> str:
    if re.search(r"вечер", t):
        return "вечер"
    if re.search(r"ноч", t):
        return "ночь"
    if re.search(r"утр", t):
        return "утро"
    if re.search(r"выходн", t):
        return "выходные"
    if re.search(r"\bдн[яье]м\b|\bдень\b|\bдня\b", t):
        return "день"
    return ""


def request(text: str) -> EmbyRequest | None:
    """Детерминированный разбор общей фразы подбора в Emby. None — правила фразу не типизируют."""
    t = normal(strip_wake_word(text))
    if not EMBY_MARK.search(t) or not _SELECT_RE.search(t):
        return None
    if any(not _FILLER.fullmatch(w) for w in t.split()):
        return None  # конкретное название — ход даёт модель
    deny = bool(DENY_RE.search(t))
    allow = bool(re.search(r"\b(?:включи|запусти|поставь)\b", t)) and not deny
    kind = "Movie" if re.search(r"\bфильм\w*", t) else "Series" if re.search(r"\bсериал\w*", t) else ""
    genre = next((key for pat, key in _GENRE_PATTERNS if pat.search(t)), "")
    return EmbyRequest(goal="suggest", kind=kind, genre=genre, mood=_mood(t),
                       deny_play=deny, allow_action=allow)
