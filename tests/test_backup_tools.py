"""Only temporary files and fake pool metadata. Never invoke real retention."""
from pathlib import Path
import subprocess
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"


class BackupTools(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_retention(self):
        base = self.root / "kolonka"
        base.mkdir()
        (base / "manual").mkdir()
        (base / "pre-symlink").symlink_to(base / "manual")
        for i in range(159):
            (base / f"pre-{i}").mkdir()
        script = (TOOLS / "rotate_backups.sh").read_text()
        # Never pass the actual project path to the process.
        script = script.replace('Path("/srv/backups/kolonka")', repr_path(base))
        self.assertNotIn('Path("/srv/backups/kolonka")', script)
        script = script.replace("if os.fstat(fd).st_uid or", "if False or")
        def run(body, days, apply=True):
            cmd = ["bash", "-s", "--", "kolonka", str(days)]
            return subprocess.run(cmd + (["--apply"] if apply else []),
                                  input=body, capture_output=True, text=True)
        self.assertNotEqual(run(script, 60).returncode, 0)
        script = script.replace("mount = subprocess.check_output(",
                                'mount = "/srv/backups backups zfs" or subprocess.check_output(')
        self.assertNotEqual(run(script, 5).returncode, 0)
        self.assertIn("selected=0", run(script, 60).stdout)
        later = script.replace("time.time_ns()", "(time.time_ns()+61*86400*10**9)")
        self.assertIn("selected=99", run(later, 60, False).stdout)
        self.assertEqual(len(list(base.iterdir())), 161)
        (base / "pre-0" / ".keep").touch()
        result = run(later, 60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(base.iterdir())), 63)
        self.assertTrue((base / "pre-0" / ".keep").exists())
        self.assertTrue((base / "manual").is_dir())
        self.assertTrue((base / "pre-symlink").is_symlink())

    def test_validation(self):
        prod, valid = self.root / "prod", self.root / "valid"
        valid.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(valid), *args], text=True)
        git("init", "-q")
        asset = "alice_server/static/panel_app.js"
        for root in (prod, valid):
            (root / "alice_server/static").mkdir(parents=True)
            for name in (asset, "alice_server/assistant_panel.py", "alice_server/intents.py", "alice_server/assistant.py", "alice_server/uniproxy.py", "wake_listener.py"):
                (root / name).write_text("one")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fixture")
        subprocess.check_call(["git", "-C", str(prod), "init", "-q"])
        subprocess.check_call(["git", "-C", str(prod), "add", "."])
        subprocess.check_call(["git", "-C", str(prod), "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fixture"])
        original = git("rev-parse", "HEAD")
        (prod / asset).write_text("two")
        script = (TOOLS / "sync_validation.sh").read_text()
        script = script.replace("PROD=/opt/kolonka", f"PROD={prod}")
        script = script.replace("VALID=/devel/kolonka-validation-20261207", f"VALID={valid}")
        script = script.replace("/devel/tmp/kolonka-sync-", str(self.root) + "/kolonka-sync-")
        self.assertNotIn("/opt/kolonka", script)
        self.assertNotIn("/devel/kolonka-validation-", script)
        def run(body):
            return subprocess.run(["bash"], input=body, text=True, capture_output=True,
                                  env={"HOME": str(self.root), "PATH": "/usr/bin:/bin", "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@t"})
        for fake in ("return 23", "return 0"):
            failed = run("rsync() { " + fake + "; }\n" + script)
            self.assertNotEqual(failed.returncode, 0)
            self.assertNotIn("SYNC_OK", failed.stdout)
            self.assertEqual(git("rev-parse", "HEAD"), original)
        result = run(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((valid / asset).read_text(), "two")
        self.assertNotEqual(git("rev-parse", "HEAD"), original)
        self.assertEqual(git("status", "--porcelain"), "")
        (prod / asset).unlink()
        self.assertNotEqual(run(script).returncode, 0)


def repr_path(path):
    return f"Path({str(path)!r})"
