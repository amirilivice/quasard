#!/usr/bin/env python3
"""Synthetic local conversation under contention. No station, live history or cloud calls."""
import argparse
import asyncio
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from alice_server.asr import EndpointDetector, Recognizer  # noqa: E402
from alice_server.audio import OggOpusStreamEncoder, OpusStreamDecoder, frame_stream, split_ogg_pages  # noqa: E402
from alice_server.assistant import Assistant  # noqa: E402
from alice_server.config import load_config  # noqa: E402
from alice_server.llm import Dialog  # noqa: E402
from alice_server.tts import Synthesizer  # noqa: E402
from alice_server.uniproxy import UniproxySession, VoiceRequest  # noqa: E402

QUESTIONS = (
    ("Чем отличается остров от полуострова?", r"вод|окруж|суш|материк|земл"),
    ("Почему птицы летают?", r"крыл|подъ[её]мн|аэродинамик|воздух"),
    ("Какой прибор измеряет давление воздуха?", r"барометр"),
    ("Кто написал роман «Война и мир»?", r"толсто"),
    ("Какого цвета небо в ясный день?", r"голуб|син|лазур"),
    ("Почему снег белый?", r"рассеи|кристалл|свет|отраж"),
    ("Как называется столица Италии?", r"рим"),
    ("Привет, как дела?", r"привет|дела|нормаль|отличн|хорош|порядк|здравств"),
)


async def play_input(session, pages):
    """Feed Opus in real time. Route the final transcript to chat only, never dispatch actions."""
    request = VoiceRequest("probe", 1, "trial", 1, False, OpusStreamDecoder(), EndpointDetector(session.cfg.asr))
    session._voice = {1: request}
    session._answer = session._conversation
    session._current = None
    clock = time.monotonic()
    for page in pages:
        granule = int.from_bytes(page[6:14], "little", signed=True)
        await asyncio.sleep(max(0, clock + granule / 48000 - time.monotonic()))
        await session._on_binary(frame_stream(1, page))
        if request.finalized:
            await session._current
            return
    raise RuntimeError("The voice detector did not finalize the recording")


async def probe(tmp, stream=False):
    cfg = load_config()
    cfg.server.data_dir = tmp
    cfg.memory.enabled = cfg.tts.cache = False
    cfg.tts.fallback_base_url = cfg.tts.fallback_engine = ""
    if cfg.data_path.resolve() != Path(tmp).resolve():
        raise RuntimeError("The test database must be isolated")
    url = urlsplit(cfg.tts.base_url)
    if (cfg.tts.engine != "openai" or url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1")
            or url.username is not None or url.query or url.fragment):
        raise RuntimeError("Local voice required")
    if stream and (cfg.asr.engine != "google" or not cfg.asr.preload_local or not cfg.asr.quick_questions):
        raise RuntimeError("Streaming probe requires preloaded GigaAM and quick_questions")
    dialog = Dialog(cfg.llm)
    if not dialog._local_cache() or cfg.llm.local_race_ms <= 0 or cfg.llm.base_url == "echo":
        await dialog._client.aclose()
        raise RuntimeError("Enable local reserve and parallel start for this probe")
    dialog._internet_context = AsyncMock(return_value="")
    tts = Synthesizer(cfg.tts, Path(tmp))
    svc = SimpleNamespace(cfg=cfg, dialog=dialog, tts=tts, connections={})
    svc.assistant = dialog.assistant = Assistant(svc)
    generate = dialog._tokens
    synth = tts.synth_pcm

    async def stalled_primary(messages, fallback=False, **kw):
        if not fallback:
            await asyncio.Event().wait()
            return
        async for part in generate(messages, fallback=True, **kw):
            yield part

    async def background(started):
        messages = dialog._messages("background", "Расскажи подробно, как образуются облака, и какие они бывают", cached=True)
        while True:
            async for _ in generate(messages, fallback=True, max_tokens=160 if stream else 74):
                started.set()
            if not stream:
                return
            started.clear()
            await asyncio.sleep(0)

    with_pause = []

    async def measure(index, question, expected):
        session = UniproxySession.__new__(UniproxySession)
        session.cfg, session.svc = cfg, svc
        session.device_id = session.session_id = f"synthetic-{index}"
        session._last_female, session._tasks, session._next_out_stream = False, set(), 2
        session._speaker_busy, session.send_json = Mock(), AsyncMock()
        spoken = []
        first = None
        overlap = False
        skip_pause = False

        async def synthesize(text):
            pcm, rate = await synth(text)
            if text != "Секунду." and pcm.size:
                spoken.append(text)
            return pcm, rate

        async def capture(sid, data):
            nonlocal first, overlap, skip_pause
            if not spoken:
                skip_pause = True  # Подсказка действительно отправлена
                return
            if skip_pause:
                skip_pause = False  # 80 мс тишины между подсказкой и ответом
                return
            if (first is None and spoken and data and b"OggS" in data
                    and (b"OpusHead" not in data or data.count(b"OggS") >= 3)):
                first = time.monotonic() - start
                overlap = ready.is_set() and not task.done()

        if stream:
            pcm, rate = await synth(question)
            enc = OggOpusStreamEncoder()
            data = enc.silence(.3) + enc.add(pcm, rate) + enc.silence(1.8) + enc.close()
            pages = split_ogg_pages(data, max_chunk=1)
            svc.recognizer.last_decode = None
        session._send_audio, tts.synth_pcm = capture, synthesize
        ready = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(background(ready))
            await asyncio.wait_for(ready.wait(), 40)
            start = time.monotonic()
            if stream:
                await play_input(session, pages)
            else:
                await session._conversation("probe", "trial", 1, question)
            session._forget_reference()
            if stream:
                task.cancel()
        if first is None:
            raise RuntimeError("No audio")
        if stream:
            last = svc.recognizer.last_decode
            if not last or "reply_ms" not in last or last["backend"] != "gigaam":
                raise RuntimeError("Missing voice timing")
            first = last["reply_ms"] / 1000
            with_pause.append(first + last["quiet_ms"] / 1000)
            print(f"incl_pause={with_pause[-1]:.3f}s", end="  ")
            print(f"prepared={last.get('prepared', False)}  asr_wait={last['ms']}ms", end="  ")
        relevant = bool(re.search(expected, " ".join(spoken), re.I))
        print(f"{index}  audio={first:.3f}s  concurrent={overlap}  keyword={relevant}", flush=True)
        return first, overlap and relevant

    dialog._tokens = stalled_primary
    try:
        if stream:
            svc.recognizer = Recognizer(cfg.asr)
            svc.recognizer._cloud_down_until = time.monotonic() + 86400
            svc.recognizer._transcribe_google = Mock(side_effect=RuntimeError("Cloud disabled for probe"))
            await asyncio.to_thread(svc.recognizer.load)
            await svc.assistant._warm_voice()
        await asyncio.gather(dialog.warm_local(), tts.warm_local())
        if not dialog.local_stats()["warmed"]:
            raise RuntimeError("Local warmup failed")
        print(f"load={os.getloadavg()[0]:.1f}  delay={cfg.llm.local_race_ms}ms")
        results = [await measure(index, *item) for index, item in enumerate(QUESTIONS, 1)]
        times = [t for t, _ in results]
        ok = sum(valid and t <= 2 for t, valid in results)
        if stream:
            svc.recognizer._transcribe_google.assert_not_called()
            print(f"median_incl_pause={statistics.median(with_pause):.3f}s  max_incl_pause={max(with_pause):.3f}s")
        print(f"median={statistics.median(times):.3f}s  max={max(times):.3f}s  concurrent_within_2s={ok}/{len(times)}")
        return int(ok != len(times))
    finally:
        await dialog._client.aclose()
        if tts._client:
            await tts._client.aclose()
        await svc.assistant.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stream", action="store_true", help="Feed local speech through the real Opus and VAD path")
    args = parser.parse_args()
    if os.environ.get("KOLONKA_LIVE_E2E") != "1":
        sys.exit("Set KOLONKA_LIVE_E2E=1 to run this GPU load test")
    with tempfile.TemporaryDirectory() as tmp, patch("alice_server.webtools.context_for", AsyncMock(return_value=None)):
        sys.exit(asyncio.run(probe(tmp, args.stream)))
