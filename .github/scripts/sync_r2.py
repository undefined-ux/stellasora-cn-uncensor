"""Publish one verified GitHub patch release to R2 with atomic URL Rewrite switching."""

import base64
import hashlib
import json
import os
import re
import secrets
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from patch_branch import extract
from patch_release import PLATFORMS, valid_version

BUCKET = "stellasora-patches"
DEFAULT_HOSTNAME = "xtlr.genermanium.top"
RELEASES_PREFIX = "releases/"
RELEASE_ID_RE = re.compile(r"^[0-9]{12}-[0-9a-f]{12}$")
ACTIVE_EXPR_RE = re.compile(r'concat\("/releases/([0-9]{12}-[0-9a-f]{12})"')

PATCH_RULE_REF = "stellasora_patch_rewrite"
R2_PATCH_RULE_REF = "stellasora_r2_patch_rewrite"
MANAGED_RULE_REFS = frozenset({PATCH_RULE_REF, R2_PATCH_RULE_REF})

MANIFEST_CONTENT_TYPE = "text/plain; charset=utf-8"
MANIFEST_CACHE_CONTROL = "no-store"
BUNDLE_CONTENT_TYPE = "application/octet-stream"
BUNDLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


@dataclass(frozen=True)
class PatchObject:
    rel_key: str
    path: Path
    md5: str
    size: int
    content_type: str
    cache_control: str


def make_release_id(version):
    if not valid_version(version):
        raise ValueError(f"Invalid patch version: {version}")
    return f"{version}-{secrets.token_hex(6)}"


def parse_release_id_from_key(key):
    if not key.startswith(RELEASES_PREFIX):
        return None
    rest = key[len(RELEASES_PREFIX):]
    rid, sep, _ = rest.partition("/")
    if not sep or not RELEASE_ID_RE.fullmatch(rid):
        return None
    return rid


def extract_active_release(rules, hostname):
    for rule in rules or []:
        if rule.get("ref") != PATCH_RULE_REF:
            continue
        if rule.get("enabled") is False:
            continue
        expr = rule.get("expression", "")
        if f'http.host eq "{hostname}"' not in expr:
            continue
        path_expr = (
            rule.get("action_parameters", {})
            .get("uri", {})
            .get("path", {})
            .get("expression", "")
        )
        match = ACTIVE_EXPR_RE.search(path_expr)
        if match:
            return match.group(1)
    return None


def build_managed_rules(release_id, hostname):
    if not RELEASE_ID_RE.fullmatch(release_id):
        raise ValueError(f"Invalid release ID: {release_id}")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", hostname):
        raise ValueError(f"Invalid hostname: {hostname}")
    return [
        {
            "ref": PATCH_RULE_REF,
            "description": f"Stella Sora patch pointer ({release_id})",
            "expression": f'http.host eq "{hostname}" and starts_with(http.request.uri.path, "/patch/")',
            "action": "rewrite",
            "enabled": True,
            "action_parameters": {
                "uri": {
                    "path": {
                        "expression": f'concat("/releases/{release_id}", http.request.uri.path)',
                    }
                }
            },
        },
        {
            "ref": R2_PATCH_RULE_REF,
            "description": f"Stella Sora /r2/patch pointer ({release_id})",
            "expression": f'http.host eq "{hostname}" and starts_with(http.request.uri.path, "/r2/patch/")',
            "action": "rewrite",
            "enabled": True,
            "action_parameters": {
                "uri": {
                    "path": {
                        "expression": f'concat("/releases/{release_id}", substring(http.request.uri.path, 3))',
                    }
                }
            },
        },
    ]


def merge_rules(existing_rules, release_id, hostname):
    preserved = []
    for rule in existing_rules or []:
        if rule.get("ref") in MANAGED_RULE_REFS:
            continue
        cleaned = {k: v for k, v in rule.items() if k not in ("version", "last_updated")}
        preserved.append(cleaned)
    return preserved + build_managed_rules(release_id, hostname)


class CloudflareTransformClient:
    """Minimal Cloudflare Rulesets API client for http_request_transform entrypoint."""

    def __init__(self, zone_id, api_token, api_base="https://api.cloudflare.com/client/v4"):
        if not re.fullmatch(r"[0-9a-f]{32}", zone_id):
            raise ValueError("Expected a 32-char Cloudflare zone ID")
        if not api_token:
            raise ValueError("Missing Cloudflare API token")
        self.url = f"{api_base.rstrip('/')}/zones/{zone_id}/rulesets/phases/http_request_transform/entrypoint"
        self.api_token = api_token

    def _request(self, method, payload=None):
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.api_token}",
                "Content-Type": "application/json",
                "User-Agent": "stellasora-r2-sync/2.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            if method == "GET" and exc.code == 404:
                return None
            raise RuntimeError(f"Cloudflare API {method} failed (HTTP {exc.code}): {raw}") from exc
        if not body.get("success"):
            raise RuntimeError(f"Cloudflare API {method} returned errors: {body.get('errors')}")
        return body.get("result") or {}

    def get_rules(self):
        result = self._request("GET")
        if result is None:
            return []
        return result.get("rules") or []

    def switch_release(self, release_id, hostname, existing_rules):
        merged = merge_rules(existing_rules, release_id, hostname)
        result = self._request("PUT", {"rules": merged})
        active = extract_active_release(result.get("rules") or [], hostname)
        if active != release_id:
            raise RuntimeError(f"Transform Rule verification failed: expected {release_id}, got {active}")
        return result


def prepare(assets, root, tag):
    version = tag.removeprefix("patch-")
    if not valid_version(version) or json.loads((assets / "versions.json").read_bytes())["release_version"] != version:
        raise ValueError("Expected versions.json matching the selected patch tag")
    objects = {}

    def add(code, path, *, is_manifest, expected=None):
        data = path.read_bytes()
        md5 = hashlib.md5(data).hexdigest()
        if not data or (expected and expected != (md5, len(data))):
            raise ValueError(f"Size or MD5 mismatch: {path.name}")
        rel_key = f"patch/{code}/{path.name}"
        objects[rel_key] = PatchObject(
            rel_key=rel_key,
            path=path,
            md5=md5,
            size=len(data),
            content_type=MANIFEST_CONTENT_TYPE if is_manifest else BUNDLE_CONTENT_TYPE,
            cache_control=MANIFEST_CACHE_CONTROL if is_manifest else BUNDLE_CACHE_CONTROL,
        )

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
            add(code, folder / name, is_manifest=False, expected=(md5.lower(), int(size)))
        if not names:
            raise ValueError(f"Empty patch: {manifest.name}")
        add(code, manifest, is_manifest=True)
        print(f"Verified {platform}: {len(names)} bundles")
    return version, objects


def _list_objects(client, bucket, prefix):
    found = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            found[item["Key"]] = (item["ETag"].strip('"').lower(), int(item["Size"]))
    return found


def publish(
    s3_client,
    rules_client,
    version,
    objects,
    *,
    bucket=BUCKET,
    hostname=DEFAULT_HOSTNAME,
    release_id=None,
    skip_switch=False,
):
    existing_rules = rules_client.get_rules()
    active_id = extract_active_release(existing_rules, hostname)

    target_id = release_id or make_release_id(version)
    if not RELEASE_ID_RE.fullmatch(target_id):
        raise ValueError(f"Invalid target release ID: {target_id}")
    if target_id == active_id:
        raise ValueError(f"Target release ID collides with active release: {target_id}")

    # 1. Inspect existing release prefixes and clean up anything older than active_id
    #    (plus any aborted staging uploads) BEFORE uploading to keep peak storage <= 2x.
    all_release_objects = _list_objects(s3_client, bucket, RELEASES_PREFIX)
    active_by_content = {}
    obsolete_keys = []
    for key, (etag, size) in all_release_objects.items():
        rid = parse_release_id_from_key(key)
        if rid is None:
            continue
        if rid == active_id:
            active_by_content.setdefault((etag, size), key)
        elif rid != target_id:
            obsolete_keys.append(key)

    if obsolete_keys:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda k: s3_client.delete_object(Bucket=bucket, Key=k), obsolete_keys))
        print(f"Cleaned {len(obsolete_keys)} obsolete objects before upload (kept active={active_id})")

    # 2. Populate isolated immutable prefix releases/<target_id>/patch/...
    target_prefix = f"{RELEASES_PREFIX}{target_id}/"
    expected_remote = {target_prefix + rel_key: obj for rel_key, obj in objects.items()}

    def put_one(dest_key):
        obj = expected_remote[dest_key]
        src_key = active_by_content.get((obj.md5, obj.size))
        if src_key and hasattr(s3_client, "copy_object"):
            try:
                copied = s3_client.copy_object(
                    Bucket=bucket,
                    Key=dest_key,
                    CopySource={"Bucket": bucket, "Key": src_key},
                    MetadataDirective="REPLACE",
                    ContentType=obj.content_type,
                    CacheControl=obj.cache_control,
                )
                etag = copied.get("CopyObjectResult", {}).get("ETag", "").strip('"').lower()
                if etag == obj.md5:
                    return "copied"
            except Exception as exc:
                print(f"Server-side copy failed for {obj.rel_key}, falling back to upload: {exc}")

        with obj.path.open("rb") as stream:
            result = s3_client.put_object(
                Bucket=bucket,
                Key=dest_key,
                Body=stream,
                ContentMD5=base64.b64encode(bytes.fromhex(obj.md5)).decode(),
                ContentType=obj.content_type,
                CacheControl=obj.cache_control,
            )
        if result["ETag"].strip('"').lower() != obj.md5:
            raise RuntimeError(f"R2 ETag mismatch: {obj.rel_key}")
        return "uploaded"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(put_one, expected_remote))
    copied_count = outcomes.count("copied")
    uploaded_count = outcomes.count("uploaded")
    print(f"Staged {target_id}: copied={copied_count}, uploaded={uploaded_count}")

    # 3. Full remote verification of every single staged object before touching live pointer.
    staged_remote = _list_objects(s3_client, bucket, target_prefix)
    if set(staged_remote.keys()) != set(expected_remote.keys()):
        missing = sorted(set(expected_remote.keys()) - set(staged_remote.keys()))
        extra = sorted(set(staged_remote.keys()) - set(expected_remote.keys()))
        raise RuntimeError(
            f"Remote verification failed for {target_id}: missing={len(missing)} extra={len(extra)}"
        )
    for dest_key, obj in expected_remote.items():
        remote_etag, remote_size = staged_remote[dest_key]
        if remote_etag != obj.md5 or remote_size != obj.size:
            raise RuntimeError(
                f"Remote checksum/size mismatch for {dest_key}: "
                f"expected=({obj.md5}, {obj.size}), got=({remote_etag}, {remote_size})"
            )
    print(f"Verified {len(staged_remote)} remote objects in {target_prefix}")

    # 4. Atomic switch via Cloudflare Transform Rule. Keep active_id intact for propagation & rollback.
    if skip_switch:
        print(f"SKIP_SWITCH enabled: staged {target_id} without updating Transform Rule (active={active_id})")
        return target_id

    rules_client.switch_release(target_id, hostname, existing_rules)
    print(f"Published {target_id} on {hostname} (retained previous active={active_id})")
    return target_id


def main():
    import boto3
    from botocore.config import Config

    account = os.environ["CLOUDFLARE_ACCOUNT_ID"].strip()
    if not re.fullmatch(r"[0-9a-f]{32}", account):
        raise ValueError("Expected a 32-char Cloudflare account ID")
    zone_id = os.environ["CF_ZONE_ID"].strip()
    ruleset_token = os.environ["CF_RULESET_TOKEN"].strip()
    hostname = os.environ.get("CF_PATCH_HOSTNAME", "").strip() or DEFAULT_HOSTNAME
    bucket = os.environ.get("R2_BUCKET", "").strip() or BUCKET
    skip_switch = os.environ.get("SKIP_SWITCH", "").strip().lower() in ("1", "true", "yes")

    s3_client = boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(request_checksum_calculation="when_required", retries={"mode": "standard", "max_attempts": 5}),
    )
    rules_client = CloudflareTransformClient(zone_id, ruleset_token)
    with TemporaryDirectory() as tmp:
        version, objects = prepare(Path("dist"), Path(tmp), os.environ["RELEASE_TAG"])
        publish(
            s3_client,
            rules_client,
            version,
            objects,
            bucket=bucket,
            hostname=hostname,
            skip_switch=skip_switch,
        )


if __name__ == "__main__":
    main()
