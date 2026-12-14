"""Voice and panel checklist commands. Never dispatch the contents of a task."""
import re

from .assistant_time import normal
from .emby_commands import spoken_numbers
from .intents import _number, _plural

_LIST = r"(?:(?:все )?(?:мои |наши |открытые |текущие )?(?:дела|задачи)|(?:мой |наш |весь )?список (?:моих )?(?:дел|задач))"
_WHO = r"(?:(?:у меня|у нас|мне|нам) )?"
_READ = re.compile(
    rf"(?:(?:покажи|прочитай|прочти|озвучь|перечисли|назови|напомни|зачитай|открой|дай) (?:мне |нам )?)?{_LIST}|"
    rf"какие {_WHO}(?:сейчас |там |еще |есть |остались |сегодня |на сегодня )?{_LIST}"
    r"(?: у меня| у нас)?(?: есть| остались| записаны| в списке)?|"
    rf"(?:есть ли|есть|остались ли) {_WHO}{_LIST}|"
    rf"что (?:там )?{_WHO}(?:там |еще |есть |осталось |записано )?"
    r"(?:за дела|в (?:моем )?списке (?:дел|задач)|в делах|по делам|по задачам|в задачах)|"
    r"что (?:мне |нам |я |мы )?(?:еще )?(?:нужно |должен |должна |должны |надо |осталось )?сделать")
_COUNT = re.compile(rf"сколько {_WHO}(?:сейчас |еще )?(?:осталось )?(?:открытых |невыполненных )?"
                    r"(?:дел|задач)(?: у меня| у нас| осталось| в списке)?")
_DEST = r"(?:в (?:мой )?(?:список (?:дел|задач)|дела|задачи|дел)|дело|задачу)"
_ADD = re.compile(rf"(?:(?:добавь|запиши|внеси|создай|поставь|занеси|закинь) (?:мне )?(?:новое |новую )?{_DEST}|"
                  rf"(?:в (?:список (?:дел|задач)|дела|задачи)) (?:добавь|запиши))"
                  r"(?:[ ,:—]+(.+))?")
_DONE = re.compile(r"(дело выполнено|отметь выполненным|(?:закрой|заверши|удали|вычеркни|убери) (?:дело|задачу)|"
                   r"(?:убери|удали|вычеркни) из (?:списка дел|дел|задач)) (.+)")
_UNCERTAIN = re.compile(r"\b(?:если|или нет|не надо|передумал[а]?|отмена|лучше не|не добавляй|не записывай)\b|[?…]|\.\.", re.I)
_REFUSE = "Список дел не меняла. Скажи одно действие и название дела."


def respond(assistant, device, text, phrase):
    t = re.sub(r"[,;:— ]+", " ", phrase).strip()
    query = re.sub(r"^(?:а |ну )?(?:(?:скажи|расскажи|подскажи|напомни)(?: мне)? )?", "", t)
    query = re.sub(r" (?:на )?сегодня$", "", query)
    query = re.sub(r"^(?:покажи|назови|перечисли|скажи|расскажи)(?: мне)? (?=что |какие |про )", "", query)
    query = re.sub(r"^про (?=мои дела|мой список дел)", "", query)
    store = assistant.store
    if _COUNT.fullmatch(query):
        n = len(store.items(device, "todo"))
        if not n:
            return "Список дел пуст."
        count = _number(n) if n < 100 else str(n)
        if n % 10 == 1 and n % 100 != 11:
            count = count.removesuffix("один") + "одно" if n < 100 else count
        return f"В списке {count} {_plural(n, 'дело', 'дела', 'дел')}."
    if _READ.fullmatch(query) and query not in ("что сделать", "что нужно сделать", "что надо сделать"):
        rows = store.items(device, "todo")
        if not rows:
            return "Список дел пуст."
        return "Твои дела: " + "; ".join(f"{i}: {r['title']}" for i, r in enumerate(rows, 1)) + "."
    if re.match(r"не (?:добавляй|записывай|удаляй|завершай|трогай|показывай|читай) (?:мне )?"
                rf"(?:{_DEST}|{_LIST})\b", t):
        return "Хорошо, список дел не меняю."
    add = _ADD.fullmatch(phrase)
    if not add:
        add = re.fullmatch(r"(?:добавь|запиши|внеси) (.+?) в (?:мой )?(?:список (?:дел|задач)|дела|задачи)", phrase)
        if add and re.match(r"(?:в |к |заметк|идею|покупк|напоминание|таймер|будильник)", add[1]):
            return None
    done = _DONE.fullmatch(phrase) or re.fullmatch(r"(отметь (?:дело|задачу)) (.+) (?:выполненным|выполненной)", phrase)
    edit = re.fullmatch(r"(?:исправь|замени|переименуй) (?:дело|задачу) (.+?) на (.+)", phrase)
    if not (add or done or edit):
        if re.match(r"(?:удали|очисти|заверши|закрой) (?:все )?(?:список дел|дела|задачи)\b", t):
            return _REFUSE
        if re.match(r"(?:какие|скажи|расскажи|что|покажи|прочитай|есть ли|сколько)\b", t) and re.search(
                r"\b(?:мои дела|список дел|списке дел|у меня дела|в делах|по делам)\b", t) and "завтра" not in t:
            return "Скажи «мои дела», чтобы услышать весь список, или «сколько у меня дел»."
        return None
    if _UNCERTAIN.search(text):
        return _REFUSE
    if add:
        title = (add[1] or "").strip(" ,:—")
        if not title or len(title) > 1000:
            return "Скажи «добавь дело» и название, например «добавь дело полить цветы»."
        store.add_item(device, "todo", title)
        return "Добавила дело: " + title + "."
    target = edit[1] if edit else done[2]
    rows = store.items(device, "todo")
    number = spoken_numbers(target.removeprefix("номер "))
    found = [r for r in rows if normal(r["title"]) == target]
    if number.isdecimal() and len(number) < 9 and 0 < int(number) <= len(rows):
        candidate = rows[int(number) - 1]
        if candidate not in found:
            found.append(candidate)
    if len(found) != 1:
        return ("Есть несколько совпадений. Назови номер дела." if found else
                "Такого дела нет. Скажи название или номер из списка.")
    row = found[0]
    if edit:
        if len(edit[2]) > 1000:
            return _REFUSE
        with store.db:
            store.db.execute("UPDATE items SET title=? WHERE id=? AND device=? AND kind='todo'",
                             (edit[2], row["id"], row["device"]))
        return "Исправила запись: " + edit[2] + "."
    store.change_item(device, row["id"], done=True, delete=done[1].startswith(("удали", "убери")))
    assistant.log_event(device, "todo_done", row["title"])
    return "Готово."
