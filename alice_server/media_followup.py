"""Short episode replies use catalogue-confirmed, process-local dialogue state only."""
from dataclasses import dataclass, replace
import json
import re
import time

from . import media_choices
from .emby_commands import Command, DENY_RE, current_video, match, normal, spoken_numbers

TTL = 120


@dataclass(frozen=True)
class MediaReference:
    series_id: str
    title: str
    profile_id: str
    dialog: str
    intent: str
    deny_play: bool
    updated: float


@dataclass(frozen=True)
class PendingSeries:
    command: Command
    dialog: str
    play: bool
    deny_play: bool
    updated: float


@dataclass(frozen=True)
class PendingSeason:
    command: Command
    options: dict[int, str]
    profile_id: str
    dialog: str
    updated: float


def selectors(text):
    n = normal(text)
    deny = bool(DENY_RE.search(n))
    n = " ".join(DENY_RE.sub(" ", n).split())
    n = re.sub(r"(?:\s+но)$", "", n)
    n = re.sub(r"^(?:а|тогда|давай)\s+", "", n)
    explicit = bool(re.match(r"^(?:включи|поставь|запусти)\b", n))
    cmd = match(n) if explicit or re.match(r"^(?:найди|покажи|поищи)\b", n) else match("найди " + n)
    if (cmd and cmd.kind == "Series" and not cmd.title and (cmd.season or cmd.episode)
            and cmd.action in ("find", "episode", "season")):
        return cmd, explicit, deny
    return None


class MediaDialogue:
    def __init__(self):
        # Never reconstructed from SQLite history, model text or a previous process.
        self.references = {}
        self.pending = {}

    def remember(self, device, dialog, series, command, deny=False):
        if isinstance(series, dict) and series.get("SeasonOptions"):
            self.references.pop(device, None)
            self.pending.pop(device, None)
            if dialog and not deny and command.action == "episode" and command.episode:
                self.pending[device] = PendingSeason(
                    replace(command, title=series["Name"]), dict(series["SeasonOptions"]),
                    series["UserId"], dialog, time.time())
            return
        if (not dialog or not isinstance(series, dict) or series.get("Type") != "Series"
                or not all(isinstance(series.get(k), str) and series[k] for k in ("Id", "Name", "UserId"))):
            self.references.pop(device, None)
            return
        self.references[device] = MediaReference(series["Id"], series["Name"], series["UserId"],
                                                 dialog, "play" if command.action in ("play", "episode", "season") else "find",
                                                 bool(deny), time.time())

    async def handle(self, assistant, device, text, dialog):
        from .assistant import Reply
        parsed = selectors(text)
        pending = self.pending.get(device)
        if isinstance(pending, PendingSeason):
            # Consume before any await. The answer denotes a season number,
            # never an index into the (arbitrarily ordered) search results.
            self.pending.pop(device, None)
            phrase = normal(text).removesuffix(" пожалуйста")
            phrase = re.sub(r"\b(перв|втор|четверт|пят|шест|седьм|восьм|девят|десят)ом\b", r"\1ого", phrase)
            phrase = re.sub(r"\bтретьем\b", "третьего", phrase)
            numbered = " ".join(spoken_numbers(w) for w in phrase.split())
            choice = re.fullmatch(
                r"(?:(?:включи|поставь|запусти|давай|из|со|с|во|в) )?"
                r"(?:(?:сезон )?(\d{1,3})(?: (?:го |й )?сезон(?:а|е)?)?|последний(?: сезон)?)", numbered)
            if choice or media_choices.repeat(text):
                try:
                    valid = (dialog and pending.dialog == dialog
                             and 0 <= time.time() - pending.updated < media_choices.TTL
                             and json.loads(assistant.svc.emby.account.read_text()).get("user_id") == pending.profile_id)
                except (OSError, ValueError, AttributeError):
                    valid = False
                if not valid:
                    return Reply("Выбор сезона устарел. Назови сериал, сезон и серию ещё раз.", True)
                options = ", ".join(map(str, sorted(pending.options)))
                number = int(choice[1]) if choice and choice[1] else max(pending.options)
                if (not choice or media_choices.uncertain(text) or number not in pending.options
                        or re.search(r"[-−–]\s*\d", text)):
                    self.pending[device] = pending
                    return Reply(f"Доступные сезоны «{pending.command.title}»: {options}. Какой сезон включить?", True)
                selected = replace(pending.command, season=number, item_id=pending.options[number])
                return await self.execute(assistant, device, dialog, selected, False)
            pending = None
        fresh_pending = (isinstance(pending, PendingSeries) and bool(dialog) and pending.dialog == dialog
                         and 0 <= time.time() - pending.updated < TTL)
        if parsed:
            cmd, explicit, deny = parsed
            ref = self.references.get(device)
            fresh = (isinstance(ref, MediaReference) and bool(dialog) and ref.dialog == dialog
                     and ref.intent in ("play", "find") and 0 <= time.time() - ref.updated < TTL)
            if fresh:
                try:
                    fresh = json.loads(assistant.svc.emby.account.read_text()).get("user_id") == ref.profile_id
                except (OSError, ValueError, AttributeError):
                    fresh = False
            if fresh:
                self.pending.pop(device, None)
                play = (explicit or ref.intent == "play") and not (deny or ref.deny_play)
                # Explicit search always stays search, even after a playback request.
                if re.match(r"^(?:найди|покажи|поищи)\b", normal(text)):
                    play = False
                action = ("episode" if cmd.episode else "season") if play else "find"
                command = replace(cmd, action=action, title=ref.title,
                                  item_id=ref.series_id)
                return await self.execute(assistant, device, dialog, command, deny or ref.deny_play)
            self.references.pop(device, None)
            if dialog:
                self.pending[device] = PendingSeries(cmd, dialog, explicit and not deny, deny, time.time())
            return Reply("Какого сериала?", True)
        if not fresh_pending:
            self.pending.pop(device, None)
            return None
        title = normal(text)
        if current_video(title):
            self.pending.pop(device, None)
            return None
        if title in ("отмена", "не надо", "забудь", "да", "нет", "дальше", "назад", "ещё", "еще"):
            self.pending.pop(device, None)
            return Reply("Отменила.")
        # Only a short title answer to our own question; commands keep their normal routes.
        if (not re.fullmatch(r"[а-яa-z0-9][а-яa-z0-9 \-]{0,99}", title)
                or len(title.split()) > 8
                or re.match(r"(?:стоп|пауза|останови|хватит|приостанови|продолжи|поставь|запусти)\b", title)
                or re.match(r"(?:запиши|сохрани|добавь|удали|включи|выключи|найди|сколько|какая|который|привет|погода|таймер)\b", title)):
            self.pending.pop(device, None)
            return None
        title = re.sub(r"^(?:сериал|сериала)\s+", "", title)
        self.pending.pop(device, None)
        action = ("episode" if pending.command.episode else "season") if pending.play else "find"
        return await self.execute(assistant, device, dialog,
                                  replace(pending.command, action=action, title=title), pending.deny_play)

    async def execute(self, assistant, device, dialog, command, deny):
        from .assistant import Reply
        tv = assistant.svc.emby
        speech = await tv.execute(command, device)
        self.remember(device, dialog, getattr(tv, "last_series", None), command, deny)
        choices = getattr(tv, "last_choices", [])
        if choices:
            assistant.store.set_context(device, pending="media_choice", choices=choices,
                                        media_command={"action": "find", "kind": "Series"}, dialog=dialog,
                                        require_explicit_play=True)
        return Reply(speech, bool(choices) or speech.rstrip().endswith("?"))
