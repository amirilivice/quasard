"""Integration diagnostics should not manufacture successful checks."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tools import probe_integrations as probes


class IntegrationProbes(unittest.TestCase):
    def test_emby_uses_configured_server_without_powering_on_tv(self):
        for result, level in (({"Version": "1"}, "PASS"), ({}, "FAIL")):
            with patch("alice_server.emby.Emby") as emby, patch.object(probes, "report") as report:
                emby.return_value._request = AsyncMock(return_value=result)
                probes.emby_probe()
                emby.return_value._request.assert_awaited_once_with("GET", "/System/Info")
                self.assertFalse(emby.return_value.tv.mock_calls)
                self.assertEqual(report.call_args.args[1], level)

    def test_vacuum_200_requires_a_state(self):
        for data, level in ((b'{"state":"charging"}', "PASS"), (b'{"battery":99}', "FAIL"), (b"oops", "FAIL")):
            with patch.object(probes, "http", return_value=(200, data, 0.1)), patch.object(probes, "report") as report:
                probes.vacuum_probe()
                self.assertEqual(report.call_args.args[1], level)

    def test_music_token_does_not_depend_on_the_launch_directory(self):
        from alice_server.config import MusicCfg
        from alice_server.music_zgpd import Music
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ZGPD_TOKEN": "", "ZGPD_TOKEN_FILE": ""}):
            root = Path(tmp)
            (root / "zgpd_token.txt").write_text("default-test-value")
            self.assertEqual(Music(MusicCfg(), root)._token, "default-test-value")
            target = root / "override.txt"
            os.environ["ZGPD_TOKEN_FILE"] = str(target)
            self.assertFalse(Music(MusicCfg(), root).enabled)
            target.write_text("file-test-value\n")
            self.assertEqual(Music(MusicCfg(), root)._token, "file-test-value")
            os.environ["ZGPD_TOKEN"] = "override-test-value"
            self.assertEqual(Music(MusicCfg(), root)._token, "override-test-value")

    def test_proxy_health_checks_body_and_status(self):
        for status, body, level in [(200, b'{"status":"ok"}', "PASS"), (500, b'{"status":"ok"}', "FAIL"),
                                    (404, b"missing", "FAIL"), (200, b'{"status":"error"}', "FAIL")]:
            with patch.object(probes, "http", return_value=(status, body, 0.1)) as request, patch.object(probes, "report") as report:
                probes.zgpd_probe()
                self.assertTrue(request.call_args.args[1].endswith("/health"))
                self.assertEqual(report.call_args.args[1], level)
