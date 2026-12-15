"""Select published patch releases and generate patch metadata for GitHub Actions."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PLATFORMS = {"windows": "win", "android": "and", "ios": "ios"}
FORMAT = "%Y%m%d%H%M"


def valid_version(tag):
    if not re.fullmatch(r"[0-9]{12}", tag):
        return False
    try:
        datetime.strptime(tag, FORMAT)
    except ValueError:
        return False
    return True


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in values.items():
            print(f"{key}={value}", file=stream)


def now():
    return datetime.now(timezone.utc).strftime(FORMAT)


def validate():
    version = os.environ["INPUT_PATCH_VERSION"].strip() or now()
    if not valid_version(version):
        raise ValueError("Expected a UTC patch version in YYYYMMDDHHMM format")
    output(patch_version=version, release_tag=f"patch-{version}")


def select_patch(*, allow_empty=False):
    # Compare UTC versions across both tag formats. Prefer patch- on ties.
    tags = subprocess.check_output([
        "gh", "api", "--paginate", f"repos/{os.environ['GH_REPO']}/releases?per_page=100",
        "--jq", ".[] | select(.draft == false and .prerelease == false) | .tag_name",
    ], text=True).splitlines()
    tag, latest = choose_patch(tags, os.getenv("INPUT_RELEASE_TAG", "").strip(), allow_empty=allow_empty)
    print(f"Selected patch {tag or '(initial build)'}, latest patch {latest or '(none)'}")
    output(release_tag=tag, latest_tag=latest, is_latest=str(bool(tag) and tag == latest).lower())


def choose_patch(tags, requested, *, allow_empty=False):
    patches = {tag: tag.removeprefix("patch-") for tag in tags}
    patches = {tag: version for tag, version in patches.items() if valid_version(version)}
    latest = max(patches, key=lambda tag: (patches[tag], tag.startswith("patch-")), default="")
    # The original unversioned patch used the literal tag "latest".
    if requested and requested not in patches and not (requested == "latest" and requested in tags):
        raise ValueError("Requested tag is not a published patch")
    tag = requested or latest
    if not tag and not allow_empty:
        raise ValueError("No published patch release to sync")
    return tag, latest


def metadata():
    version = os.environ["PATCH_VERSION"]
    versions = {}
    for platform in PLATFORMS:
        log = Path(f"out/build-{platform}.log").read_text(encoding="utf-8", errors="replace")
        versions[platform] = {}
        for region in ("CN", "INTL"):
            match = re.search(rf"\b{region}:\s+.*?latest RES_VER=([0-9]+)", log)
            if not match or int(match[1]) <= 0:
                raise ValueError(f"Missing {region} RES_VER for {platform}")
            versions[platform][region.lower()] = int(match[1])

    payload = {"release_version": version, "platforms": versions}
    Path("dist/versions.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    run = os.environ["GITHUB_RUN_ID"]
    url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}"
    lines = [
        f"**PATCH Ver** `{version}` (UTC)", "",
        "| 平台 | 国服 (CN) RES_VER | 国际服 (INTL) RES_VER |",
        "| --- | ---: | ---: |",
    ]
    for platform, label in (("windows", "Windows"), ("android", "Android"), ("ios", "iOS")):
        info = versions[platform]
        lines.append(f"| {label} | `{info['cn']}` | `{info['intl']}` |")
    sha = os.environ["GITHUB_SHA"]
    lines.extend(["", f"[构建记录 #{run}]({url}) · 构建提交 `{sha}`"])
    Path("release-notes.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    commands = {
        "validate": validate,
        "select": select_patch,
        "baseline": lambda: select_patch(allow_empty=True),
        "metadata": metadata,
    }
    commands[sys.argv[1]]()
