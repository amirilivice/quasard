"""Station shortcuts for a single local tv profile. Never forward a transcript."""
import re
from pathlib import Path
import httpx

SOCKET = "/run/torrmon-tv/emby.sock"


def parse(text):
    text = " ".join(text.casefold().replace("ё", "е").strip(" !?.").split())
    if m := re.fullmatch(r"(?:скачай|загрузи) (?:мне )?последний сезон (?:сериала )?(.{1,110})", text):
        title = m[1].strip(" «»")
        return "latest", {"клиники": "Клиника"}.get(title, title)
    if re.fullmatch(r"(?:найди|поищи) этот фильм в (?:хорошем|лучшем) качестве", text):
        return "better", ""
    if re.fullmatch(r"что (?:сегодня вышло|вышло сегодня) (?:из|в) моих сериал(?:ов|ах)", text):
        return "today", ""
    if re.fullmatch(r"(?:покажи|включи) то,? что (?:только что|недавно) скачалось", text):
        return "last", ""
    if m := re.fullmatch(r"поменяй озвучку на ([а-яa-z0-9 .-]{2,45})", text):
        return "audio", m[1]
    if re.fullmatch(r"выключи (?:телевизор|тв) после (?:этой серии|этого фильма|просмотра)", text):
        return "after", ""
    return None


async def request(intent, term="", socket_path=SOCKET):
    transport = httpx.AsyncHTTPTransport(uds=socket_path)
    try:
        async with httpx.AsyncClient(transport=transport, timeout=56) as client:
            response = await client.post("http://localhost/TV/Voice", json={"intent": intent, "term": term})
            response.raise_for_status()
            return response.json()["message"]
    except (httpx.HTTPError, KeyError, ValueError):
        return "Нет ответа от TorrMon. Проверьте подключение в настройках."


async def shared(action, account):
    if (action in ("pause", "resume", "stop", "next", "prev")
            and account == Path("/opt/kolonka/home/emby-account.json") and Path(SOCKET).is_socket()):
        result = await request(action)
        if not result.startswith(("Нет ответа от TorrMon", "Сейчас на Samsung нет видео")):
            return result

