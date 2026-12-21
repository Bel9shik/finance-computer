"""Use real manifests and a local-only Git remote, without any signing credentials."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prepare_release import APP, FILES, update, version


SCRIPT = Path(__file__).resolve().with_name("prepare_release.py")
ROOT = SCRIPT.parents[2]


class PrepareReleaseTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.repo = Path(work.name) / "main"
        self.repo.mkdir()
        self.git("init", "--quiet", "-b", "main")
        self.git("config", "user.name", "Release Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "tag.gpgsign", "false")
        self.git("init", "--bare", "--quiet", "../remote.git")
        self.git("remote", "add", "origin", "../remote.git")
        for name in FILES:
            path = self.repo / APP / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / APP / name, path)
        # Pin the fixture version so later app releases don't change the assertions.
        files = {name: (self.repo / APP / name).read_text() for name in FILES}
        for name, content in update(files, version(files), "0.24.1").items():
            (self.repo / APP / name).write_text(content)
        self.git("add", "cross-platform")
        self.git("commit", "-m", "Initial")
        self.git("tag", "v0.24.9")
        self.git("tag", "v1.0.0-beta")
        self.git("commit", "--allow-empty", "-m", "Merged PR")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def prepare(self):
        self.git("switch", "--quiet", "--detach", "main")
        return subprocess.run([sys.executable, SCRIPT, "123"], cwd=self.repo, text=True,
                              capture_output=True, check=True).stdout.strip()

    def test_patch_retries_and_next_merge(self):
        main = self.git("rev-parse", "main")
        self.assertEqual(self.prepare(), "v0.24.10")
        self.assertEqual(self.git("rev-parse", "v0.24.10^"), main)
        self.assertEqual(self.git("rev-parse", "main"), main)
        self.assertEqual(self.git("ls-remote", "--heads", "origin"), "")
        self.assertIn("refs/tags/v0.24.10", self.git("ls-remote", "--tags", "origin"))
        self.assertEqual(version({n: (self.repo / APP / n).read_text() for n in FILES}), "0.24.10")
        self.assertEqual(len(self.git("diff", "--name-only", "main", "HEAD").splitlines()), 5)
        self.assertEqual(self.prepare(), "v0.24.10")
        self.git("switch", "--quiet", "main")
        self.git("commit", "--allow-empty", "-m", "Another PR")
        self.assertEqual(self.prepare(), "v0.24.11")

    def test_inconsistent_versions_fail_before_push(self):
        path = self.repo / APP / "src-tauri/tauri.conf.json"
        path.write_text(path.read_text().replace('"version": "', '"version": "99.'))
        self.git("commit", "-am", "Inconsistent version")
        with self.assertRaises(subprocess.CalledProcessError) as failed:
            self.prepare()
        self.assertIn("Inconsistent or invalid application versions", failed.exception.stderr)
        self.assertEqual(self.git("ls-remote", "origin"), "")

    def test_unrelated_tag_on_another_child_is_not_reused(self):
        self.git("switch", "--quiet", "--detach", "main")
        self.git("commit", "--allow-empty", "-m", "Unrelated")
        self.git("tag", "v0.24.10")
        self.assertEqual(self.prepare(), "v0.24.11")

    def test_only_application_versions_change(self):
        files = {name: (self.repo / APP / name).read_text() for name in FILES}
        old = version(files)
        changed = update(files, old, "9.8.7")
        self.assertEqual(version(changed), "9.8.7")
        for name in FILES:
            diff = [b for a, b in zip(files[name].splitlines(), changed[name].splitlines()) if a != b]
            self.assertEqual(len(diff), 2 if name == "package-lock.json" else 1)


if __name__ == "__main__":
    unittest.main()
