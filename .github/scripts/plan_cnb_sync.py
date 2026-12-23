"""Decide which CNB targets need repair before downloading large patch archives."""

from publish_cnb import api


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


HELPER_TAGS = {"ios-mitm", "windows-helper", "android-helper"}


def release_needed(base, meta):
    tag = meta["tagName"]
    remote = api("GET", f"{base}/releases/tags/{tag}", missing_ok=True)
    if not remote or remote.get("draft") or remote.get("prerelease"):
        print(f"CNB release {tag} is missing or unpublished")
        return True
    # Helpers reuse fixed tags. Their notes identify the source commit even for equal-sized rebuilds.
    if tag in HELPER_TAGS and (remote.get("body") or "").split() != (meta.get("body") or "").split():
        print(f"CNB helper release notes for {tag} differ from GitHub")
        return True
    sizes = {a["name"]: a["size"] for a in remote.get("assets") or []}
    missing = [a["name"] for a in meta["assets"] if sizes.get(a["name"]) != a["size"]]
    if missing:
        print(f"Missing or incomplete assets for {tag}: {', '.join(missing)}")
        return True
    print(f"CNB release {tag} has all {len(meta['assets'])} assets")
    return False
