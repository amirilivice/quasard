"""Только фиктивные git-репозитории в tmpfs и чистую логику fresh(). Не трогает /opt и systemd."""
import subprocess
import sqlite3
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import importlib.util
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _load():
    spec = importlib.util.spec_from_file_location("check_deploy_liveness", TOOLS / "check_deploy_liveness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _repo_with(files):
    root = Path(tempfile.mkdtemp(prefix="kdl-")) / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    subprocess.check_call(["git", "-C", str(root), "init", "-q"])
    subprocess.check_call(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                          "commit", "-qm", "init", "--allow-empty"])
    for name in files:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    subprocess.check_call(["git", "-C", str(root), "add", "."])
    return root


class DeployLivenessGit(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_git_porcelain_clean_is_zero(self):
        root = _repo_with([])
        count, sample = self.mod.git_porcelain(root)
        self.assertEqual(count, 0)
        self.assertEqual(sample, [])

    def test_git_porcelain_untracked_counts(self):
        root = _repo_with(["alice_server/untracked_tmp.py", "notes.tmp"])
        count, sample = self.mod.git_porcelain(root)
        self.assertGreater(count, 0)
        self.assertIn("alice_server/untracked_tmp.py", " | ".join(sample))

    def test_git_porcelain_non_repo_is_clean_no_noise(self):
        count, sample = self.mod.git_porcelain(Path("/tmp/does-not-exist-kdl"))
        self.assertEqual(count, 0)
        self.assertEqual(sample, [])

    def test_bridge_files_watches_imported_behavior_modules(self):
        needed = {"alice_server/app.py", "alice_server/assistant_panel.py",
                  "alice_server/intents.py", "alice_server/assistant.py",
                  "alice_server/uniproxy.py"}
        self.assertTrue(needed <= set(self.mod.BRIDGE_FILES),
                        "BRIDGE_FILES must flag restart for every module whose post-start "
                        "edit is NOT live in the running bridge (intents.route parity included)")


class DeployLivenessFresh(unittest.TestCase):
    """Положительный путь STALE (filemtime > старта процесса) — чистая функция, не прод."""

    def setUp(self):
        self.mod = _load()

    def test_fresh_older_mtime_is_fresh(self):
        self.assertTrue(self.mod.fresh(100.0, 200.0))  # файл до старта процесса

    def test_fresh_newer_mtime_is_stale(self):
        self.assertFalse(self.mod.fresh(400.0, 200.0))  # файл изменён ПОСЛЕ старта -> STALE

    def test_fresh_equal_mtime_is_fresh(self):
        self.assertTrue(self.mod.fresh(200.0, 200.0))  # граница <= , не STALE

    def test_fresh_unknown_enter_epoch_is_fresh_no_signal(self):
        self.assertTrue(self.mod.fresh(9999.0, 0.0))  # время старта неизвестно -> не шумим


class ValidationInventoryMath(unittest.TestCase):
    """риск №1 «тесты против устаревшей копии»: расхождение git-инвентаря /opt vs копия."""

    def setUp(self):
        self.mod = _load()

    def test_inventories_equal_not_diverged(self):
        div, sample = self.mod.inventories_diverge({"a", "b", "tests/x.py"}, {"a", "b", "tests/x.py"})
        self.assertFalse(div)
        self.assertEqual(sample, [])

    def test_inventories_prod_has_extra_is_diverged(self):
        div, sample = self.mod.inventories_diverge({"alice_server/app.py", "tests/new_drift.py"},
                                                   {"alice_server/app.py"})
        self.assertTrue(div)
        self.assertIn("tests/new_drift.py", sample)

    def test_inventories_valid_only_is_diverged(self):
        div, sample = self.mod.inventories_diverge({"alice_server/app.py"},
                                                   {"alice_server/app.py", "tools/ghost.sh"})
        self.assertTrue(div)
        self.assertIn("tools/ghost.sh", sample)

    def test_inventories_filter_mirrorable_skips_toml_ghost(self):
        div_prod, _ = self.mod.inventories_diverge(
            {"alice_server/app.py", "home/config.local.toml"}, {"alice_server/app.py"})
        self.assertFalse(div_prod)

    def test_inventories_unequal_after_filter_still_diverges_for_py(self):
        div, sample = self.mod.inventories_diverge({"alice_server/app.py", "tests/new_drift.py"},
                                                   {"alice_server/app.py"})
        self.assertTrue(div)
        self.assertIn("tests/new_drift.py", sample)



class ValidationContentMath(unittest.TestCase):
    """Байты mirrorable-файлов прод vs валид-копия (инвентарь может совпадать)."""

    def setUp(self):
        self.mod = _load()

    def _roots(self, prod_files, valid_files):
        base = Path(tempfile.mkdtemp(prefix="kvc-"))
        prod_root = base / "prod"
        valid_root = base / "valid"
        for root, files in ((prod_root, prod_files), (valid_root, valid_files)):
            root.mkdir(parents=True, exist_ok=True)
            for rel, body in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body)
        return prod_root, valid_root

    def test_same_content_no_drift(self):
        prod_root, valid_root = self._roots({"alice_server/app.py": "x"}, {"alice_server/app.py": "x"})
        div, sample = self.mod.content_drift(prod_root, valid_root, ["alice_server/app.py"])
        self.assertFalse(div)
        self.assertEqual(sample, [])

    def test_differing_bytes_is_drift(self):
        prod_root, valid_root = self._roots({"alice_server/app.py": "new"}, {"alice_server/app.py": "old"})
        div, sample = self.mod.content_drift(prod_root, valid_root, ["alice_server/app.py"])
        self.assertTrue(div)
        self.assertIn("alice_server/app.py", sample)

    def test_missing_in_valid_is_drift(self):
        prod_root, valid_root = self._roots({"tests/new_test.py": "x"}, {})
        div, sample = self.mod.content_drift(prod_root, valid_root, ["tests/new_test.py"])
        self.assertTrue(div)
        self.assertIn("tests/new_test.py", sample)

    def test_non_mirrorable_ignored(self):
        prod_root, valid_root = self._roots({"home/config.local.toml": "a"}, {"home/config.local.toml": "b"})
        div, sample = self.mod.content_drift(prod_root, valid_root, ["home/config.local.toml"])
        self.assertFalse(div)


class DiskOverLogic(unittest.TestCase):
    """Чистый порог диска: строго выше limit - давление, граница - нет."""

    def setUp(self):
        self.mod = _load()

    def test_over_threshold_flagged(self):
        self.assertEqual(self.mod.disk_over({"/opt/kolonka": 95.0, "/srv/backups": 10.0}), ["/opt/kolonka"])

    def test_boundary_not_over(self):
        self.assertEqual(self.mod.disk_over({"/opt/kolonka": 90.0}), [])

    def test_empty_no_over(self):
        self.assertEqual(self.mod.disk_over({}), [])


class DbIntegrityLogic(unittest.TestCase):
    """Целостность БД: ok только при чистых integrity_check и foreign_key_check."""

    def setUp(self):
        self.mod = _load()

    def _db(self, statements):
        tmp = Path(tempfile.mkdtemp(prefix="kdb-"))
        path = tmp / "t.sqlite3"
        con = sqlite3.connect(str(path))
        for s in statements:
            con.execute(s)
        con.commit()
        con.close()
        return path

    def test_ok_db(self):
        path = self._db(["CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)", "INSERT INTO t VALUES (1, 'x')"])
        ok, sample = self.mod.sqlite_integrity(path)
        self.assertTrue(ok)
        self.assertEqual(sample, [])

    def test_fk_orphan_flagged(self):
        path = self._db(["CREATE TABLE p (id INTEGER PRIMARY KEY)", "CREATE TABLE c (id INTEGER PRIMARY KEY, p_id INTEGER REFERENCES p(id))", "INSERT INTO c VALUES (1, 99)"])
        ok, sample = self.mod.sqlite_integrity(path)
        self.assertFalse(ok)
        self.assertTrue(sample)

    def test_garbage_file_flagged(self):
        tmp = Path(tempfile.mkdtemp(prefix="kdb-"))
        path = tmp / "bad.sqlite3"
        path.write_bytes(b"not a database at all, definitely not sqlite" * 4)
        ok, sample = self.mod.sqlite_integrity(path)
        self.assertFalse(ok)
        self.assertTrue(sample)

    def test_missing_file_flagged(self):
        ok, sample = self.mod.sqlite_integrity(Path(tempfile.mkdtemp(prefix="kdb-")) / "nope.sqlite3")
        self.assertFalse(ok)
        self.assertTrue(sample)


class CertExpiryLogic(unittest.TestCase):
    """Чистый порог срока сертификата: строго меньше limit - алерт."""

    def setUp(self):
        self.mod = _load()

    def test_expiring_soon_flagged(self):
        self.assertTrue(self.mod.cert_expiring(10))
        self.assertTrue(self.mod.cert_expiring(0))
        self.assertTrue(self.mod.cert_expiring(-3))

    def test_boundary_and_healthy_not_flagged(self):
        self.assertFalse(self.mod.cert_expiring(30))
        self.assertFalse(self.mod.cert_expiring(84))

    def test_unknown_days_not_flagged(self):
        # Нечитаемый сертификат - fail-closed: молчать при отсутствующем файле нельзя.
        self.assertTrue(self.mod.cert_expiring(None))


class UnpushedLogic(unittest.TestCase):
    """Чистый порог незапушенности: любой коммит вне форка - алерт."""

    def setUp(self):
        self.mod = _load()

    def test_positive_count_flagged(self):
        self.assertTrue(self.mod.unpushed_over(1))
        self.assertTrue(self.mod.unpushed_over(27))

    def test_zero_not_flagged(self):
        self.assertFalse(self.mod.unpushed_over(0))

    def test_unknown_not_flagged(self):
        self.assertFalse(self.mod.unpushed_over(None))


class BackupFreshnessLogic(unittest.TestCase):
    """Свежесть nightly ZFS-снапшота: возраст из имени каталога снимка."""

    def setUp(self):
        self.mod = _load()

    def test_stale_over_limit_flagged(self):
        self.assertTrue(self.mod.backup_stale(49.0))

    def test_boundary_not_stale_and_unknown_silent(self):
        self.assertFalse(self.mod.backup_stale(48.0))
        self.assertFalse(self.mod.backup_stale(3.0))
        self.assertTrue(self.mod.backup_stale(None))  # снапшоты не найдены - fail-closed

    def test_parse_snapshot_ts_valid(self):
        ts = self.mod.parse_snapshot_ts("projects-daily-20261215T022806Z-1631629")
        import datetime as _dt
        expect = _dt.datetime(2026, 12, 15, 2, 28, 6, tzinfo=_dt.timezone.utc).timestamp()
        self.assertEqual(ts, expect)

    def test_parse_snapshot_ts_garbage(self):
        self.assertIsNone(self.mod.parse_snapshot_ts("projects-daily-garbage"))
        self.assertIsNone(self.mod.parse_snapshot_ts("other-20261215T022806Z"))

    def test_newest_age_from_tmp_snapshot_dir(self):
        import datetime as _dt
        tmp = Path(tempfile.mkdtemp(prefix="ksnap-"))
        (tmp / "projects-daily-20261214T022806Z-old").mkdir()
        (tmp / "projects-daily-20261215T022806Z-new").mkdir()
        (tmp / "onedrive-daily-20261215T233003Z-x").mkdir()
        orig = self.mod.SNAPSHOT_DIR
        self.mod.SNAPSHOT_DIR = tmp
        try:
            now = _dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=_dt.timezone.utc).timestamp()
            age = self.mod.newest_snapshot_age_hours(now_ts=now)
        finally:
            self.mod.SNAPSHOT_DIR = orig
        self.assertIsNotNone(age)
        self.assertTrue(9.0 < age < 10.0, age)


class BridgeFilesCoverage(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_covers_llm_asr_tts_and_package_shape(self):
        files = self.mod.BRIDGE_FILES
        for must in ("alice_server/llm.py", "alice_server/asr.py", "alice_server/tts.py"):
            self.assertIn(must, files)
        others = [f for f in files if f != "config.toml"]
        self.assertTrue(all(f.startswith('alice_server/') and f.endswith('.py') for f in others))
        self.assertIn("config.toml", files)
        self.assertGreaterEqual(len(files), 49)


class UnitMirrorDriftTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        self.etc = Path(self.tmp.name) / "etc"
        (self.root / "tools" / "units").mkdir(parents=True)
        self.etc.mkdir(parents=True)

    def _pair(self, name, mirror_text, etc_text):
        (self.root / "tools" / "units" / name).write_text(mirror_text)
        if etc_text is not None:
            (self.etc / name).write_text(etc_text)

    def test_identical_mirrors_pass(self):
        self._pair("kolonka-x.service", "At=1\n", "At=1\n")
        self.assertEqual(self.mod.unit_mirror_drift(self.root, self.etc), [])

    def test_drift_and_missing_detected(self):
        self._pair("kolonka-x.service", "At=1\n", "At=2\n")
        self._pair("kolonka-y.service", "At=1\n", None)
        drift = self.mod.unit_mirror_drift(self.root, self.etc)
        self.assertIn("kolonka-x.service", drift)
        self.assertIn("kolonka-y.service", drift)

    def test_unmirrored_live_unit_detected(self):
        (self.etc / "kolonka-z.service").write_text("At=1\n")
        drift = self.mod.unit_mirror_drift(self.root, self.etc)
        self.assertTrue(any("kolonka-z.service" in d for d in drift))


    def test_unmirrored_live_timer_detected(self):
        (self.etc / "kolonka-x.timer").write_text("[Timer]\n")
        drift = self.mod.unit_mirror_drift(self.root, self.etc)
        self.assertTrue(any("kolonka-x.timer" in d for d in drift))

class RootEnvTests(unittest.TestCase):
    def test_root_env_override(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"KOLONKA_ROOT": "/tmp/kolonka-elsewhere"}):
            mod = _load()
        self.assertEqual(str(mod.ROOT), "/tmp/kolonka-elsewhere")


class CertWebrootTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_webroot_missing_detected(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(self.mod.webroot_missing(str(Path(d) / "nope")))
            self.assertFalse(self.mod.webroot_missing(d))


class DiskMissingTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_missing_path_reported_not_skipped(self):
        from unittest.mock import patch

        def _usage(p):
            if p == "/srv/backups":
                raise FileNotFoundError(p)
            return SimpleNamespace(used=1, total=10)

        with patch.object(self.mod.shutil, "disk_usage", side_effect=_usage):
            over, pcts, missing = self.mod.disk_pressures()
        self.assertEqual(missing, ["/srv/backups"])
        self.assertNotIn("/srv/backups", pcts)


class ApkDriftTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "downloads" / "archive").mkdir(parents=True)
        (self.root / "downloads" / "version.json").write_text(json.dumps({"version_name": "3.46"}))

    def test_identical_apk_passes(self):
        (self.root / "downloads" / "archive" / "kolonka-3.46.apk").write_bytes(b"apk-bytes")
        (self.root / "downloads" / "kolonka-panel.apk").write_bytes(b"apk-bytes")
        self.assertEqual(self.mod.apk_drift(self.root), "")

    def test_differing_apk_detected(self):
        (self.root / "downloads" / "archive" / "kolonka-3.46.apk").write_bytes(b"apk-bytes")
        (self.root / "downloads" / "kolonka-panel.apk").write_bytes(b"other-bytes")
        self.assertIn("!=", self.mod.apk_drift(self.root))

    def test_missing_archive_detected(self):
        (self.root / "downloads" / "kolonka-panel.apk").write_bytes(b"apk-bytes")
        self.assertIn("missing", self.mod.apk_drift(self.root))


class ParseUnitsProbe(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_parse_units_normal_line(self):
        out = "kolonka-bridge.service loaded active running Bridge\n"
        self.assertEqual(self.mod.parse_units(out), ["kolonka-bridge.service"])

    def test_parse_units_bullet_prefixed_line(self):
        out = "● kolonka-liveness.service loaded inactive dead Liveness\n"
        self.assertEqual(self.mod.parse_units(out), ["kolonka-liveness.service"])

    def test_parse_units_skips_other_services(self):
        out = "cron.service loaded active running Cron\nkolonka-wake.service loaded active running Wake\n"
        self.assertEqual(self.mod.parse_units(out), ["kolonka-wake.service"])


if __name__ == "__main__":
    unittest.main()


class BridgeServingProbe(unittest.TestCase):
    """Третий класс сбоя (PID жив, а ASGI не раздаёт /): bridge_serving() через патч urlopen."""

    def setUp(self):
        self.mod = _load()
        import urllib.request
        self._urlopen = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: None

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self._urlopen

    def _cm(self, status):
        from unittest.mock import MagicMock
        cm = MagicMock()
        cm.__enter__.return_value = SimpleNamespace(status=status, read=lambda n: (
            b'{"devices":[{"id":"mini"}],"connections":{"mini":1}}'))
        cm.__exit__.return_value = False
        return cm

    def test_bridge_serving_200_is_serving(self):
        from unittest.mock import patch
        with patch("urllib.request.urlopen", return_value=self._cm(200)):
            serving, detail = self.mod.bridge_serving()
        self.assertTrue(serving)
        self.assertEqual(detail, "HTTP 200 station=online")

    def test_bridge_serving_non_200_is_not_serving(self):
        from unittest.mock import patch
        with patch("urllib.request.urlopen", return_value=self._cm(503)):
            serving, detail = self.mod.bridge_serving()
        self.assertFalse(serving)
        self.assertEqual(detail, "HTTP 503")

    def test_bridge_serving_timeout_is_not_serving(self):
        import urllib.request
        from unittest.mock import patch
        import urllib.error
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
            serving, detail = self.mod.bridge_serving()
        self.assertFalse(serving)
        self.assertIn("URLError", detail)


    def test_bridge_serving_probes_status_endpoint_not_root(self):
        from unittest.mock import patch
        seen = {}

        def fake(req, timeout=None):
            seen["url"] = req.full_url
            return self._cm(200)

        with patch("urllib.request.urlopen", side_effect=fake):
            serving, detail = self.mod.bridge_serving()
        self.assertTrue(serving)
        self.assertTrue(seen.get("url", "").endswith("/_status"), seen.get("url"))


class PanelAskAuthProbe(unittest.TestCase):
    """4-й класс: /assistant/ask не должен отвечать на routed-вопрос без сессии (200 = обход auth)."""

    def setUp(self):
        self.mod = _load()

    def _post(self, status=None, exc=None):
        from unittest.mock import patch, MagicMock

        if exc is not None:
            with patch("urllib.request.urlopen", side_effect=exc):
                return self.mod.panel_ask_auth()
        cm = MagicMock()
        cm.__enter__.return_value = SimpleNamespace(status=status)
        cm.__exit__.return_value = False
        with patch("urllib.request.urlopen", return_value=cm):
            return self.mod.panel_ask_auth()

    def test_ask_unauth_200_is_open_alert(self):
        ok, detail = self._post(status=200)
        self.assertFalse(ok)
        self.assertIn("200", detail)

    def test_ask_unauth_401_is_enforced(self):
        ok, detail = self._post(status=401)
        self.assertTrue(ok)
        self.assertIn("401", detail)

    def test_ask_only_401_confirms_route(self):
        import urllib.error
        for code in (204, 302, 403, 404, 422, 500, 503):
            with self.subTest(code=code):
                self.assertFalse(self._post(status=code)[0])
                self.assertFalse(self._post(exc=urllib.error.HTTPError("url", code, "", {}, None))[0])
        self.assertTrue(self._post(exc=urllib.error.HTTPError("url", 401, "", {}, None))[0])

    def test_ask_unreachable_is_no_answer_route_dead_note(self):
        import urllib.error
        ok, detail = self._post(exc=urllib.error.URLError("refused"))
        self.assertFalse(ok)
        self.assertIn("не удалось достучаться", detail)


class ServiceIsDownLogic(unittest.TestCase):
    """5-й класс: неактивная контролируемая служба = DEAD (rc1), liveness-oneshot исключён."""

    def setUp(self):
        self.down = _load().service_is_down

    def test_inactive_bridge_is_dead(self):
        self.assertTrue(self.down("inactive", "kolonka-bridge.service"))
        self.assertTrue(self.down("failed", "kolonka-proxy.service"))
        self.assertTrue(self.down("deactivating", "kolonka-wake.service"))

    def test_active_is_not_dead(self):
        self.assertFalse(self.down("active", "kolonka-bridge.service"))

    def test_liveness_oneshot_excluded(self):
        self.assertFalse(self.down("inactive", "kolonka-liveness.service"))
        self.assertFalse(self.down("failed", "kolonka-liveness.service"))

class StationHealth(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_station_must_be_registered_and_unambiguous(self):
        registered = [{"id": "mini"}, {"id": "other"}]
        for connections, state in (
            ({}, "offline"), ({"mini": 0}, "offline"), ({"mini": 1, "other": 0}, "online"),
            ({"mini": True}, "invalid"), ({"mini": "1"}, "invalid"), ({"mini": -1}, "invalid"),
            ({"unrelated": 1}, "unknown"), ({"unknown": 1}, "unknown"),
            ({"mini": 2}, "ambiguous"), ({"mini": 1, "other": 1}, "ambiguous"),
        ):
            with self.subTest(connections=connections):
                self.assertEqual(self.mod.station_state({"devices": registered, "connections": connections}), state)

    def test_unusable_status_does_not_pass_for_a_live_speaker(self):
        from unittest.mock import patch
        for raw in (b"{}", b"null", b"<html>", b'{"devices":[],"connections":{}}'):
            with patch("urllib.request.urlopen") as mock:
                response = mock.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = raw
                self.assertFalse(self.mod.bridge_serving()[0])

    def test_local_tls_route_has_to_serve_real_panel(self):
        from unittest.mock import patch
        asset = b"/assistant/static/panel_app.js?v=3"
        for code, body, ok in [(0, asset+b"200", True), (60, b"", False),
                               (0, b"wrong vhost200", False), (0, asset+b"302", False)]:
            with patch("subprocess.run", return_value=SimpleNamespace(returncode=code, stdout=body)) as run:
                self.assertIs(self.mod.station_route()[0], ok)
                args = run.call_args.args[0]
                self.assertIn("--cacert", args)
                self.assertIn("uniproxy.alice.yandex.net:443:127.0.0.1", args)

    def test_disconnected_speaker_does_not_restart_the_bridge(self):
        from unittest.mock import patch
        mod = self.mod
        with patch.object(mod, "svc_field", return_value="active"), \
                patch.object(mod, "bridge_checks", return_value=[("STATION_CONNECTION", False, "offline")]), \
                patch.object(mod, "db_integrity", return_value=(True, [])), \
                patch.object(mod, "apk_drift", return_value=""), \
                patch.object(mod, "unpushed_count", return_value=0), \
                patch.object(mod, "git_porcelain", return_value=(0, [])), \
                patch.object(mod, "newest_snapshot_age_hours", return_value=1), \
                patch("sys.argv", ["check", "--restart"]), patch("builtins.print"), \
                patch("subprocess.run", return_value=SimpleNamespace(stdout="kolonka-bridge.service loaded active running")) as run:
            self.assertEqual(mod.main(), 1)
            self.assertFalse(any("restart" in c.args[0] for c in run.call_args_list))
