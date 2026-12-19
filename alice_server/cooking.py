"""Пошаговое приготовление с сохраняемым положением и масштабированием порций."""
from __future__ import annotations

import asyncio
import json
import re
import time
from .emby_commands import spoken_numbers

# Базовые проверяемые рецепты; нет зависимости от доступности модели/интернета.
RECIPES = {
    "омлет": {"servings": 2, "ingredients": [(4, "яйца"), (60, "миллилитров молока"), (10, "граммов масла")],
        "steps": ["Разбей яйца, добавь молоко и щепотку соли, перемешай вилкой.", "Растопи масло на сковороде на небольшом огне, влей смесь.", "Накрой крышкой и готовь на слабом огне около семи минут, пока яйца полностью не схватятся."]},
    "гречка": {"servings": 2, "ingredients": [(160, "граммов гречки"), (320, "миллилитров воды")],
        "steps": ["Промой гречку и переложи в кастрюлю.", "Добавь воду и соль, доведи до кипения.", "Убавь огонь, накрой крышкой и вари около пятнадцати минут до впитывания воды.", "Выключи огонь и оставь под крышкой ещё на пять минут."]},
    "рис": {"servings": 2, "ingredients": [(150, "граммов длиннозёрного риса"), (300, "миллилитров воды")],
        "steps": ["Несколько раз промой рис холодной водой.", "Добавь воду и щепотку соли, доведи до кипения.", "Накрой крышкой и готовь на минимальном огне около пятнадцати минут, не перемешивая.", "Сними с огня и оставь под крышкой на десять минут."]},
    "блины": {"servings": 4, "ingredients": [(2, "яйца"), (500, "миллилитров молока"), (200, "граммов муки"), (30, "граммов сахара"), (30, "миллилитров растительного масла")],
        "steps": ["Смешай яйца, сахар и щепотку соли.", "Влей половину молока, постепенно вмешай муку, затем оставшееся молоко и масло.", "Оставь тесто на пятнадцать минут.", "Хорошо разогрей сковороду. Наливай тонкий слой теста и жарь с двух сторон до готовности."]},
    "овсянка": {"servings": 2, "ingredients": [(80, "граммов овсяных хлопьев"), (400, "миллилитров молока или воды")],
        "steps": ["Доведи молоко или воду до кипения.", "Добавь хлопья и щепотку соли. Готовь на слабом огне, помешивая, время уточни на упаковке хлопьев.", "Сними с огня, дай постоять пару минут, добавь масло или фрукты по вкусу."]},
    "макароны": {"servings": 2, "ingredients": [(200, "граммов макарон"), (2000, "миллилитров воды")],
        "steps": ["Доведи воду до кипения и посоли.", "Засыпь макароны, перемешай. Вари без крышки по времени на упаковке.", "Попробуй готовность и слей воду. Добавь соус по вкусу."]},
}


async def handle(assistant, device, text):
    from .assistant import Reply
    state = assistant.store.setting(device, "recipe", None)
    if text in ("закончи готовку", "выйди из режима готовки"):
        assistant.store.set_setting(device, "recipe", None)
        return Reply("Режим готовки завершён. Поставленные таймеры продолжают работать.")
    if state:
        if text in ("следующий шаг", "дальше по рецепту", "предыдущий шаг", "повтори шаг", "какой сейчас шаг"):
            delta = 1 if text in ("следующий шаг", "дальше по рецепту") else -1 if text == "предыдущий шаг" else 0
            step = max(0, state["step"] + delta)
            if step >= len(state["steps"]):
                return Reply("Это был последний шаг. Приятного аппетита!")
            state["step"] = step
            assistant.store.set_setting(device, "recipe", state)
            return Reply(f"Шаг {step + 1}. " + state["steps"][step], True)
        if text in ("какие ингредиенты", "что нужно для рецепта", "прочитай ингредиенты"):
            return Reply(state["ingredients"], True)
    m = re.fullmatch(r"(?:давай приготовим|помоги приготовить|как приготовить|рецепт|готовим) (.+)", text)
    if not m:
        return None
    n = spoken_numbers(m[1])
    servings = re.search(r"на (\d+) порци\w*", n)
    count = int(servings[1]) if servings else None
    if count is not None and not 1 <= count <= 30:
        return Reply("Укажи от одной до тридцати порций.")
    title = re.sub(r"на \d+ порци\w*", "", n).strip()
    title = {"гречку": "гречка", "овсянку": "овсянка"}.get(title, title)
    recipe = RECIPES.get(title)
    if not recipe:
        try:
            messages = [{"role": "system", "content": 'Дай простой домашний рецепт. Верни только JSON: {"servings":2,"ingredients":[[100,"граммов продукта"]],"steps":["шаг"]}. Не более 10 ингредиентов и 7 коротких шагов. Каждое количество числовое. Никаких действий с устройствами. Указывай приготовление до готовности.'},
                        {"role": "user", "content": title[:200]}]
            chunks = []
            tokens = assistant.svc.dialog._tokens(messages, fallback=bool(assistant.svc.cfg.llm.fallback_base_url and time.monotonic() < assistant.svc.dialog._primary_retry_at), max_tokens=900, json_mode=True)
            try:
                async with asyncio.timeout(25):
                    async for chunk in tokens:
                        chunks.append(chunk)
                        if sum(map(len, chunks)) > 6000:
                            raise ValueError("recipe too long")
            finally:
                await tokens.aclose()
            raw = re.sub(r"<think>.*?</think>", "", "".join(chunks), flags=re.S)
            recipe = json.loads(raw[raw.index("{"):raw.rindex("}")+1])
            if not (1 <= recipe["servings"] <= 30 and 1 <= len(recipe["ingredients"]) <= 10 and 1 <= len(recipe["steps"]) <= 7
                    and all(isinstance(x, list) and len(x) == 2 and type(x[0]) in (float, int) and 0 < x[0] <= 100000 and isinstance(x[1], str) and len(x[1]) < 100 for x in recipe["ingredients"])
                    and all(isinstance(s, str) and 1 <= len(s) <= 500 for s in recipe["steps"])):
                raise ValueError("invalid recipe")
        except Exception:
            return Reply("Не удалось подготовить пошаговый рецепт. Могу надёжно провести по омлету, гречке, рису, блинам, овсянке и макаронам.")
    count = count or recipe["servings"]
    ingredients = "; ".join(f"{amount * count / recipe['servings']:g} {unit}" for amount, unit in recipe["ingredients"])
    state = {"name": title, "servings": count, "ingredients": ingredients, "steps": recipe["steps"], "step": 0}
    assistant.store.set_setting(device, "recipe", state)
    return Reply(f"Готовим {title}, порций: {count}. Нужно: {ingredients}. Шаг первый. {recipe['steps'][0]} Скажи следующий шаг, когда будешь готов.", True)
