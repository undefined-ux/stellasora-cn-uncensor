"""Trigger a full patch build when any CN platform advances."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from patch_release import PLATFORMS, now, output


def baseline(tag):
    if not tag:
        return {code: 0 for code in PLATFORMS.values()}
    data = json.loads(Path("release-versions.json").read_text(encoding="utf-8"))
    if data["release_version"] != tag.removeprefix("patch-"):
        raise ValueError("versions.json does not match the selected release")
    result = {}
    for platform, code in PLATFORMS.items():
        version = data["platforms"][platform]["cn"]
        if type(version) is not int or version <= 0:
            raise ValueError(f"Invalid CN baseline for {platform}")
        result[code] = version
    return result


def ready(fetch_version, versions) -> bool:
    has_updates = False
    for code, old in versions.items():
        current = int(fetch_version("cn", code))
        if current <= 0:
            raise ValueError(f"Invalid CN version for {code}")
        print(f"[{code}] CN {old} -> {current}")
        if current > old:
            has_updates = True
    return has_updates


if __name__ == "__main__":
    from stella_builder.cdn import CdnClient

    versions = baseline(os.environ["RELEASE_TAG"])
    with TemporaryDirectory() as cache, CdnClient(Path(cache)) as cdn:
        if ready(cdn.fetch_res_version, versions):
            output(has_updates="true", patch_version=now())
        else:
            output(has_updates="false")
