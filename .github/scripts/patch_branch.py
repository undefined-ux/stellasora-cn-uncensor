"""Build the CNB patch branch from verified archives in a fresh repository."""

import json
import shutil
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

from patch_release import PLATFORMS


def extract(archive, dest, code):
    dest.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            parts = PurePosixPath(member.name).parts
            if member.isdir():
                continue
            if (not member.isfile() or parts[:2] != ("patch", code) or len(parts) < 3
                    or ".." in parts or ".git" in parts or "\\" in member.name):
                raise ValueError(f"Unexpected archive entry: {member.name}")
            path = dest.joinpath(*parts[2:])
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
    if not any(dest.iterdir()):
        raise ValueError(f"Empty patch: {code}")


def push_patch(assets, repo, tag, latest):
    root = assets.parent / "patch-repo"
    root.mkdir()
    for platform, code in PLATFORMS.items():
        dest = root / ("android" if code == "and" else code)
        extract(assets / f"patch-{platform}.tar.gz", dest, code)
    if (assets / "versions.json").is_file():
        shutil.copyfile(assets / "versions.json", root / "versions.json")
    if tag != latest:
        (root / ".manual-rollback.json").write_text(
            json.dumps({"tag": tag, "latest_tag": latest}) + "\n", encoding="utf-8")
    (root / ".gitattributes").write_text("*.unity3d filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")

    def git(*args, capture=False):
        return subprocess.run(["git", *args], cwd=root, check=True, text=True,
                              stdout=subprocess.PIPE if capture else None).stdout

    git("init", "-b", "patch")
    git("lfs", "install", "--local")
    git("config", "user.name", "CNB CI")
    git("config", "user.email", "ci@users.noreply.cnb.cool")
    git("add", ".")
    count = len(git("lfs", "ls-files", capture=True).splitlines())
    if not count:
        raise RuntimeError("No Git LFS patch bundles")
    print(f"Tracked Git LFS files: {count}")
    git("commit", "--quiet", "-m", f"chore(patch): sync release {tag}")
    git("remote", "add", "cnb", f"https://cnb.cool/{repo}.git")
    # Git and Git LFS both use the job token without writing it into the remote URL.
    helper = '!f() { if [ "$1" = get ]; then printf "username=cnb\\npassword=%s\\n" "$CNB_TOKEN"; fi; }; f'
    git("-c", "credential.helper=", "-c", "credential.helper=" + helper,
        "push", "--force", "cnb", "HEAD:refs/heads/patch")
