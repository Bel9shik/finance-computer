"""Create a versioned child of a merged commit, reachable only via its release tag."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path


APP = Path("cross-platform")
FILES = ("package.json", "package-lock.json", "src-tauri/tauri.conf.json",
         "src-tauri/Cargo.toml", "src-tauri/Cargo.lock")
STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def version(files):
    package, lock, config = (json.loads(files[name]) for name in FILES[:3])
    cargo, cargo_lock = (tomllib.loads(files[name]) for name in FILES[3:])
    [locked] = [p for p in cargo_lock["package"] if p["name"] == "finance-computer"]
    values = {package["version"], lock["version"], lock["packages"][""]["version"],
              config["version"], cargo["package"]["version"], locked["version"]}
    if len(values) != 1 or not STABLE.fullmatch("v" + package["version"]):
        raise ValueError(f"Inconsistent or invalid application versions: {values}")
    return package["version"]


def update(files, old, new):
    # Keep formatting and dependency versions, including crates with the same version.
    result = {}
    for name in FILES:
        if name.endswith(".json"):
            prefix = r'^  "version": ' if name != "package-lock.json" else r'^(?:  |      )"version": '
            count = 2 if name == "package-lock.json" else 1
        else:
            prefix = r'^name = "finance-computer"\nversion = '
            count = 1
        pattern = f'({prefix})"{re.escape(old)}"'
        result[name], changes = re.subn(pattern, rf'\g<1>"{new}"', files[name], count=count, flags=re.M)
        if changes != count:
            raise ValueError(f"Unexpected version field in {name}")
    if version(result) != new:
        raise ValueError("Failed to update all application versions")
    return result


def prepare(pr):
    head = git("rev-parse", "HEAD")
    # For annotated tags the peeled commit supplies *parent, for lightweight tags parent.
    tags = git("for-each-ref", "--format=%(refname:strip=2) %(parent)%(*parent)", "refs/tags/v*")
    latest = (0, 0, 0)
    for line in tags.splitlines():
        tag, _, parents = line.partition(" ")
        match = STABLE.fullmatch(tag)
        if not match:
            continue
        if parents == head:
            subject = git("show", "-s", "--format=%s", f"refs/tags/{tag}^{{commit}}")
            if subject == f"Release {tag} for PR #{pr}":
                return tag
        latest = max(latest, tuple(map(int, match.groups())))

    files = {name: (APP / name).read_text() for name in FILES}
    old = version(files)
    major, minor, patch = latest
    target = max(tuple(map(int, old.split("."))), (major, minor, patch + 1))
    new = ".".join(map(str, target))
    tag = "v" + new
    for name, content in update(files, old, new).items():
        (APP / name).write_text(content)
    git("add", "--", *(str(APP / name) for name in FILES))
    git("commit", "--allow-empty", "-m", f"Release {tag} for PR #{pr}")
    git("tag", "-a", tag, "-m", f"Мои финансы {tag} (#{pr})")
    git("push", "origin", f"refs/tags/{tag}")
    return tag


if __name__ == "__main__":
    print(prepare(int(sys.argv[1])))
