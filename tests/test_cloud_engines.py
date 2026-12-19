"""Облачные движки: Gemini TTS и Gemini ASR с откатом на локальные резервы."""
import base64
import io
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np

from alice_server.asr import ASR_RATE, Recognizer
from alice_server.config import AsrCfg, TtsCfg
from alice_server.tts import Synthesizer


def _wav_bytes(rate=24000, seconds=1, freq=440):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = (np.sin(2 * np.pi * freq * np.arange(rate * seconds) / rate) * 12000).astype(np.int16)
        w.writeframes(frames.tobytes())
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload

    @property
    def headers(self):
        return {}


class _FakeClient:
    def __init__(self, response):
        self._response = response
        self.calls = []

    async def post(self, url, **kw):
        self.calls.append((url, kw))
        return self._response


class _SeqClient:
    """Отдаёт ответы по очереди; последний повторяется."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    async def post(self, url, **kw):
        self.calls += 1
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class TtsGeminiTests(unittest.IsolatedAsyncioTestCase):
    def _cfg(self, **over):
        cfg = TtsCfg(engine="gemini", base_url="https://example.test/v1beta", api_key="k",
                     gemini_model="m-tts", voice="Puck", fallback_base_url="http://local/v1", cache=False)
        for k, v in over.items():
            setattr(cfg, k, v)
        return cfg

    async def test_synth_parses_inline_audio(self):
        wav = _wav_bytes()
        payload = {"candidates": [{"content": {"parts": [
            {"text": "игнор"},
            {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav).decode()},
        }]}}]}
        syn = Synthesizer(self._cfg(), Path(tempfile.mkdtemp()))
        syn._client = _FakeClient(_FakeResponse(payload))
        pcm, rate = await syn.synth_pcm("привет")
        self.assertEqual(rate, 48000)
        self.assertGreater(pcm.size, 100)
        url, kw = syn._client.calls[0]
        self.assertIn("/models/m-tts:generateContent", url)
        self.assertEqual(kw["headers"]["x-goog-api-key"], "k")

    async def test_falls_back_to_local_openai(self):
        syn = Synthesizer(self._cfg(), Path(tempfile.mkdtemp()))

        async def boom(text):
            raise RuntimeError("cloud down")

        called = {}

        async def fake_openai(text, base):
            called["base"] = base
            return np.zeros(100, dtype=np.float32), 48000

        syn._gemini = boom
        syn._openai = fake_openai
        pcm, rate = await syn.synth_pcm("привет")
        self.assertEqual(called["base"], "http://local/v1")
        self.assertEqual(rate, 48000)

    async def test_429_retries_then_succeeds(self):
        wav = _wav_bytes()
        ok = _FakeResponse({"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav).decode()}}]}}]})
        syn = Synthesizer(self._cfg(), Path(tempfile.mkdtemp()))
        syn._client = _SeqClient([_FakeResponse(None, status_code=429), ok])
        with patch("asyncio.sleep", new=AsyncMock()):
            pcm, rate = await syn.synth_pcm("привет")
        self.assertGreater(pcm.size, 0)
        self.assertEqual(rate, 48000)
        self.assertEqual(syn._client.calls, 2)

    async def test_429_twice_falls_back_to_local(self):
        r429 = _FakeResponse(None, status_code=429)
        syn = Synthesizer(self._cfg(), Path(tempfile.mkdtemp()))
        syn._client = _SeqClient([r429])
        called = {}

        async def fake_openai(text, base):
            called["base"] = base
            return np.zeros(10, dtype=np.float32), 48000

        syn._openai = fake_openai
        with patch("asyncio.sleep", new=AsyncMock()):
            await syn.synth_pcm("привет")
        self.assertEqual(called["base"], "http://local/v1")
        self.assertEqual(syn._client.calls, 2)

    async def test_openai_failure_falls_back_to_gemini(self):
        syn = Synthesizer(self._cfg(engine="openai", fallback_engine="gemini",
                                    fallback_base_url="", cache=False), Path(tempfile.mkdtemp()))

        async def boom(text, base):
            raise RuntimeError("local down")

        async def fake_gemini(text, base_url=None, voice=None):
            fake_gemini.calls.append((text, base_url, voice))
            return "gemini-pcm", 48000

        fake_gemini.calls = []
        syn._openai = boom
        syn._gemini = fake_gemini
        pcm, rate = await syn.synth_pcm("привет")
        self.assertEqual((pcm, rate), ("gemini-pcm", 48000))
        self.assertEqual(fake_gemini.calls[0][1],
                         "https://generativelanguage.googleapis.com/v1beta")
        self.assertEqual(fake_gemini.calls[0][2], "Puck")

    async def test_raises_without_fallback(self):
        syn = Synthesizer(self._cfg(fallback_base_url=""), Path(tempfile.mkdtemp()))

        async def boom(text):
            raise RuntimeError("cloud down")

        syn._gemini = boom
        with self.assertRaises(RuntimeError):
            await syn.synth_pcm("привет")


class AsrGoogleTests(unittest.TestCase):
    def _rec(self):
        cfg = AsrCfg(engine="google", model="gemini-3.5-transcribe", local_model="v3_e2e_rnnt",
                     base_url="https://example.test/v1beta", api_key="k")
        return Recognizer(cfg)

    def test_google_transcription_used(self):
        rec = self._rec()
        payload = {"candidates": [{"content": {"parts": [{"text": " привет, братан "}]}}]}
        with patch("httpx.post", return_value=_FakeResponse(payload)) as post:
            out = rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        self.assertEqual(out, "привет, братан")
        self.assertIn(":generateContent", post.call_args[0][0])

    def test_falls_back_to_gigaam_on_failure(self):
        rec = self._rec()
        with patch("httpx.post", side_effect=RuntimeError("cloud down")):
            rec._transcribe_local = lambda pcm: "локально"
            out = rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        self.assertEqual(out, "локально")

    def test_load_skips_gigaam_for_cloud_engines(self):
        rec = self._rec()
        with patch("alice_server.asr._get_silero", return_value=None):
            rec.load()
        self.assertIsNone(rec._model)

    def test_cloud_timeout_comes_from_config(self):
        rec = self._rec()
        self.assertEqual(rec.cfg.cloud_timeout_s, 10.0)
        rec.cfg.cloud_timeout_s = 7.5
        payload = {"candidates": [{"content": {"parts": [{"text": " привет "}]}}]}
        with patch("httpx.post", return_value=_FakeResponse(payload)) as post:
            rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        timeout = post.call_args.kwargs["timeout"]
        self.assertEqual(timeout.read, 7.5)
        self.assertEqual(timeout.connect, 2.0)
        self.assertEqual(rec.diagnostics()["last"]["backend"], "google")
        self.assertNotIn("привет", str(rec.diagnostics()))

    def test_shorter_cloud_timeout_caps_connect_time_and_reports_fallback(self):
        rec = self._rec()
        rec.cfg.cloud_timeout_s = 0.8
        rec._transcribe_local = lambda pcm: "локально"
        with patch("httpx.post", side_effect=httpx.ConnectTimeout("timeout")) as post:
            self.assertEqual(rec.transcribe_sync(np.zeros(ASR_RATE)), "локально")
        self.assertEqual(post.call_args.kwargs["timeout"].connect, 0.8)
        status = rec.diagnostics()
        self.assertEqual(status["last"]["backend"], "gigaam")
        self.assertGreater(status["cooldown_s"], 0)
        self.assertTrue(status["last"]["recognized"])
        self.assertNotIn("локально", str(status))

    def test_preload_is_opt_in_for_cloud(self):
        rec = self._rec()
        rec.cfg.preload_local = True
        with patch("alice_server.asr._get_silero"), patch.object(rec, "_ensure_gigaam") as warm:
            rec.load()
        warm.assert_called_once()

    def _429(self):
        response = httpx.Response(429, request=httpx.Request("POST", "https://example.test"))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            return exc  # настоящий путь: asr.py читает exc.response.status_code
        raise AssertionError("ожидался HTTPStatusError")

    def test_429_disables_cloud_for_a_while(self):
        rec = self._rec()
        rec._transcribe_local = lambda pcm: "локально"
        with patch("httpx.post", side_effect=self._429()) as post:
            pcm = np.zeros(ASR_RATE // 4, dtype=np.float32)
            self.assertEqual(rec.transcribe_sync(pcm), "локально")
            self.assertEqual(rec.transcribe_sync(pcm), "локально")
        self.assertEqual(post.call_count, 1, "обречённый облачный вызов не должен повторяться")
        self.assertGreater(rec._cloud_down_until, 0)

    def test_cooldown_grows_and_caps(self):
        rec = self._rec()
        rec._transcribe_local = lambda pcm: "локально"
        with patch("httpx.post", side_effect=self._429()):
            pcm = np.zeros(ASR_RATE // 4, dtype=np.float32)
            for expected in (300, 600):
                rec._cloud_down_until = 0.0
                rec.transcribe_sync(pcm)
                self.assertAlmostEqual(rec._cloud_down_until, time.monotonic() + expected, delta=5)
            rec._cloud_429s = 20
            rec._cloud_down_until = 0.0
            rec.transcribe_sync(pcm)
            self.assertAlmostEqual(rec._cloud_down_until, time.monotonic() + 3600, delta=5)

    def test_success_resets_cooldown(self):
        rec = self._rec()
        rec._cloud_down_until = 1.0  # монотонное время давно больше — кулдаун не активен
        payload = {"candidates": [{"content": {"parts": [{"text": " привет "}]}}]}
        with patch("httpx.post", return_value=_FakeResponse(payload)):
            self.assertEqual(rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32)), "привет")
        self.assertEqual(rec._cloud_down_until, 0.0)
        self.assertEqual(rec._cloud_429s, 0)

    def test_other_error_cools_cloud_briefly(self):
        rec = self._rec()
        rec._transcribe_local = lambda pcm: "локально"
        with patch("httpx.post", side_effect=RuntimeError("соединение оборвано")):
            rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        self.assertEqual(rec._cloud_429s, 0)
        self.assertGreater(rec._cloud_down_until, time.monotonic())
        self.assertLessEqual(rec._cloud_down_until - time.monotonic(), 60)

    def test_timeout_falls_back_to_local_and_cools(self):
        rec = self._rec()
        calls = []

        def local(pcm):
            calls.append(pcm.size)
            return "локально"

        rec._transcribe_local = local
        with patch("httpx.post", side_effect=httpx.ReadTimeout("время вышло")) as post:
            out = rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        self.assertEqual(out, "локально")
        self.assertEqual(len(calls), 1, "локальный резерв обязан отработать")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(rec._cloud_429s, 0)
        self.assertLessEqual(rec._cloud_down_until - time.monotonic(), 60)


if __name__ == "__main__":
    unittest.main()