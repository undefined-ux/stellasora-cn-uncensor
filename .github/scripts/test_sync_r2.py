import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from sync_r2 import (
    BUCKET,
    BUNDLE_CACHE_CONTROL,
    CloudflareTransformClient,
    DEFAULT_HOSTNAME,
    MANIFEST_CACHE_CONTROL,
    PATCH_RULE_REF,
    PLATFORMS,
    R2_PATCH_RULE_REF,
    RELEASES_PREFIX,
    extract_active_release,
    merge_rules,
    prepare,
    publish,
)

VERSION_1 = "202612150835"
VERSION_2 = "202612231200"
RELEASE_1 = f"{VERSION_1}-111111111111"
RELEASE_2 = f"{VERSION_2}-222222222222"
STALE_RELEASE = "202612010000-000000000000"


class FakeBucket:
    def __init__(self):
        self.objects = {}
        self.metadata = {}
        self.fail_put_suffix = None
        self.fail_copy = False
        self.corrupt_list_key = None
        self.drop_list_key = None
        self.events = []

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        assert Bucket == BUCKET
        contents = []
        for key, data in sorted(self.objects.items()):
            if not key.startswith(Prefix):
                continue
            if key == self.drop_list_key:
                continue
            etag = "0" * 32 if key == self.corrupt_list_key else hashlib.md5(data).hexdigest()
            contents.append({"Key": key, "Size": len(data), "ETag": f'"{etag}"'})
        if contents:
            yield {"Contents": contents}

    def put_object(self, Bucket, Key, Body, **kwargs):
        assert Bucket == BUCKET
        if self.fail_put_suffix and Key.endswith(self.fail_put_suffix):
            raise RuntimeError("Upload failed")
        data = Body if isinstance(Body, bytes) else Body.read()
        self.objects[Key] = data
        self.metadata[Key] = {
            "ContentType": kwargs.get("ContentType"),
            "CacheControl": kwargs.get("CacheControl"),
        }
        self.events.append(("put", Key))
        return {"ETag": '"' + hashlib.md5(data).hexdigest() + '"'}

    def copy_object(self, Bucket, Key, CopySource, **kwargs):
        assert Bucket == BUCKET and CopySource["Bucket"] == BUCKET
        if self.fail_copy:
            raise RuntimeError("Copy failed")
        data = self.objects[CopySource["Key"]]
        self.objects[Key] = data
        self.metadata[Key] = {
            "ContentType": kwargs.get("ContentType"),
            "CacheControl": kwargs.get("CacheControl"),
        }
        self.events.append(("copy", Key))
        return {"CopyObjectResult": {"ETag": '"' + hashlib.md5(data).hexdigest() + '"'}}

    def delete_object(self, Bucket, Key):
        assert Bucket == BUCKET
        self.events.append(("delete", Key))
        del self.objects[Key]
        self.metadata.pop(Key, None)


class FakeRulesClient:
    def __init__(self, rules=None):
        self.rules = list(rules or [])
        self.switch_calls = []

    def get_rules(self):
        return list(self.rules)

    def switch_release(self, release_id, hostname, existing_rules):
        self.rules = merge_rules(existing_rules, release_id, hostname)
        self.switch_calls.append(release_id)
        return {"rules": self.rules}


class SyncTest(unittest.TestCase):
    def build_assets(self, version, bundle_data=b"abc", corrupt_bundle=None):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        assets = root / "dist"
        assets.mkdir()
        extract_dir = root / "extract"
        extract_dir.mkdir()
        (assets / "versions.json").write_text(json.dumps({"release_version": version}))
        for platform in PLATFORMS:
            code = PLATFORMS[platform]
            name = f"ss_{code}.mani"
            data = corrupt_bundle if platform == "android" and corrupt_bundle is not None else bundle_data
            md5 = hashlib.md5(bundle_data).hexdigest()
            manifest = f"$RES_VER:{version}\nicon.unity3d|{md5}|{len(bundle_data)}|0|\n"
            path = assets / f"patch-{platform}.tar.gz"
            with tarfile.open(path, "w:gz") as tar:
                for filename, body in [(name, manifest.encode()), ("icon.unity3d", data)]:
                    entry = tarfile.TarInfo(f"patch/{code}/{filename}")
                    entry.size = len(body)
                    tar.addfile(entry, io.BytesIO(body))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            (assets / (path.name + ".sha256")).write_text(f"{digest}  {path.name}\n")
        return root, assets

    def test_first_publish_sets_metadata_preserves_unrelated_rules_and_cleans_stale(self):
        root, assets = self.build_assets(VERSION_1)
        version, objects = prepare(assets, root / "extract", "patch-" + VERSION_1)
        self.assertEqual(version, VERSION_1)
        self.assertEqual(len(objects), 6)

        bucket = FakeBucket()
        bucket.objects[f"{RELEASES_PREFIX}{STALE_RELEASE}/patch/win/old.unity3d"] = b"stale"
        bucket.objects["stella-patch/v1/current.json"] = b"legacy"
        unrelated_rule = {
            "id": "u1",
            "ref": "custom_user_rule",
            "version": "3",
            "last_updated": "2026-12-01T00:00:00Z",
            "expression": 'http.host eq "other.genermanium.top"',
            "action": "rewrite",
            "enabled": True,
            "action_parameters": {"uri": {"path": {"value": "/ok"}}},
        }
        rules = FakeRulesClient([unrelated_rule])

        published = publish(bucket, rules, version, objects, release_id=RELEASE_1)
        self.assertEqual(published, RELEASE_1)
        self.assertEqual(rules.switch_calls, [RELEASE_1])
        self.assertEqual(extract_active_release(rules.rules, DEFAULT_HOSTNAME), RELEASE_1)

        # Preserved unrelated rule without read-only fields, plus our 2 managed rules.
        self.assertEqual([r["ref"] for r in rules.rules], ["custom_user_rule", PATCH_RULE_REF, R2_PATCH_RULE_REF])
        self.assertNotIn("version", rules.rules[0])
        self.assertNotIn("last_updated", rules.rules[0])

        # Stale release cleaned; legacy prefix outside releases/ untouched.
        self.assertNotIn(f"{RELEASES_PREFIX}{STALE_RELEASE}/patch/win/old.unity3d", bucket.objects)
        self.assertIn("stella-patch/v1/current.json", bucket.objects)

        # Metadata verified for both manifests and immutable bundles.
        mani_key = f"{RELEASES_PREFIX}{RELEASE_1}/patch/win/ss_win.mani"
        bundle_key = f"{RELEASES_PREFIX}{RELEASE_1}/patch/win/icon.unity3d"
        self.assertEqual(bucket.metadata[mani_key]["CacheControl"], MANIFEST_CACHE_CONTROL)
        self.assertEqual(bucket.metadata[bundle_key]["CacheControl"], BUNDLE_CACHE_CONTROL)

    def test_second_publish_reuses_unchanged_bundles_via_copy_and_retains_previous_active(self):
        root1, assets1 = self.build_assets(VERSION_1, b"same-bundle")
        v1, obj1 = prepare(assets1, root1 / "extract", "patch-" + VERSION_1)
        bucket = FakeBucket()
        rules = FakeRulesClient()
        publish(bucket, rules, v1, obj1, release_id=RELEASE_1)

        # Add an older leftover release that should be cleaned when v2 starts.
        bucket.objects[f"{RELEASES_PREFIX}{STALE_RELEASE}/patch/win/old.unity3d"] = b"old"
        bucket.events.clear()

        root2, assets2 = self.build_assets(VERSION_2, b"same-bundle")
        v2, obj2 = prepare(assets2, root2 / "extract", "patch-" + VERSION_2)
        publish(bucket, rules, v2, obj2, release_id=RELEASE_2)

        copied = [k for op, k in bucket.events if op == "copy"]
        uploaded = [k for op, k in bucket.events if op == "put"]
        deleted = [k for op, k in bucket.events if op == "delete"]

        # All 3 unchanged bundles copied server-side; only the 3 new manifests uploaded.
        self.assertEqual(len(copied), 3)
        self.assertEqual(len(uploaded), 3)
        self.assertEqual(deleted, [f"{RELEASES_PREFIX}{STALE_RELEASE}/patch/win/old.unity3d"])
        # Previous active RELEASE_1 is retained intact after switching to RELEASE_2.
        self.assertIn(f"{RELEASES_PREFIX}{RELEASE_1}/patch/win/icon.unity3d", bucket.objects)
        self.assertEqual(extract_active_release(rules.rules, DEFAULT_HOSTNAME), RELEASE_2)

    def test_upload_failure_never_switches_active_pointer(self):
        root1, assets1 = self.build_assets(VERSION_1)
        v1, obj1 = prepare(assets1, root1 / "extract", "patch-" + VERSION_1)
        bucket = FakeBucket()
        rules = FakeRulesClient()
        publish(bucket, rules, v1, obj1, release_id=RELEASE_1)

        root2, assets2 = self.build_assets(VERSION_2, b"new-content")
        v2, obj2 = prepare(assets2, root2 / "extract", "patch-" + VERSION_2)
        bucket.fail_put_suffix = "patch/ios/icon.unity3d"

        with self.assertRaises(RuntimeError):
            publish(bucket, rules, v2, obj2, release_id=RELEASE_2)
        self.assertEqual(extract_active_release(rules.rules, DEFAULT_HOSTNAME), RELEASE_1)
        self.assertEqual(rules.switch_calls, [RELEASE_1])
        self.assertIn(f"{RELEASES_PREFIX}{RELEASE_1}/patch/win/ss_win.mani", bucket.objects)

    def test_remote_verification_failure_aborts_before_switch(self):
        root, assets = self.build_assets(VERSION_1)
        v1, obj1 = prepare(assets, root / "extract", "patch-" + VERSION_1)
        bucket = FakeBucket()
        rules = FakeRulesClient()
        bucket.corrupt_list_key = f"{RELEASES_PREFIX}{RELEASE_1}/patch/and/icon.unity3d"

        with self.assertRaisesRegex(RuntimeError, "mismatch"):
            publish(bucket, rules, v1, obj1, release_id=RELEASE_1)
        self.assertEqual(rules.switch_calls, [])

    def test_skip_switch_stages_without_modifying_rules(self):
        root, assets = self.build_assets(VERSION_1)
        v1, obj1 = prepare(assets, root / "extract", "patch-" + VERSION_1)
        bucket = FakeBucket()
        rules = FakeRulesClient()

        publish(bucket, rules, v1, obj1, release_id=RELEASE_1, skip_switch=True)
        self.assertEqual(rules.switch_calls, [])
        self.assertIn(f"{RELEASES_PREFIX}{RELEASE_1}/patch/win/ss_win.mani", bucket.objects)

    def test_copy_failure_falls_back_to_put_and_missing_remote_aborts(self):
        root1, assets1 = self.build_assets(VERSION_1, b"same-bundle")
        v1, obj1 = prepare(assets1, root1 / "extract", "patch-" + VERSION_1)
        bucket = FakeBucket()
        rules = FakeRulesClient()
        publish(bucket, rules, v1, obj1, release_id=RELEASE_1)

        root2, assets2 = self.build_assets(VERSION_2, b"same-bundle")
        v2, obj2 = prepare(assets2, root2 / "extract", "patch-" + VERSION_2)
        bucket.fail_copy = True
        bucket.events.clear()
        publish(bucket, rules, v2, obj2, release_id=RELEASE_2)
        self.assertEqual(len([k for op, k in bucket.events if op == "put"]), 6)
        self.assertEqual(extract_active_release(rules.rules, DEFAULT_HOSTNAME), RELEASE_2)

        # Missing object during remote list verification must abort before switching.
        root3, assets3 = self.build_assets(VERSION_2, b"changed")
        v3, obj3 = prepare(assets3, root3 / "extract", "patch-" + VERSION_2)
        rel3 = f"{VERSION_2}-333333333333"
        bucket.drop_list_key = f"{RELEASES_PREFIX}{rel3}/patch/win/ss_win.mani"
        with self.assertRaisesRegex(RuntimeError, "missing=1"):
            publish(bucket, rules, v3, obj3, release_id=rel3)
        self.assertEqual(extract_active_release(rules.rules, DEFAULT_HOSTNAME), RELEASE_2)

    def test_corrupt_archive_and_bundle_rejected_by_prepare(self):
        root, assets = self.build_assets(VERSION_1)
        (assets / "patch-ios.tar.gz").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            prepare(assets, root / "extract", "patch-" + VERSION_1)

        root2, assets2 = self.build_assets(VERSION_1, b"abc", corrupt_bundle=b"xyz")
        with self.assertRaisesRegex(ValueError, "MD5"):
            prepare(assets2, root2 / "extract", "patch-" + VERSION_1)

    def test_cloudflare_transform_client_handles_404_and_put(self):
        client = CloudflareTransformClient("43494d843621b9646801942be23c5469", "tok-test")
        calls = []

        class FakeResp:
            def __init__(self, payload):
                self._data = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=30):
            calls.append((req.get_method(), req.full_url, req.data))
            if req.get_method() == "GET":
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"success":false}'))
            body = json.loads(req.data.decode("utf-8"))
            return FakeResp({"success": True, "result": {"rules": body["rules"]}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            existing = client.get_rules()
            self.assertEqual(existing, [])
            result = client.switch_release(RELEASE_1, DEFAULT_HOSTNAME, existing)
            self.assertEqual(extract_active_release(result["rules"], DEFAULT_HOSTNAME), RELEASE_1)

        self.assertEqual([c[0] for c in calls], ["GET", "PUT"])
        put_payload = json.loads(calls[1][2].decode("utf-8"))
        self.assertEqual(len(put_payload["rules"]), 2)
        self.assertIn(f'concat("/releases/{RELEASE_1}", http.request.uri.path)',
                      put_payload["rules"][0]["action_parameters"]["uri"]["path"]["expression"])
        self.assertIn(f'concat("/releases/{RELEASE_1}", substring(http.request.uri.path, 3))',
                      put_payload["rules"][1]["action_parameters"]["uri"]["path"]["expression"])


if __name__ == "__main__":
    unittest.main()
