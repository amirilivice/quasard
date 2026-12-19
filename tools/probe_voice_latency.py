#!/usr/bin/env python3
"""Synthetic local conversation under contention. No station, live history or cloud calls."""
import asyncio
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from alice_server.assistant import Assistant  # noqa: E402
from alice_server.config import load_config  # noqa: E402
from alice_server.llm import Dialog  # noqa: E402
from alice_server.tts import Synthesizer  # noqa: E402
from alice_server.uniproxy import UniproxySession  # noqa: E402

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


async def probe(tmp):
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
        async for _ in generate(messages, fallback=True, max_tokens=74):
            started.set()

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
            nonlocal skip_pause
            pcm, rate = await synth(text)
            if text == "Секунду.":
                skip_pause = True
            elif pcm.size:
                spoken.append(text)
            return pcm, rate

        async def capture(sid, data):
            nonlocal first, overlap, skip_pause
            if spoken and skip_pause:
                skip_pause = False  # 80 мс тишины между подсказкой и ответом
                return
            if (first is None and spoken and data and b"OggS" in data
                    and (b"OpusHead" not in data or data.count(b"OggS") >= 3)):
                first = time.monotonic() - start
                overlap = not task.done()

        session._send_audio, tts.synth_pcm = capture, synthesize
        ready = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(background(ready))
            await asyncio.wait_for(ready.wait(), 40)
            start = time.monotonic()
            await session._conversation("probe", "trial", 1, question)
            session._forget_reference()
        if first is None:
            raise RuntimeError("No audio")
        relevant = bool(re.search(expected, " ".join(spoken), re.I))
        print(f"{index}  audio={first:.3f}s  concurrent={overlap}  keyword={relevant}", flush=True)
        return first, overlap and relevant

    dialog._tokens = stalled_primary
    try:
        await asyncio.gather(dialog.warm_local(), tts.warm_local())
        if not dialog.local_stats()["warmed"]:
            raise RuntimeError("Local warmup failed")
        print(f"load={os.getloadavg()[0]:.1f}  delay={cfg.llm.local_race_ms}ms")
        results = [await measure(index, *item) for index, item in enumerate(QUESTIONS, 1)]
        times = [t for t, _ in results]
        ok = sum(valid and t <= 2 for t, valid in results)
        print(f"median={statistics.median(times):.3f}s  max={max(times):.3f}s  concurrent_within_2s={ok}/{len(times)}")
        return int(ok != len(times))
    finally:
        await dialog._client.aclose()
        if tts._client:
            await tts._client.aclose()
        await svc.assistant.close()


if __name__ == "__main__":
    if os.environ.get("KOLONKA_LIVE_E2E") != "1":
        sys.exit("Set KOLONKA_LIVE_E2E=1 to run this GPU load test")
    with tempfile.TemporaryDirectory() as tmp:
        sys.exit(asyncio.run(probe(tmp)))
