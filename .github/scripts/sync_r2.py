"""Publish one verified GitHub patch release to the private Worker bucket."""

import base64
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from patch_branch import extract
from patch_release import PLATFORMS, valid_version

BUCKET = "stellasora-patches"
PREFIX = "stella-patch/v1/"
BLOBS = PREFIX + "blobs/"
CURRENT = PREFIX + "current.json"


def prepare(assets, root, tag):
    version = tag.removeprefix("patch-")
    if not valid_version(version) or json.loads((assets / "versions.json").read_bytes())["release_version"] != version:
        raise ValueError("Expected versions.json matching the selected patch tag")
    files, blobs = {}, {}

    def add(code, path, expected=None):
        data = path.read_bytes()
        md5 = hashlib.md5(data).hexdigest()
        if not data or (expected and expected != (md5, len(data))):
            raise ValueError(f"Size or MD5 mismatch: {path.name}")
        digest = hashlib.sha256(data).hexdigest()
        files[f"{code}/{path.name}"] = {"sha256": digest, "size": len(data)}
        blobs[BLOBS + digest] = (path, md5)

    for platform, code in PLATFORMS.items():
        archive = assets / f"patch-{platform}.tar.gz"
        checksum, name = (assets / (archive.name + ".sha256")).read_text().split()
        with archive.open("rb") as stream:
            if name.lstrip("*") != archive.name or hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise ValueError(f"SHA256 mismatch: {archive.name}")

        folder = root / code
        extract(archive, folder, code)
        manifest = folder / f"ss_{code}.mani"
        rows = manifest.read_text(encoding="utf-8").splitlines()
        if [line for line in rows if line.startswith("$RES_VER:")] != [f"$RES_VER:{version}"]:
            raise ValueError(f"Unexpected patch version: {manifest.name}")
        names = set()
        for row in rows:
            if not row or row.startswith(("$", "#")):
                continue
            name, md5, size, _crc, _tag = row.split("|")
            if (not re.fullmatch(r"[A-Za-z0-9._-]+\.unity3d", name)
                    or ".." in name or name.casefold() in names):
                raise ValueError(f"Invalid or duplicate patch name: {name}")
            names.add(name.casefold())
            add(code, folder / name, (md5.lower(), int(size)))
        if not names:
            raise ValueError(f"Empty patch: {manifest.name}")
        add(code, manifest)
        print(f"Verified {platform}: {len(names)} bundles")
    return {"version": version, "files": files}, blobs


def publish(client, index, blobs):
    # Only this workflow owns the hash-named objects in this prefix.
    existing = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=BLOBS):
        for item in page.get("Contents", []):
            if re.fullmatch(BLOBS + "[0-9a-f]{64}", item["Key"]):
                existing[item["Key"]] = (item["ETag"].strip('"'), item["Size"])

    def upload(key):
        path, md5 = blobs[key]
        if existing.get(key) == (md5, path.stat().st_size):
            return 0
        with path.open("rb") as stream:
            result = client.put_object(Bucket=BUCKET, Key=key, Body=stream,
                                       ContentMD5=base64.b64encode(bytes.fromhex(md5)).decode())
        if result["ETag"].strip('"') != md5:
            raise RuntimeError(f"R2 ETag mismatch: {path.name}")
        return 1

    with ThreadPoolExecutor(max_workers=6) as pool:
        uploaded = sum(pool.map(upload, blobs))
    print(f"Uploaded {uploaded}, reused {len(blobs) - uploaded} objects")
    # This single PUT switches all three platforms. A failed upload never moves it.
    client.put_object(Bucket=BUCKET, Key=CURRENT, ContentType="application/json",
                      Body=json.dumps(index, separators=(",", ":")).encode())
    print(f"Published {index['version']} to {BUCKET}")

    obsolete = existing.keys() - blobs.keys()
    for key in obsolete:
        client.delete_object(Bucket=BUCKET, Key=key)
    print(f"Removed {len(obsolete)} obsolete patch objects")


def main():
    import boto3
    from botocore.config import Config

    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    if not re.fullmatch("[0-9a-f]{32}", account):
        raise ValueError("Expected a Cloudflare account ID")
    client = boto3.client(
        "s3", endpoint_url=f"https://{account}.r2.cloudflarestorage.com", region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(request_checksum_calculation="when_required", retries={"mode": "standard", "max_attempts": 5}),
    )
    with TemporaryDirectory() as tmp:
        index, blobs = prepare(Path("dist"), Path(tmp), os.environ["RELEASE_TAG"])
        publish(client, index, blobs)


if __name__ == "__main__":
    main()
