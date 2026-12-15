"""Только фиктивные git-репозитории в tmpfs. Никогда не трогает /opt и системный git."""
import subprocess
import tempfile
from pathlib import Path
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