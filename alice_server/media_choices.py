"""Short voice replies about an already presented list. No catalogue or player access."""
from dataclasses import dataclass
import re

from .emby_commands import spoken_numbers
from .intents import _year_words
from .phrases import normal

TTL = 60
_PLAY = re.compile(r"^(?:включи|поставь|запусти) ")
_REPEAT = re.compile(r"(?:(?:еще раз )?(?:повтори|перечисли|назови|прочитай)(?: еще раз)?"
                     r"(?: все)?(?: варианты| список вариантов| список| фильмы)?(?: еще раз)?|"
                     r"какие (?:там |есть |были )?(?:варианты|годы|версии)|какой год выпуска|"
                     r"каких годов(?: фильмы| варианты)?|что за варианты|еще раз)")
_POSITION = r"(?:(?:номер|вариант|фильм) )?(\d{1,2})(?: вариант| фильм)?"
_DETAIL = re.compile(rf"(?:(?:какого года(?: выпуска)?|что за|как называется|напомни|повтори) {_POSITION}"
                     rf"|{_POSITION} (?:какого года(?: выпуска)?|это какой фильм|как называется))")
_NEW = r"(?:по)?новее|(?:более |самую )?новую версию|(?:более |самый )?новый вариант"
_OLD = r"(?:по)?старше|(?:более |самую )?старую версию|(?:более |самый )?старый вариант"
_VERSION = re.compile(r"^(?:(?:тот|ту) (?:что|который|которая) |(?:вариант|версию|версия) )")
_YEAR = re.compile(r"(?:\d{4}|(?:тысяча|две тысячи)(?: \w+){0,6}|двухтысячного)")
_UNCERTAIN = re.compile(r"""[?«»"“”„'…]|\.{2,}""")
_ASK = "Для запуска скажи «включи» и номер варианта."


@dataclass(frozen=True)
class Choice:
    # Only an unambiguous explicit launch has a number. All other replies are read-only.
    answer: str = ""
    number: int | None = None


def uncertain(text):
    return bool(_UNCERTAIN.search(text))


def stop_reply(text):
    return bool(re.fullmatch(r"(?:(?:нет|ну|пожалуйста) )?(?:стоп|останови|хватит)"
                             r"(?: пожалуйста| не надо)?", normal(text)))


def _year(item):
    value = str(item.get("ProductionYear", ""))
    return int(value) if re.fullmatch(r"[12]\d{3}", value) else None


def describe(choices, number):
    item = choices[number - 1]
    year = _year(item)
    return f"{number}: {item['Name']}, " + (f"{year} года" if year else "год не указан")


def repeat(text):
    return bool(_REPEAT.fullmatch(normal(text).removeprefix("а ").removesuffix(" пожалуйста")))


def _selector(phrase):
    """Recognize only a version or year, never an arbitrary title containing a number."""
    after = _VERSION.sub("", phrase, count=1)
    if re.fullmatch(_NEW, after):
        return "new"
    if re.fullmatch(_OLD, after):
        return "old"
    year = after.removesuffix(" года")
    if year != after:
        year = year.removesuffix(" го").removeprefix("фильм ")
    if _YEAR.fullmatch(year) and (after != phrase or after != year):
        return year
    return ""


def _version_request(phrase):
    # A broken selection must not fall through to a fresh song search.
    return bool(re.match(r"(?:(?:версию|вариант|тот что|тот который|ту что|ту которая) )?"
                         r"(?:\d{4} (?:года|го года|или)|(?:тысяча|две тысячи|двухтысячного)\b.* года\b|поновее\b|постарше\b)", phrase)
                or re.match(r"(?:версию|вариант) \d{4}\b", phrase)
                or re.match(r"(?:(?:более|самую|самый) )?(?:новую версию|старую версию|новый вариант|старый вариант)\b", phrase))


def selection_request(text):
    """An orphaned selection is not a request to search music for «второй»."""
    phrase = normal(text).removeprefix("а ").removesuffix(" пожалуйста")
    if not _PLAY.match(phrase):
        return False
    value = _PLAY.sub("", phrase)
    words = " ".join(spoken_numbers(token) for token in value.split())
    return bool(_selector(value) or _version_request(value) or re.fullmatch(
        r"(?:(?:вариант|номер) )?(?:[1-9]|10)(?: вариант)?"
        r"(?: (?:стоп|отбой|хотя нет|передумала?|но не сейчас|или \d+))?", words))


def resolve(text, ctx):
    """Return a local description or one existing choice number, never invent a new search."""
    choices = ctx["choices"]
    phrase = normal(text).removeprefix("а ").removesuffix(" пожалуйста")
    if repeat(text):
        return Choice("; ".join(describe(choices, i) for i in range(1, len(choices) + 1)) + ". " + _ASK)
    numbered = " ".join(spoken_numbers(token) for token in phrase.split())
    if detail := _DETAIL.fullmatch(numbered):
        number = int(detail[1] or detail[2])
        if not 1 <= number <= len(choices):
            return Choice("Такого номера в списке нет. " + _ASK)
        return Choice(describe(choices, number) + ". " + _ASK)

    explicit = bool(_PLAY.match(phrase))
    body = _PLAY.sub("", phrase)
    if not explicit:
        body = body.removesuffix(" есть")
        body = re.sub(r"^(?:какой|какая|который)(?: из них)? ", "", body)
    target = _selector(body)
    if not target:
        if explicit and _version_request(body):
            return Choice("Не поняла, какую версию выбрать. " + _ASK)
        return None

    years = [_year(x) for x in choices]
    if target in ("new", "old"):
        if (len(choices) < 2 or None in years or len({normal(x["Name"]) for x in choices}) != 1
                or len({x.get("Type") for x in choices}) != 1):
            return Choice("Не могу надёжно сравнить эти варианты. " + _ASK)
        year = (max if target == "new" else min)(years)
        matches = [i for i, y in enumerate(years) if y == year]
    else:
        matches = [i for i, y in enumerate(years) if y and target in (str(y), normal(_year_words(y)))]
    if not matches:
        return Choice("Такой год не найден среди вариантов. " + _ASK)
    if len(matches) != 1:
        return Choice("Такой год у нескольких вариантов. " + _ASK)
    index = matches[0]
    cmd = ctx.get("media_command") or {}
    item = choices[index]
    if (explicit and not uncertain(text) and item.get("Id") and item.get("Type") in ("Movie", "Series")
            and cmd.get("action", "play") in ("find", "play") and not cmd.get("item_id")
            and sum(x.get("Id") == item["Id"] for x in choices) == 1):
        return Choice(number=index + 1)
    return Choice(describe(choices, index + 1) + ". " + _ASK)
