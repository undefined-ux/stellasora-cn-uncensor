import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from sync_r2 import BLOBS, BUCKET, CURRENT, PLATFORMS, prepare, publish

VERSION = "202612150835"


class Bucket:
    def __init__(self):
        self.objects = {}
        self.fail = None
        self.events = []

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        assert Bucket == BUCKET and Prefix == BLOBS
        for key, data in self.objects.items():
            yield {"Contents": [{"Key": key, "Size": len(data),
                                 "ETag": '"' + hashlib.md5(data).hexdigest() + '"'}]}

    def put_object(self, Bucket, Key, Body, **kwargs):
        assert Bucket == BUCKET
        if Key == self.fail:
            raise RuntimeError("Upload failed")
        data = Body if isinstance(Body, bytes) else Body.read()
        self.objects[Key] = data
        self.events.append(Key)
        return {"ETag": '"' + hashlib.md5(data).hexdigest() + '"'}

    def delete_object(self, Bucket, Key):
        assert Bucket == BUCKET
        self.events.append("delete")
        del self.objects[Key]


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "dist"
        self.assets.mkdir()
        (self.assets / "versions.json").write_text(json.dumps({"release_version": VERSION}))
        for platform in PLATFORMS:
            self.archive(platform)

    def archive(self, platform, data=b"abc"):
        code = PLATFORMS[platform]
        name = f"ss_{code}.mani"
        md5 = hashlib.md5(b"abc").hexdigest()
        manifest = f"$RES_VER:{VERSION}\nicon.unity3d|{md5}|3|0|\n"
        path = self.assets / f"patch-{platform}.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for filename, body in [(name, manifest.encode()), ("icon.unity3d", data)]:
                entry = tarfile.TarInfo(f"patch/{code}/{filename}")
                entry.size = len(body)
                tar.addfile(entry, io.BytesIO(body))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        (self.assets / (path.name + ".sha256")).write_text(f"{digest}  {path.name}\n")

    def prepare(self):
        return prepare(self.assets, self.root, "patch-" + VERSION)

    def test_verify_publish_reuse_and_scoped_cleanup(self):
        index, blobs = self.prepare()
        self.assertEqual(len(index["files"]), 6)
        self.assertIn("and/ss_and.mani", index["files"])
        self.assertEqual(len(blobs), 2)
        bucket = Bucket()
        bucket.objects[BLOBS + "a" * 64] = b"stale"
        bucket.objects[BLOBS + "other"] = b"unrelated"
        publish(bucket, index, blobs)
        self.assertEqual(bucket.events[-2:], [CURRENT, "delete"])
        self.assertIn(BLOBS + "other", bucket.objects)
        self.assertEqual(json.loads(bucket.objects[CURRENT]), index)
        bucket.events.clear()
        publish(bucket, index, blobs)
        self.assertEqual(bucket.events, [CURRENT])

    def test_upload_failure_does_not_publish_or_delete(self):
        index, blobs = self.prepare()
        bucket = Bucket()
        bucket.fail = next(iter(blobs))
        bucket.objects[CURRENT] = b"previous"
        with self.assertRaises(RuntimeError):
            publish(bucket, index, blobs)
        self.assertEqual(bucket.objects[CURRENT], b"previous")
        self.assertNotIn("delete", bucket.events)

    def test_corrupt_archive(self):
        (self.assets / "patch-ios.tar.gz").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            self.prepare()

    def test_corrupt_bundle_with_valid_archive_checksum(self):
        self.archive("android", b"xyz")
        with self.assertRaisesRegex(ValueError, "MD5"):
            self.prepare()


if __name__ == "__main__":
    unittest.main()
