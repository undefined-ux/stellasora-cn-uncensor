"""Ask the CNB master pipeline to pull a published release. No asset transfer here."""

import os
import sys

from publish_cnb import CnbHttpError, api, repo_base


def trigger(kind):
    if not os.getenv("CNB_TOKEN"):
        raise SystemExit("Missing CNB_TOKEN")
    repo = os.environ["CNB_REPO"]
    tag = os.getenv("RELEASE_TAG", "").strip()
    if kind == "patch":
        title = f"同步补丁 · {tag}" if tag else "同步最新补丁"
    elif kind == "ios":
        title = f"同步 iOS 工具包 · {tag or 'ios-mitm'}"
    else:
        raise ValueError("Expected patch or ios")
    env = {
        "SYNC_KIND": kind,
        "SYNC_TAG": tag,
        # Rebuilding the same tag can replace assets without changing their sizes.
        "SYNC_FORCE": "true",
        "SYNC_TARGET": os.environ["CNB_RELEASE_TARGET"],
    }
    try:
        api("POST", repo_base() + "/build/start", {
            "branch": "master", "event": "api_trigger_sync_release", "title": title, "env": env,
        })
    except CnbHttpError as exc:
        if exc.status == "403":
            print("::error::CNB denied build/start. Check CNB_TOKEN repo-cnb-trigger:rw "
                  "and the user's build permissions on master.")
        raise
    print(f"Requested {kind} sync. Check the CNB pipeline for completion: https://cnb.cool/{repo}/-/build")


if __name__ == "__main__":
    trigger(sys.argv[1])
