"""Upload a complete release to CNB while it is a draft, then publish it."""

import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path


def repo_base():
    return "https://api.cnb.cool/" + os.environ["CNB_REPO"].strip("/") + "/-"


def api(method, url, payload=None, *, missing_ok=False):
    parsed = urllib.parse.urlsplit(url)
    if parsed[:2] != ("https", "api.cnb.cool"):
        raise ValueError("Unexpected CNB API origin")
    # Never print signed URLs, upload confirmation tokens, or API response bodies.
    operation = parsed.path.split("/-/")[-1]
    if method == "POST" and payload is None:
        operation = "asset-upload-confirmation"
    label = f"CNB {method} {operation}"
    args = [
        "curl", "--disable", "--silent", "--fail", "--proto", "=https", "--connect-timeout", "10",
        "--max-time", "60", "--request", method, "--write-out", "\n%{http_code} %{time_total}",
        "--header", "Accept: application/vnd.cnb.api+json",
        "--header", "Authorization: Bearer " + os.environ["CNB_TOKEN"],
    ]
    if method == "GET":
        args += ["--retry", "2", "--retry-max-time", "90"]
    data = None
    if payload is not None:
        args += ["--header", "Content-Type: application/json", "--data-binary", "@-"]
        data = json.dumps(payload).encode()
    print(f"{label} ...", flush=True)
    result = subprocess.run([*args, "--url", url], input=data, capture_output=True)
    if result.returncode not in (0, 22):  # curl --fail still writes the HTTP status for errors
        raise RuntimeError(f"{label} failed (curl {result.returncode})")
    body, _, stats = result.stdout.rpartition(b"\n")
    status, seconds = stats.decode("ascii").split()
    print(f"{label} -> HTTP {status} ({seconds}s)", flush=True)
    if missing_ok and status == "404":
        return None
    if not status.startswith("2"):
        raise RuntimeError(f"{label} failed with HTTP {status}")
    return json.loads(body) if body.strip() else {}


def upload(endpoint, path):
    size = path.stat().st_size
    print(f"Uploading {path.name} ({size:,} bytes)", flush=True)
    info = api("POST", endpoint + "/asset-upload-url", {
        "asset_name": path.name, "size": size, "overwrite": True, "ttl": 0,
    })
    verify = urllib.parse.urlsplit(info["verify_url"])
    if "ttl" not in urllib.parse.parse_qs(verify.query):
        verify = verify._replace(query=(verify.query + "&ttl=0").lstrip("&"))
    # Use a separate curl request without CNB credentials for the signed storage URL.
    args = [
        "curl", "--disable", "--proto", "=https", "--connect-timeout", "15",
        "--speed-limit", "1024", "--speed-time", "90", "--progress-bar",
        "--upload-file", str(path), "--output", os.devnull,
        "--write-out", "%{http_code} %{size_upload} %{time_total}", "--url", info["upload_url"],
    ]
    # curl writes a progress bar and diagnostics to the same stream. Only log percentages.
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace") as proc:
        threshold = 10
        for line in proc.stderr:
            progress = re.search(r"(\d+(?:\.\d+)?)%\s*$", line)
            if progress and float(progress[1]) >= threshold:
                percent = int(float(progress[1]))
                print(f"PUT {path.name}: {percent}%", flush=True)
                threshold = (percent // 10 + 1) * 10
        stats = proc.stdout.read()
    if proc.returncode:
        raise RuntimeError(f"CNB upload failed for {path.name} (curl {proc.returncode})")
    status, sent, seconds = stats.split()
    print(f"PUT {path.name} -> HTTP {status} ({sent} bytes, {seconds}s)", flush=True)
    if not status.startswith("2") or int(sent) != size:
        raise RuntimeError(f"CNB upload failed for {path.name}")
    api("POST", verify.geturl())


def find_release(base, tag):
    existing = api("GET", f"{base}/tags/{urllib.parse.quote(tag, safe='')}", missing_ok=True)
    if existing is not None:
        return existing
    # Unpublished drafts may only be visible in the authenticated list.
    page = 1
    while True:
        items = api("GET", f"{base}?page={page}&page_size=100")
        for item in items:
            if item["tag_name"] == tag:
                return item
        if len(items) < 100:
            return None
        page += 1


def publish(base, meta, assets, latest):
    if not assets:
        raise ValueError("No release assets")
    tag = meta["tagName"]
    details = {
        "name": meta.get("name") or f"Patch {tag}",
        "body": meta.get("body") or "",
        "prerelease": bool(meta.get("isPrerelease", False)),
    }
    draft = dict(details, draft=True, make_latest="false")
    existing = find_release(base, tag)
    if existing is None:
        print(f"Creating draft {tag}", flush=True)
        release = api("POST", base, dict(
            draft, tag_name=tag, target_commitish=os.environ["CNB_RELEASE_TARGET"],
        ))
    else:
        print(f"Updating {tag} (id={existing['id']}, draft={existing.get('draft')})", flush=True)
        release = existing
        if not existing.get("draft"):
            api("PATCH", f"{base}/{existing['id']}", draft)

    endpoint = f"{base}/{release['id']}"
    if not api("GET", endpoint).get("draft"):
        raise RuntimeError("CNB release is not a draft, refusing to overwrite assets")
    for index, path in enumerate(assets, 1):
        print(f"[{index}/{len(assets)}]", end=" ", flush=True)
        upload(endpoint, path)

    state = api("GET", endpoint)
    sizes = {item["name"]: item["size"] for item in state["assets"]}
    if not state.get("draft") or any(sizes.get(p.name) != p.stat().st_size for p in assets):
        raise RuntimeError("CNB draft or uploaded asset sizes did not match")
    api("PATCH", endpoint, dict(details, draft=False, make_latest=latest))
    print(f"Published {len(assets)} assets for {tag} on CNB")


if __name__ == "__main__":
    if not os.environ.get("CNB_TOKEN"):
        raise SystemExit("Missing CNB_TOKEN")
    base = repo_base() + "/releases"
    meta = json.loads(Path("release-meta.json").read_text(encoding="utf-8"))
    files = sorted(p for p in Path(sys.argv[1]).iterdir() if p.is_file())
    publish(base, meta, files, os.environ["IS_LATEST"])
