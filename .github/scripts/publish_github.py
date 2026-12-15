"""Publish GitHub assets only after verifying the complete draft."""

import json
import os
import subprocess
from pathlib import Path


def gh(*args):
    print(f"GitHub {args[0]} {args[1]} ...", flush=True)
    return subprocess.check_output(["gh", *args], text=True, encoding="utf-8")


def publish(tag, title, assets, latest):
    if not assets:
        raise ValueError("No release assets")
    tags = gh("api", "--paginate", f"repos/{os.environ['GH_REPO']}/releases?per_page=100",
              "--jq", ".[].tag_name").splitlines()
    details = ("--title", title, "--notes-file", "release-notes.md")
    if tag in tags:
        gh("release", "edit", tag, "--draft", *details)
    else:
        gh("release", "create", tag, "--draft", "--target", os.environ["GITHUB_SHA"], *details)

    if not json.loads(gh("release", "view", tag, "--json", "isDraft"))["isDraft"]:
        raise RuntimeError("GitHub release is not a draft, refusing to replace assets")
    print(f"Uploading {len(assets)} assets to GitHub draft {tag}", flush=True)
    gh("release", "upload", tag, *map(str, assets), "--clobber")
    state = json.loads(gh("release", "view", tag, "--json", "isDraft,assets"))
    sizes = {a["name"]: a["size"] for a in state["assets"] if a["state"] == "uploaded"}
    if not state["isDraft"] or any(sizes.get(p.name) != p.stat().st_size for p in assets):
        raise RuntimeError("GitHub draft or uploaded asset sizes did not match")
    gh("release", "edit", tag, "--draft=false", f"--latest={latest}")
    print(f"Published {len(assets)} assets for {tag} on GitHub")


if __name__ == "__main__":
    tag = os.environ["RELEASE_TAG"]
    title = os.environ["RELEASE_TITLE"]
    files = sorted(p for p in Path("dist").iterdir() if p.is_file())
    publish(tag, title, files, os.environ["IS_LATEST"])
    meta = {"tagName": tag, "name": title, "body": Path("release-notes.md").read_text(encoding="utf-8")}
    Path("release-meta.json").write_text(json.dumps(meta), encoding="utf-8")
