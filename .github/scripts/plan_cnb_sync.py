"""Decide which CNB targets need repair before downloading large patch archives."""

import json
import os
from pathlib import Path

from patch_release import output
from publish_cnb import api, repo_base


def branch_needed(base, branch, tag, versions):
    raw = f"{base}/git/raw/{branch}"
    current = api("GET", f"{raw}/versions.json", missing_ok=True)
    if current == versions:
        print(f"{branch} already matches {tag}")
        return False
    # A deliberate rollback remains in place until a newer patch is released.
    rollback = api("GET", f"{raw}/.manual-rollback.json", missing_ok=True)
    if rollback and rollback.get("latest_tag") == tag:
        print(f"Keeping manual rollback to {rollback['tag']} until the next patch")
        return False
    print(f"{branch} needs {tag}")
    return True


def release_needed(base, meta):
    tag = meta["tagName"]
    remote = api("GET", f"{base}/releases/tags/{tag}", missing_ok=True)
    if not remote or remote.get("draft") or remote.get("prerelease"):
        print(f"CNB release {tag} is missing or unpublished")
        return True
    sizes = {a["name"]: a["size"] for a in remote.get("assets") or []}
    missing = [a["name"] for a in meta["assets"] if sizes.get(a["name"]) != a["size"]]
    if missing:
        print(f"Missing or incomplete assets for {tag}: {', '.join(missing)}")
        return True
    print(f"CNB release {tag} has all {len(meta['assets'])} assets")
    return False


def plan():
    if os.environ["GITHUB_EVENT_NAME"] != "schedule":
        output(branch="true", release="true")
        return
    meta = json.loads(Path("release-meta.json").read_text(encoding="utf-8"))
    versions = json.loads(Path("github-versions.json").read_text(encoding="utf-8"))
    tag = meta["tagName"]
    if versions["release_version"] != tag.removeprefix("patch-"):
        raise ValueError("GitHub versions.json does not match the selected patch")
    base = repo_base()
    branch = branch_needed(base, os.environ["CNB_BRANCH"], tag, versions)
    release = release_needed(base, meta)
    print(f"Repair {tag}: branch={branch}, release={release}")
    output(branch=str(branch).lower(), release=str(release).lower())


if __name__ == "__main__":
    plan()
