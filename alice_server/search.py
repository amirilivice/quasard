"""Поиск через SearXNG и чтение текста публичных страниц."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from html.parser import HTMLParser

import httpx

log = logging.getLogger("search")

TIMEOUT_S = 8.0
MAX_RESULTS = 5
MAX_REDIRECTS = 3
MAX_PAGE_BYTES = 512 * 1024
PAGE_CHARS = 2500
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def web_search(base_url: str, query: str) -> str:
    query = query.strip()
    if not query:
        return "нужен поисковый запрос"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            response = await client.get(
                base_url.strip().rstrip("/") + "/search", params={"q": query, "format": "json", "language": "ru"})
            response.raise_for_status()
        lines = []
        for item in (response.json().get("results") or [])[:MAX_RESULTS]:
            title = str(item.get("title") or "").strip()
            snippet = str(item.get("content") or "").strip()
            url = str(item.get("url") or "").strip()
            if title or snippet:
                lines.append(_clip(f"{title} — {snippet}", 280) + (f" ({url})" if url else ""))
        return "\n".join(lines) if lines else "поиск без результатов"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, AttributeError) as exc:
        log.warning("Ошибка SearXNG: %r", exc)
        return "поиск не ответил"


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _is_public_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and (ip.is_site_local or ip.sixtofour or ip.teredo):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def read_page(url: str) -> str:
    try:
        current = httpx.URL(url.strip())
        limits = httpx.Limits(max_keepalive_connections=0)
        async with asyncio.timeout(TIMEOUT_S), httpx.AsyncClient(
            trust_env=False, limits=limits, headers={"Accept-Encoding": "identity"},
        ) as client:
            for hop in range(MAX_REDIRECTS + 1):
                if current.scheme not in ("http", "https") or not current.host or current.userinfo:
                    return "нужен публичный адрес страницы вида https://..."
                port = current.port or (443 if current.scheme == "https" else 80)
                host = current.raw_host.decode("ascii")
                infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
                addresses = [info[4][0] for info in infos]
                if not addresses or not all(_is_public_ip(address) for address in addresses):
                    return "этот адрес закрыт: он во внутренней сети"

                # Подключаемся к проверенному IP, сохраняя имя хоста для HTTP и проверки TLS.
                async with client.stream(
                    "GET", current.copy_with(host=addresses[0]), headers={"Host": current.netloc.decode("ascii")},
                    extensions={"sni_hostname": host},
                ) as response:
                    if response.is_redirect and "location" in response.headers:
                        if hop == MAX_REDIRECTS:
                            return "слишком много перенаправлений"
                        current = current.join(response.headers["location"])
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").lower()
                    if "html" not in content_type and not content_type.startswith("text/"):
                        return "страница не текстовая"
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        return "страница не открылась"
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk[:MAX_PAGE_BYTES - len(body)])
                        if len(body) >= MAX_PAGE_BYTES:
                            break
                    text = body.decode(response.encoding or "utf-8", errors="replace")
                if "html" in content_type:
                    parser = _TextExtractor()
                    parser.feed(text)
                    parser.close()
                    text = " ".join(parser.parts)
                return _clip(text, PAGE_CHARS) or "страница пустая"
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, LookupError) as exc:
        log.warning("Страница не открылась: %r", exc)
    return "страница не открылась"
