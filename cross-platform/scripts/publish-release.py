"""Verify a release draft. Only --publish signs the APK and writes to GitHub."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


REPO = "Bel9shik/finance-computer"
SIGNING = Path(__file__).resolve().parents[1] / ".local-signing"
CERT = "18bbabac7c24292e56269b72984c9bc02dc6b5d31b03ad925844c019f71efa02"
PACKAGES = ("Linux-x64.AppImage", "Linux-x64.deb", "macOS-universal.dmg",
            "PWA.zip", "Windows-x64-setup.exe")
SUMS = "SHA256SUMS.txt"
UNSIGNED = "app-universal-release-unsigned.apk"
PENDING = re.compile(r"(?m)^<!-- android-pending:([0-9]+):([0-9a-f]{40}) -->\s*\Z")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def version(tag):
    require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag), "Expected vX.Y.Z")
    return tuple(map(int, tag[1:].split(".")))


def run(*args):
    return subprocess.check_output(args, stdin=subprocess.DEVNULL)


def api(path):
    return json.loads(run("gh", "api", f"repos/{REPO}/{path}"))


def draft(tag):
    data = json.loads(run("gh", "release", "view", tag, "--repo", REPO,
                          "--json", "databaseId,isDraft,isPrerelease,tagName,body,assets"))
    require(data["isDraft"] and not data["isPrerelease"] and data["tagName"] == tag,
            "Expected an unpublished stable draft for the requested tag")
    require(version(tag) > version(api("releases/latest")["tag_name"]),
            "Refusing to replace a newer or equal release")
    return data


def verify_run(tag, run_id, commit):
    info = api(f"actions/runs/{run_id}")
    require(info["path"] == ".github/workflows/release.yml" and info["conclusion"] == "success"
            and info["head_repository"]["full_name"] == REPO, "Unexpected release workflow")
    ref = api(f"git/ref/tags/{tag}")["object"]
    if ref["type"] == "tag":
        ref = api(f"git/tags/{ref['sha']}")["object"]
    require(ref["type"] == "commit" and ref["sha"] == commit, "Release tag moved since build")
    if info["head_branch"] == "main" and info["event"] == "push":
        parents = api(f"commits/{ref['sha']}")["parents"]
        require([p["sha"] for p in parents] == [info["head_sha"]], "Wrong release parent")
    else:
        require(info["event"] in ("push", "workflow_dispatch") and info["head_branch"] == tag
                and info["head_sha"] == ref["sha"], "Workflow did not build this tag")


def download_apk(tag, run_id, apk):
    name = f"android-unsigned-for-local-signing-{tag}"
    artifacts = api(f"actions/runs/{run_id}/artifacts?name={name}")["artifacts"]
    require(len(artifacts) == 1 and artifacts[0]["name"] == name and not artifacts[0]["expired"],
            "Missing or expired APK artifact. Rebuild the tag.")
    artifact = artifacts[0]
    archive = run("gh", "api", f"repos/{REPO}/actions/artifacts/{artifact['id']}/zip")
    require(artifact["digest"] == "sha256:" + hashlib.sha256(archive).hexdigest(),
            "APK archive checksum mismatch")
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        require(files.namelist() == [UNSIGNED], "Unexpected APK archive contents")
        apk.write_bytes(files.read(UNSIGNED))


def check_apk(sdk, apk, tag):
    info = run(sdk / "aapt", "dump", "badging", apk).decode()
    require(info.startswith("package: name='local.financecomputer.multiplatform' ")
            and f" versionName='{tag[1:]}'" in info.splitlines()[0]
            and "native-code: 'arm64-v8a'" in info.splitlines()
            and "android.permission.INTERNET" not in info and "application-debuggable" not in info,
            "Unexpected Android package, version, architecture or permissions")


def sign(sdk, apk, signed):
    key, password = SIGNING / "release.keystore", SIGNING / "release.password"
    require(key.is_file() and password.is_file(), "Local Android signing files required")
    aligned = apk.with_name("aligned.apk")
    run(sdk / "zipalign", "-P", "16", "4", apk, aligned)
    run(sdk / "apksigner", "sign", "--ks", key, "--ks-key-alias", "finance",
        "--ks-pass", f"file:{password}", "--out", signed, aligned)
    run(sdk / "zipalign", "-c", "-P", "16", "4", signed)
    certs = run(sdk / "apksigner", "verify", "--print-certs", signed).decode()
    require(re.findall(r"(?m)^Signer #\d+ certificate SHA-256 digest: (.+)$", certs) == [CERT],
            "APK certificate differs from previous releases")


def checksums(digests):
    return "".join(f"{digests[name]}  {name}\n" for name in sorted(digests)).encode()


def assets(data):
    result = {}
    for asset in data["assets"]:
        require(asset["state"] == "uploaded" and asset["size"] > 0
                and re.fullmatch("sha256:[0-9a-f]{64}", asset["digest"] or "")
                and asset["name"] not in result, "Invalid release asset")
        result[asset["name"]] = asset["digest"][7:]
    return result


def finish(tag, sdk, folder, publish):
    version(tag)
    data = draft(tag)
    marker = PENDING.search(data["body"])
    require(marker, "Expected the Android signing marker at the end of the draft")
    run_id, commit = marker.groups()
    prefix = f"FinanceComputer-{tag[1:]}-"
    apk, signed = folder / UNSIGNED, folder / (prefix + "Android-arm64.apk")
    packages = assets(data)
    sums = packages.pop(SUMS, None)
    uploaded = packages.pop(signed.name, None)
    require(set(packages) == {prefix + suffix for suffix in PACKAGES}, "Unexpected draft files")
    # A previous attempt may have uploaded the signed APK before replacing the sums.
    initial = hashlib.sha256(checksums(packages)).hexdigest()
    require(sums == initial or (uploaded and sums in (
        None, hashlib.sha256(checksums({**packages, signed.name: uploaded})).hexdigest())),
        "Draft checksum mismatch")
    verify_run(tag, run_id, commit)
    download_apk(tag, run_id, apk)
    check_apk(sdk, apk, tag)
    if not publish:
        print(f"Verified draft {tag} and unsigned APK from run {run_id}. Use --publish to sign and publish.")
        return

    sign(sdk, apk, signed)
    packages[signed.name] = hashlib.sha256(signed.read_bytes()).hexdigest()
    require(not uploaded or uploaded == packages[signed.name], "Conflicting Android asset")
    manifest = folder / SUMS
    manifest.write_bytes(checksums(packages))
    packages[SUMS] = hashlib.sha256(manifest.read_bytes()).hexdigest()
    notes = folder / "notes.md"
    notes.write_text(data["body"][:marker.start()] +
                     "**Android 7+, arm64** — APK подписан прежним ключом. Разрешения INTERNET нет.\n")
    require(draft(tag) == data, "Draft changed during verification")
    if not uploaded:
        run("gh", "release", "upload", tag, "--repo", REPO, signed)
    run("gh", "release", "upload", tag, "--repo", REPO, "--clobber", manifest)
    ready = draft(tag)
    require(ready["databaseId"] == data["databaseId"] and ready["body"] == data["body"]
            and assets(ready) == packages, "Draft contents changed or upload failed")
    verify_run(tag, run_id, commit)
    print(run("gh", "release", "edit", tag, "--repo", REPO, "--latest", "--draft=false",
              "--notes-file", notes).decode().strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--publish", action="store_true", help="Sign locally, upload and publish")
    args = parser.parse_args()
    os.environ.update(GH_PROMPT_DISABLED="1", GH_HOST="github.com")
    java = Path("/Applications/Android Studio.app/Contents/jbr/Contents/Home")
    if java.is_dir():
        os.environ["JAVA_HOME"] = str(java)
    tools = Path(os.getenv("ANDROID_HOME", Path.home() / "Library/Android/sdk")) / "build-tools"
    sdk = tools / ("37.0.0" if (tools / "37.0.0").is_dir() else "36.0.0")
    try:
        with tempfile.TemporaryDirectory() as work:
            finish(args.tag, sdk, Path(work), args.publish)
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Release stopped: {exc}\n")
