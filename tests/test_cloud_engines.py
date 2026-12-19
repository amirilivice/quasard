"""Локальные речевые модели и опциональный совместимый HTTP-сервер."""
import asyncio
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


class LocalSpeechTests(unittest.IsolatedAsyncioTestCase):
    def voice(self, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Synthesizer(TtsCfg(engine="openai", base_url="http://127.0.0.1:8778/v1", cache=False, **kw),
                           Path(tmp.name))

    async def test_silero_pcm(self):
        syn = self.voice()
        syn._client = AsyncMock()
        syn._client.post.return_value = httpx.Response(200, content=_wav_bytes(),
                                                       request=httpx.Request("POST", syn.cfg.base_url))
        pcm, rate = await syn.synth_pcm("Привет")
        self.assertEqual(rate, 48000)
        self.assertGreater(pcm.size, 0)
        self.assertEqual(syn._client.post.await_args.args[0], syn.cfg.base_url + "/audio/speech")

    async def test_no_external_tts_when_local_down(self):
        syn = self.voice()
        syn._openai = AsyncMock(side_effect=ConnectionError)
        with self.assertRaises(ConnectionError):
            await syn.synth_pcm("Привет")
        syn._openai.assert_awaited_once()
        self.assertEqual(syn._openai.await_args.args[1], syn.cfg.base_url)

    async def test_explicit_second_speech_server(self):
        syn = self.voice(fallback_base_url="http://127.0.0.1:8999/v1")
        syn._openai = AsyncMock(side_effect=[ConnectionError(), (np.ones(48000), 48000)])
        pcm, rate = await syn.synth_pcm("Привет")
        self.assertEqual(pcm.size, rate)
        self.assertEqual([x.args[1] for x in syn._openai.await_args_list],
                         [syn.cfg.base_url, syn.cfg.fallback_base_url])

    async def test_local_preview_never_calls_remote_decoder(self):
        rec = Recognizer(AsrCfg(engine="gigaam", quick_questions=True, preview_questions=True))
        rec._local_ready = True
        pcm = np.ones(24000, dtype=np.float32)
        with patch.object(rec, "_transcribe_local", return_value="Сколько времени?") as local, \
                patch.object(rec, "_transcribe_openai", side_effect=AssertionError) as remote:
            self.assertTrue(rec.can_prepare())
            task = asyncio.create_task(rec.prepare_question(pcm))
            self.assertEqual(await rec.transcribe(pcm, prepared=task), "Сколько времени?")
            self.assertTrue(rec.last_decode["prepared"])
            local.assert_called_once()
            remote.assert_not_called()

    async def test_local_command_only_taken_from_full_recording(self):
        rec = Recognizer(AsrCfg(engine="gigaam", quick_questions=True, preview_questions=True))
        rec._local_ready = True
        pcm = np.ones(24000, dtype=np.float32)
        with patch.object(rec, "_transcribe_local", side_effect=["Включи телевизор", "Выключи телевизор"]) as local, \
                patch.object(rec, "_transcribe_openai", side_effect=AssertionError) as remote:
            task = asyncio.create_task(rec.prepare_question(pcm[:18000]))
            self.assertEqual(await rec.transcribe(pcm, prepared=task), "Выключи телевизор")
            self.assertEqual(local.call_args.args[0].size, pcm.size)
            self.assertNotIn("prepared", rec.last_decode)
            remote.assert_not_called()

    async def test_local_mode_ignores_external_backoff_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "asr_cloud.json").write_text('{"until":9999999999}')
            rec = Recognizer(AsrCfg(engine="gigaam"), state_dir=tmp)
            self.assertEqual(rec.diagnostics()["cooldown_s"], 0)


class AsrCompatibleTests(unittest.TestCase):
    def _rec(self):
        cfg = AsrCfg(engine="openai", model="local-whisper", local_model="v3_e2e_rnnt",
                     base_url="https://example.test/v1", api_key="k")
        return Recognizer(cfg)

    def test_multipart_transcription_used(self):
        rec = self._rec()
        payload = {"text": " привет, братан "}
        with patch("httpx.post", return_value=_FakeResponse(payload)) as post:
            out = rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        self.assertEqual(out, "привет, братан")
        self.assertEqual(post.call_args[0][0], "https://example.test/v1/audio/transcriptions")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer k")
        self.assertEqual(post.call_args.kwargs["data"]["model"], "local-whisper")
        self.assertTrue(post.call_args.kwargs["files"]["file"][1].startswith(b"RIFF"))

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
        payload = {"text": " привет "}
        with patch("httpx.post", return_value=_FakeResponse(payload)) as post:
            rec.transcribe_sync(np.zeros(ASR_RATE // 4, dtype=np.float32))
        timeout = post.call_args.kwargs["timeout"]
        self.assertEqual(timeout.read, 7.5)
        self.assertEqual(timeout.connect, 2.0)
        self.assertEqual(rec.diagnostics()["last"]["backend"], "openai")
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
        payload = {"text": " привет "}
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