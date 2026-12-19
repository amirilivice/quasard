"""Integration diagnostics should not manufacture successful checks."""
import unittest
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
