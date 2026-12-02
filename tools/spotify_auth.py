"""Получение токенов Spotify Web API через OAuth Authorization Code."""
from __future__ import annotations

import argparse
import getpass
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from alice_server.config import load_config
from alice_server.spotify_library import HTTP_TIMEOUT, TOKEN_URL, save_tokens

REDIRECT = "http://127.0.0.1:8888/callback"
SCOPES = (
    "playlist-read-private playlist-read-collaborative user-library-read user-library-modify "
    "user-modify-playback-state user-read-playback-state user-read-recently-played user-read-currently-playing"
)


def extract_code(raw: str, redirect: str) -> str:
    parsed = urlsplit(raw.strip())
    if parsed.scheme:
        expected = urlsplit(redirect)
        if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path):
            raise ValueError("Адрес ответа отличается от настроенного redirect URI.")
        query = parse_qs(parsed.query)
        if "error" in query:
            raise ValueError("Spotify отклонил авторизацию.")
        code = query.get("code", [""])[0]
    else:
        code = parsed.path
    if not code:
        raise ValueError("В ответе Spotify нет кода авторизации.")
    return code


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("url", "code"))
    parser.add_argument("--config", help="путь к config.toml")
    parser.add_argument("--redirect", default=REDIRECT, help="redirect URI из настроек приложения")
    args = parser.parse_args()

    cfg = load_config(args.config)
    client_id, client_secret = cfg.spotify.client_id, cfg.spotify.client_secret
    if not client_id or (args.command == "code" and not client_secret):
        parser.error("задайте client_id и client_secret в секции [spotify] или переменных окружения")

    if args.command == "url":
        query = urlencode({"client_id": client_id, "response_type": "code",
                           "redirect_uri": args.redirect, "scope": SCOPES})
        print(f"https://accounts.spotify.com/authorize?{query}")
        return

    try:
        code = extract_code(getpass.getpass("Код или адрес перенаправления Spotify: "), args.redirect)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        response = httpx.post(
            TOKEN_URL, auth=(client_id, client_secret), timeout=HTTP_TIMEOUT,
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": args.redirect},
        )
        response.raise_for_status()
        data = response.json()
        if not data["access_token"] or not data["refresh_token"]:
            raise ValueError("В ответе нет токенов.")
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        parser.error("Spotify не выдал токены. Проверьте код, настройки приложения и redirect URI.")
    data["saved_at"] = int(time.time())
    save_tokens(cfg.spotify_tokens_path, data)
    print("Токены Spotify сохранены.")


if __name__ == "__main__":
    main()
