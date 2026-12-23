"""Run on CNB. Pull only published assets from the public GitHub project."""

import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from patch_branch import push_patch
from patch_release import PLATFORMS, choose_patch
from plan_cnb_sync import branch_needed, release_needed
from publish_cnb import publish, repo_base

SOURCE = "undefined-ux/stellasora-cn-uncensor"
# Leave stderr attached to CI for curl's progress meter, retries and errors.
CURL = ["curl", "--disable", "--fail", "--globoff",
        "--proto", "=https", "--connect-timeout", "15", "--retry", "3", "--retry-delay", "3"]
DOWNLOAD_REPORT = "HTTP %{http_code} | received %{size_download} bytes | %{speed_download} B/s | %{time_total}s\n"
PATCH_ARCHIVES = [f"patch-{platform}.tar.gz" for platform in PLATFORMS]
IOS_PACKAGES = ["ios-mitm-windows-x64.zip", "ios-mitm-macos-arm64.tar.gz",
                "ios-mitm-macos-x64.tar.gz", "ios-mitm-linux-x64.tar.gz"]
HELPER_RELEASES = {
    "ios": ("ios-mitm", IOS_PACKAGES),
    "windows": ("windows-helper", ["stella-helper.exe"]),
    "android": ("android-helper", ["stella-helper-android.apk"]),
}


def release_page(page, token):
    url = f"https://api.github.com/repos/{SOURCE}/releases?per_page=100&page={page}"
    print(f"GitHub GET releases page {page} ...", flush=True)
    # Parse quota fields from stdout only. curl writes the human-readable report to stderr.
    report = (
        "%{http_code}|%header{x-ratelimit-remaining}|%header{x-ratelimit-reset}|%header{retry-after}"
        f"%{{stderr}}\n[releases page {page}] {DOWNLOAD_REPORT}"
    )
    with TemporaryDirectory() as tmp:
        body = Path(tmp) / "releases.json"
        args = [*CURL, "--max-time", "90", "--url", url, "--output", str(body), "--write-out", report]
        headers = None
        if token:
            args.extend(["--header", "@-"])
            headers = f"Authorization: Bearer {token}\n".encode()
        result = subprocess.run(args, input=headers, stdout=subprocess.PIPE)
        if result.returncode not in (0, 22):
            result.check_returncode()
        status, remaining, reset, retry = result.stdout.decode("ascii").strip().split("|")
        if status in ("401", "403", "429"):
            mode = "authenticated" if token else "anonymous"
            if remaining == "0" or status == "429" or retry:
                reason = f"rate limited (remaining={remaining}, reset={reset}, retry-after={retry})"
            elif token:
                reason = "check GITHUB_READ_TOKEN validity and repository Contents: read access"
            else:
                reason = "request denied, no GITHUB_READ_TOKEN supplied. Check CNB secret imports"
            raise RuntimeError(f"GitHub Releases API HTTP {status} ({mode}): {reason}")
        result.check_returncode()
        return json.loads(body.read_bytes())


def published():
    releases = {}
    page = 1
    # Pass the token to the API via stdin only. Git, LFS and asset downloads do not need it.
    token = os.environ.pop("GITHUB_READ_TOKEN", "").strip()
    if os.getenv("CNB") and not token:
        raise RuntimeError("Missing GITHUB_READ_TOKEN. Check the CNB secret file and its import permissions.")
    print("GitHub Releases API:", "authenticated" if token else "anonymous")
    while True:
        items = release_page(page, token)
        for item in items:
            if not item["draft"] and not item["prerelease"]:
                releases[item["tag_name"]] = item
        if len(items) < 100:
            return releases
        page += 1


def download(asset, dest):
    name = asset["name"]
    path = dest / name
    url = asset["browser_download_url"]
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name)
            or not url.startswith(f"https://github.com/{SOURCE}/releases/download/")):
        raise ValueError(f"Unexpected GitHub asset: {name}")
    print(f"Downloading {name} ({asset['size']:,} bytes)", flush=True)
    started = monotonic()
    subprocess.run([*CURL, "--location", "--retry-all-errors", "--speed-limit", "1024", "--speed-time", "90",
                    "--write-out", f"%{{stderr}}\n[{name}] {DOWNLOAD_REPORT}",
                    "--output", str(path), "--url", url], check=True)
    if path.stat().st_size != asset["size"]:
        raise ValueError(f"Incomplete download: {name}")
    elapsed = max(monotonic() - started, 0.001)
    print(f"Downloaded {name} in {elapsed:.1f}s ({asset['size'] / 1048576 / elapsed:.2f} MiB/s)", flush=True)
    return path


def verify(assets, dest, kind):
    checks = {}
    helper = HELPER_RELEASES.get(kind)
    manifests = ["SHA256SUMS.txt"] if helper else [a + ".sha256" for a in PATCH_ARCHIVES]
    verified = helper[1] if helper else PATCH_ARCHIVES
    for manifest in manifests:
        for line in (dest / manifest).read_text(encoding="utf-8").splitlines():
            digest, name = line.split(maxsplit=1)
            checks[name.lstrip("*")] = digest
    for name, asset in assets.items():
        with (dest / name).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if asset.get("digest") and asset["digest"] != f"sha256:{digest}":
            raise ValueError(f"GitHub digest mismatch: {name}")
        if name in verified and checks.get(name) != digest:
            raise ValueError(f"SHA256 mismatch: {name}")


def sync(dest, kind, requested, force, *, releases=None):
    if releases is None:
        releases = published()
    if kind == "patch":
        tag, latest = choose_patch(releases, requested, allow_empty=not force)
        if not tag:
            print("No published patch yet")
            return
        expected = PATCH_ARCHIVES + [a + ".sha256" for a in PATCH_ARCHIVES]
        if tag != "latest":
            expected.append("versions.json")
    elif kind in HELPER_RELEASES:
        default_tag, packages = HELPER_RELEASES[kind]
        tag, latest = requested or default_tag, None
        expected = [*packages, "SHA256SUMS.txt"]
    else:
        raise ValueError(f"Expected patch or one of {sorted(HELPER_RELEASES)}")

    item = releases[tag]
    meta = {"tagName": tag, "name": item["name"], "body": item["body"], "assets": item["assets"]}
    assets = {a["name"]: a for a in item["assets"] if a["state"] == "uploaded"}
    missing = set(expected) - assets.keys()
    if missing or len(assets) != len(item["assets"]):
        raise ValueError(f"Incomplete GitHub release {tag}: {sorted(missing)}")
    base = repo_base()
    branch = False
    pending = assets.copy()
    if kind == "patch":
        branch = force or bool(requested)
        if tag != "latest":
            versions = json.loads(download(pending.pop("versions.json"), dest).read_bytes())
            if versions["release_version"] != tag.removeprefix("patch-"):
                raise ValueError("versions.json does not match the selected patch")
            branch = branch or branch_needed(base, "patch", tag, versions)

    release = force or release_needed(base, meta)
    print(f"Sync {tag}: patch branch={branch}, release={release}")
    if not branch and not release:
        return
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(download, a, dest) for a in pending.values()]
        for job in jobs:
            job.result()
    verify(assets, dest, kind)
    if os.getenv("SYNC_DRY_RUN") == "true":
        print("Dry run: assets verified, skipping all writes")
        return
    if branch:
        started = monotonic()
        push_patch(dest, os.environ["CNB_REPO"], tag, latest)
        print(f"Built and pushed patch branch in {monotonic() - started:.1f}s")
    if release:
        started = monotonic()
        publish(base + "/releases", meta, sorted(dest.iterdir()), str(tag == latest).lower())
        print(f"Published CNB release in {monotonic() - started:.1f}s")


def run():
    kind = os.getenv("SYNC_KIND", "patch")
    releases = published()
    if kind == "reconcile":
        tasks = [("patch", "", False)]
        for helper_kind, (default_tag, _) in HELPER_RELEASES.items():
            if default_tag in releases:
                tasks.append((helper_kind, default_tag, False))
    else:
        tasks = [(kind, os.getenv("SYNC_TAG", "").strip(), kind in HELPER_RELEASES or os.getenv("SYNC_FORCE") == "true")]
    for kind, tag, force in tasks:
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / "assets"
            dest.mkdir()
            sync(dest, kind, tag, force, releases=releases)


if __name__ == "__main__":
    if not os.getenv("CNB_TOKEN"):
        raise SystemExit("Missing CNB job token")
    os.environ["CNB_REPO"] = os.environ["CNB_REPO_SLUG"]
    os.environ["CNB_RELEASE_TARGET"] = os.getenv("SYNC_TARGET") or "master"
    run()
