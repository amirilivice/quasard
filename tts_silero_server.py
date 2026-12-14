"""OpenAI-совместимый /v1/audio/speech поверх Silero v5 (ru), локально.

Запуск:  .venv\\Scripts\\python.exe tts_silero_server.py  (порт 8778)
quasard использует его при [tts] engine = "openai", base_url = "http://127.0.0.1:8778/v1".
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import soundfile as sf
import torch
import uvicorn
from fastapi import FastAPI
from fastapi.responses import Response
from pydantic import BaseModel

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

SPEAKER = os.environ.get("SILERO_SPEAKER", "kseniya")
SAMPLE_RATE = 48000
_model = None

app = FastAPI()


class SpeechIn(BaseModel):
    model: str = "silero"
    input: str = ""
    voice: str = SPEAKER
    response_format: str = "wav"
    speed: float = 1.0


def _load():
    global _model
    if _model is None:
        model, _ = torch.hub.load(repo_or_dir="snakers4/silero-models", model="silero_tts",
                                  language="ru", speaker=os.environ.get("SILERO_MODEL", "v5_6_ru"), trust_repo=True)
        model.to(torch.device("cuda" if torch.cuda.is_available() else "cpu"))
        _model = model
    return _model


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "speaker": SPEAKER}


@app.post("/v1/audio/speech")
def speech(body: SpeechIn) -> Response:
    model = _load()
    speakers = list(getattr(model, "speakers", ()) or ())
    requested = body.voice or ""
    speaker = requested if requested in speakers else SPEAKER
    audio = model.apply_tts(text=body.input, speaker=speaker, sample_rate=SAMPLE_RATE)
    buf = io.BytesIO()
    sf.write(buf, audio.cpu().numpy(), SAMPLE_RATE, format="WAV")
    return Response(content=buf.getvalue(), media_type="audio/wav")


if __name__ == "__main__":
    _load()
    uvicorn.run(app, host="127.0.0.1", port=8778, log_level="info")
