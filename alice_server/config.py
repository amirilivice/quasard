"""Конфигурация: config.toml в корне проекта + переопределение через переменные окружения.

Переменная окружения ALICE_<СЕКЦИЯ>_<КЛЮЧ> перекрывает значение из файла,
например ALICE_LLM_BASE_URL=http://127.0.0.1:11434/v1.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class ServerCfg:
    host: str = "0.0.0.0"
    https_port: int = 443
    http_port: int = 80  # 0 — не поднимать HTTP
    certfile: str = "certs/server.crt"
    keyfile: str = "certs/server.key"
    # Адрес uniproxy, который отдаём станции в get_sync_info (system_config.uniProxyUrl).
    # Пусто — оставить оригинальный wss://uniproxy.alice.yandex.net/uni.ws (если DNS уже перенаправлен).
    public_uniproxy_url: str = ""
    data_dir: str = "data"
    log_level: str = "INFO"
    log_traffic: bool = True  # писать JSON-сообщения WS в data/traffic/*.jsonl


@dataclass
class AsrCfg:
    engine: str = "gigaam"  # gigaam | openai
    # gigaam: v3_e2e_rnnt (лучшее качество, с пунктуацией) / v3_e2e_ctc (быстрее) / v3_rnnt (без пунктуации)
    model: str = "v3_e2e_rnnt"
    device: str = "auto"  # auto | cpu | cuda
    language: str = "ru"
    # для engine=openai (любой OpenAI-совместимый /audio/transcriptions)
    base_url: str = "http://127.0.0.1:8000/v1"
    api_key: str = "none"
    # VAD / конец фразы
    vad_silence_ms: int = 700  # тишина после речи, после которой фраза считается законченной
    vad_threshold: float = 0.5  # порог Silero VAD (0..1)
    vad_energy_db: float = -68.0  # порог энергетического VAD, если Silero недоступен (сигнал станции тихий)
    max_utterance_ms: int = 10000
    no_speech_timeout_ms: int = 5000  # если речи так и не было
    partial_interval_ms: int = 300


@dataclass
class LlmCfg:
    # Любой OpenAI-совместимый API. По умолчанию — бесплатный тариф Groq
    # (ключ: https://console.groq.com/keys). "echo" — отладка без LLM.
    base_url: str = "https://api.groq.com/openai/v1"
    api_key: str = ""
    model: str = "qwen/qwen3.8-27b"
    temperature: float = 0.6
    max_tokens: int = 400
    timeout_s: float = 60.0
    history_turns: int = 8
    history_ttl_s: int = 300
    # Доп. поля запроса (например, выключить «размышления» Qwen). Если сервер их не примет — уберутся сами.
    extra_body: dict = field(default_factory=lambda: {"reasoning_effort": "none"})
    stream: bool = True
    hedge_after_s: float = 0.0
    filler_after_ms: int = 0
    filler_every_ms: int = 7000
    fillers: list[str] = field(default_factory=lambda: ["Секунду.", "Сейчас посмотрю.", "Ещё ищу.", "Почти готово."])
    filler_max: int = 3
    # Продолжать слушать после ответа модели по правилу listen_mode
    listen_after_question: bool = True
    listen_mode: str = "question"  # question | mark
    followup_max: int = 3
    followup_grace_s: float = 10.0
    # Сколько ждать окончания ответа LLM после готовности первой озвученной фразы (для полного текста карточки)
    hold_response_ms: int = 400
    # Файл с системным промптом (относительно корня проекта). Если есть — перекрывает system_prompt
    # и перечитывается на лету при изменении, перезапуск не нужен.
    system_prompt_file: str = "system_prompt.txt"
    system_prompt: str = (
        "Ты — голосовой ассистент Алиса в умной колонке. Отвечай по-русски, коротко и по делу "
        "(1–3 предложения), разговорным языком. Никакой разметки, списков, эмодзи и ссылок — "
        "текст будет озвучен синтезатором речи. Числа и единицы пиши так, как их произносят."
    )


@dataclass
class AgentCfg:
    enabled: bool = False
    max_rounds: int = 5
    searxng_url: str = ""
    weather: bool = True
    read_page: bool = True


@dataclass
class TtsCfg:
    engine: str = "f5"  # f5 | edge | openai
    voice: str = "ru-RU-SvetlanaNeural"  # edge: ru-RU-SvetlanaNeural / ru-RU-DariyaNeural / ru-RU-DmitryNeural
    rate: str = "+0%"  # edge
    # engine=f5: адрес сервиса tools/f5_server.py; voice_id — метка эталона для кэша (сменил эталон — смени метку)
    f5_url: str = "http://127.0.0.1:8777/v1"
    f5_voice_id: str = "ref_voice_1"
    # engine=openai: OpenAI-совместимый /audio/speech
    base_url: str = "http://127.0.0.1:8880/v1"
    api_key: str = "none"
    openai_model: str = "tts-1"
    cache: bool = True


@dataclass
class MusicCfg:
    enabled: bool = True
    token: str = ""  # пусто — берётся из data/music_token.json (tools/music_login.py)
    quality: str = "high"  # high — mp3 320, low — 128/192


@dataclass
class SpotifyCfg:
    enabled: bool = False
    client_id: str = field(default="", repr=False)
    client_secret: str = field(default="", repr=False)
    tokens_file: str = "spotify.json"
    device: str = ""
    start_cmd: list[str] = field(default_factory=list)
    restart_cmd: list[str] = field(default_factory=list)
    button_toggle: bool = True


@dataclass
class DeviceCfg:
    """Что отвечаем станции в ответах quasar/oauth, если нет захваченных из HAR данных."""
    name: str = "Яндекс Станция"
    uid: int = 100000001
    display_name: str = "Пользователь"
    latitude: float = 55.7558
    longitude: float = 37.6173
    timezone: str = "Europe/Moscow"
    timezone_offset_sec: int = 10800


@dataclass
class LiveCfg:
    enabled: bool = False
    model: str = "gpt-live-1.1"
    voice_id: str = ""
    voice_name: str = "marin"
    api_key: str = field(default="", repr=False)
    key_file: str = ""
    prompt_file: str = "system_prompt_live.txt"
    speech_dbfs: float = -50.0
    tail_ms: int = 1500
    first_audio_timeout_s: float = 8.0
    idle_close_s: float = 6.0
    max_session_s: int = 150
    daily_limit_s: int = 1800
    history_turns: int = 6
    prebuffer_ms: int = 400
    prebuffer_music_ms: int = 1200
    fx: bool = True
    fx_hp_hz: int = 80
    fx_shelf_hz: int = 3000
    fx_shelf_db: float = 6.0
    fx_presence_hz: int = 5000
    fx_presence_db: float = 3.0
    fx_gain_db: float = 6.0
    fx_limit_db: float = -1.5
    tools: bool = True
    ack_delay_ms: int = 300
    delegation_timeout_s: int = 25


@dataclass
class Config:
    server: ServerCfg = field(default_factory=ServerCfg)
    asr: AsrCfg = field(default_factory=AsrCfg)
    llm: LlmCfg = field(default_factory=LlmCfg)
    tts: TtsCfg = field(default_factory=TtsCfg)
    music: MusicCfg = field(default_factory=MusicCfg)
    device: DeviceCfg = field(default_factory=DeviceCfg)
    agent: AgentCfg = field(default_factory=AgentCfg)
    spotify: SpotifyCfg = field(default_factory=SpotifyCfg)
    live: LiveCfg = field(default_factory=LiveCfg)

    @property
    def spotify_tokens_path(self) -> Path:
        return self.data_path / self.spotify.tokens_file

    @property
    def data_path(self) -> Path:
        p = Path(self.server.data_dir)
        return p if p.is_absolute() else ROOT / p

    def resolve(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else ROOT / p


def _coerce(value: str, typ):
    if typ is bool or typ == "bool":
        return value.strip().lower() in ("1", "true", "yes", "on")
    if typ is int or typ == "int":
        return int(value)
    if typ is float or typ == "float":
        return float(value)
    if typ is dict or typ in ("dict", "list[str]"):
        import json

        return json.loads(value)
    return value


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("ALICE_CONFIG", ROOT / "config.toml"))
    raw = {}
    if path.exists():
        # utf-8-sig: Блокнот и PowerShell 5.1 пишут BOM, а tomllib его не принимает
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    cfg = Config()
    for section in fields(cfg):
        obj = getattr(cfg, section.name)
        values = raw.get(section.name, {})
        for f_ in fields(obj):
            if f_.name in values:
                setattr(obj, f_.name, values[f_.name])
            env = os.environ.get(f"ALICE_{section.name.upper()}_{f_.name.upper()}")
            if env is not None:
                setattr(obj, f_.name, _coerce(env, f_.type))
    for key in ("client_id", "client_secret"):
        value = os.environ.get(f"SPOTIFY_{key.upper()}")
        if value is not None:
            setattr(cfg.spotify, key, value)
    return cfg
