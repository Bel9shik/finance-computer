"""Exercise the release command with synthetic files and no external processes."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile


spec = importlib.util.spec_from_file_location("publish", Path(__file__).with_name("publish-release.py"))
publish = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publish)
TAG = "v0.24.10"
COMMIT = "b" * 40


def asset(name, content):
    return dict(name=name, state="uploaded", size=len(content),
                digest="sha256:" + hashlib.sha256(content).hexdigest())


class PublishTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)
        for name in ("release.keystore", "release.password"):
            (self.folder / name).touch()
        mocks = patch.multiple(publish, run=self.run_fake, SIGNING=self.folder)
        mocks.start()
        self.addCleanup(mocks.stop)
        files = [asset(f"FinanceComputer-{TAG[1:]}-{p}", p.encode()) for p in publish.PACKAGES]
        sums = publish.checksums({f["name"]: f["digest"][7:] for f in files})
        self.data = dict(isDraft=True, isPrerelease=False, tagName=TAG, databaseId=1,
                         body=f"Notes\n<!-- android-pending:42:{COMMIT} -->\n", assets=files + [asset(publish.SUMS, sums)])
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr(publish.UNSIGNED, b"example")
        self.archive = archive.getvalue()
        self.workflow = dict(path=".github/workflows/release.yml", conclusion="success",
                             head_repository={"full_name": publish.REPO}, head_branch="main",
                             event="push", head_sha="merge")
        apk = asset(f"android-unsigned-for-local-signing-{TAG}", self.archive)
        self.responses = {
            "releases/latest": {"tag_name": "v0.24.9"},
            "actions/runs/42": self.workflow,
            f"git/ref/tags/{TAG}": {"object": {"type": "tag", "sha": "annotated"}},
            "git/tags/annotated": {"object": {"type": "commit", "sha": COMMIT}},
            f"commits/{COMMIT}": {"parents": [{"sha": "merge"}]},
            f"actions/runs/42/artifacts?name={apk['name']}": {"artifacts": [dict(apk, expired=False, id=1)]},
        }
        self.badging = (f"package: name='local.financecomputer.multiplatform' versionName='{TAG[1:]}'\n"
                        "native-code: 'arm64-v8a'\n")
        self.cert, self.actions = publish.CERT, []

    def run_fake(self, tool, *args):
        if tool == "gh":
            if args[0] == "api":
                prefix = f"repos/{publish.REPO}/"
                self.assertTrue(args[1].startswith(prefix))
                path = args[1][len(prefix):]
                return self.archive if path == "actions/artifacts/1/zip" else json.dumps(self.responses[path]).encode()
            self.assertEqual(args[2:5], (TAG, "--repo", publish.REPO))
            if args[1] == "view":
                return json.dumps(self.data).encode()
            self.actions.append(args[1])
            if args[1] == "upload":
                file = args[-1]
                self.data["assets"] = [a for a in self.data["assets"] if a["name"] != file.name]
                self.data["assets"].append(asset(file.name, file.read_bytes()))
            else:
                self.assertIn("--draft=false", args)
                self.assertIn("--latest", args)
                self.assertNotIn("android-pending", args[-1].read_text())
                self.assertEqual(len((self.folder / publish.SUMS).read_text().splitlines()), 6)
            return b""
        if tool.name == "aapt":
            return self.badging.encode()
        if tool.name == "apksigner":
            if args[0] == "verify":
                return f"Signer #1 certificate SHA-256 digest: {self.cert}\n".encode()
            self.actions.append("sign")
            args[-2].write_bytes(b"signed")
        return b""

    def test_preview_never_signs_or_writes(self):
        publish.finish(TAG, self.folder, self.folder, False)
        self.assertEqual(self.actions, [])

    def test_publish_after_merge(self):
        publish.finish(TAG, self.folder, self.folder, True)
        self.assertEqual(self.actions, ["sign", "upload", "upload", "edit"])

    def test_manual_rerun_checks_exact_tag(self):
        self.workflow.update(event="workflow_dispatch", head_branch=TAG, head_sha=COMMIT)
        publish.verify_run(TAG, "42", COMMIT)
        self.workflow.update(head_sha="other")
        with self.assertRaises(ValueError):
            publish.verify_run(TAG, "42", COMMIT)

    def test_refuse_before_signing(self):
        for target, change in (
            (self.responses["releases/latest"], {"tag_name": "v0.25.0"}),
            (self.data, {"isDraft": False}), (self.data, {"body": "notes only"}),
            (self.data["assets"][0], {"digest": "sha256:" + "0" * 64}),
            (self.workflow, {"conclusion": "failure"}), (self.workflow, {"head_sha": "other"}),
            (self.responses["git/tags/annotated"]["object"], {"sha": "a" * 40}),
            (vars(self), {"archive": b"modified"}), (vars(self), {"badging": self.badging + "android.permission.INTERNET"}),
        ):
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(ValueError):
                publish.finish(TAG, self.folder, self.folder, True)
        self.assertEqual(self.actions, [])

    def test_wrong_signer_never_uploaded(self):
        self.cert = "0" * 64
        with self.assertRaisesRegex(ValueError, "certificate"):
            publish.finish(TAG, self.folder, self.folder, True)
        self.assertEqual(self.actions, ["sign"])

    def test_interrupted_upload_stays_draft_and_can_resume(self):
        def interrupted(tool, *args):
            if "--clobber" in args:
                return b""  # Simulate the server still reporting the five-package checksum.
            return self.run_fake(tool, *args)

        with patch.object(publish, "run", interrupted), self.assertRaisesRegex(ValueError, "upload failed"):
            publish.finish(TAG, self.folder, self.folder, True)
        self.assertEqual(self.actions, ["sign", "upload"])
        self.actions.clear()
        publish.finish(TAG, self.folder, self.folder, True)
        self.assertEqual(self.actions, ["sign", "upload", "edit"])


if __name__ == "__main__":
    unittest.main()
