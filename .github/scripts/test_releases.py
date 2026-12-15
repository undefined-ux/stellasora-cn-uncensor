"""Offline CI regression tests. Run python -m unittest discover -s .github/scripts."""

import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import check_updates
import patch_release
import plan_cnb_sync as sync
import publish_cnb as cnb
import publish_github as github


class PatchTests(unittest.TestCase):
    def select(self, tags, requested="", *, allow_empty=False):
        env = {"GH_REPO": "test/repo", "INPUT_RELEASE_TAG": requested}
        with patch.dict(os.environ, env), patch.object(patch_release, "output") as output:
            with patch.object(subprocess, "check_output", return_value=tags) as gh:
                patch_release.select_patch(allow_empty=allow_empty)
                args = gh.call_args.args[0]
                self.assertIn("--paginate", args)
                self.assertIn(".draft == false and .prerelease == false", args[-1])
        return output.call_args.kwargs

    def test_mixed_releases(self):
        versions = "ios-mitm\n202612150000\n202613150000\n202612010000\nios-mitm-beta"
        self.assertEqual(self.select(versions), {"release_tag": "202612150000", "latest_tag": "202612150000", "is_latest": "true"})
        self.assertEqual(self.select(versions, "202612010000"),
                         {"release_tag": "202612010000", "latest_tag": "202612150000", "is_latest": "false"})
        with self.assertRaises(ValueError):
            self.select(versions, "ios-mitm")

    def test_release_name_and_numeric_patch_version(self):
        with patch.dict(os.environ, INPUT_PATCH_VERSION="202612150000"), patch.object(patch_release, "output") as output:
            patch_release.validate()
        output.assert_called_once_with(patch_version="202612150000", release_tag="patch-202612150000")

    def test_patch_tags_sort_by_version_and_win_ties(self):
        tags = "patch-202612010000\n202612150000\nios-mitm\npatch-202613010000"
        self.assertEqual(self.select(tags)["release_tag"], "202612150000")
        tags += "\npatch-202612150000"
        self.assertEqual(self.select(tags)["release_tag"], "patch-202612150000")
        self.assertEqual(self.select(tags, "patch-202612010000")["is_latest"], "false")
        self.assertEqual(self.select(tags, "202612150000")["release_tag"], "202612150000")

    def test_release_description_uses_each_platforms_latest_versions(self):
        logs = [
            f"CN: base RES_VER=1, latest RES_VER={cn}\nINTL: base RES_VER=2, latest RES_VER={intl}"
            for cn, intl in [(101, 201), (102, 202), (103, 203)]
        ]
        env = {"PATCH_VERSION": "202612150000", "GITHUB_RUN_ID": "7",
               "GITHUB_SERVER_URL": "https://example.invalid", "GITHUB_REPOSITORY": "test/repo"}
        with patch.dict(os.environ, env), patch.object(Path, "read_text", side_effect=logs):
            with patch.object(Path, "write_text") as write:
                patch_release.metadata()
        payload, notes = (call.args[0] for call in write.call_args_list)
        self.assertEqual(json.loads(payload)["release_version"], "202612150000")
        self.assertIn("| Windows | `101` | `201` |", notes)
        self.assertIn("| Android | `102` | `202` |", notes)
        self.assertIn("| iOS | `103` | `203` |", notes)

    def test_explicit_legacy_rollback(self):
        self.assertEqual(self.select("latest\n202612150000", "latest"),
                         {"release_tag": "latest", "latest_tag": "202612150000", "is_latest": "false"})

    def test_first_build_only(self):
        self.assertEqual(self.select("ios-mitm", allow_empty=True)["release_tag"], "")
        with self.assertRaises(ValueError):
            self.select("ios-mitm")

    def test_any_cn_platform_triggers_without_intl(self):
        baseline = {"win": 10, "and": 20, "ios": 30}
        for changed in baseline:
            def fetch(region, code):
                self.assertEqual(region, "cn")
                return str(baseline[code] + int(code == changed))
            self.assertTrue(check_updates.ready(fetch, baseline))

    def test_no_cn_advance(self):
        versions = {"win": 10, "and": 20, "ios": 30}
        fetch = Mock(side_effect=["10", "19", "30"])
        self.assertFalse(check_updates.ready(fetch, versions))
        self.assertEqual([call.args[0] for call in fetch.call_args_list], ["cn"] * 3)

    def test_baseline_only_uses_cn(self):
        payload = {"release_version": "202612150000", "platforms": {
            name: {"cn": 23, "intl": 99} for name in patch_release.PLATFORMS
        }}
        with patch.object(Path, "read_text", return_value=json.dumps(payload)):
            versions = check_updates.baseline("202612150000")
            self.assertEqual(check_updates.baseline("patch-202612150000"), versions)
        self.assertEqual(versions, {"win": 23, "and": 23, "ios": 23})

    def test_corrupt_baseline_is_not_a_first_build(self):
        with patch.object(Path, "read_text", return_value='{"release_version":"other"}'):
            with self.assertRaises(ValueError):
                check_updates.baseline("202612150000")
        self.assertEqual(check_updates.baseline("")["win"], 0)


class ScheduleTests(unittest.TestCase):
    tag = "patch-202612151123"
    versions = {"release_version": "202612151123"}
    asset = {"name": "patch-windows.tar.gz", "size": 200}
    meta = {"tagName": tag, "assets": [asset]}

    def test_current_branch_and_release_skip_downloads(self):
        with patch.object(sync, "api", side_effect=[self.versions, {"assets": [self.asset]}]) as api:
            self.assertFalse(sync.branch_needed("base", "patch", self.tag, self.versions))
            self.assertFalse(sync.release_needed("base", self.meta))
        self.assertEqual(api.call_count, 2)

    def test_repair_only_stale_branch(self):
        with patch.object(sync, "api", side_effect=[None, None, {"assets": [self.asset]}]):
            self.assertTrue(sync.branch_needed("base", "patch", self.tag, self.versions))
            self.assertFalse(sync.release_needed("base", self.meta))

    def test_repair_missing_draft_or_partial_release_only(self):
        for remote in (None, {"draft": True}, {"assets": []}, {"assets": [dict(self.asset, size=2)]}):
            with patch.object(sync, "api", side_effect=[self.versions, remote]):
                self.assertFalse(sync.branch_needed("base", "patch", self.tag, self.versions))
                self.assertTrue(sync.release_needed("base", self.meta))

    def test_manual_rollback_expires_when_new_version_appears(self):
        marker = {"tag": "202601010000", "latest_tag": self.tag}
        old = {"release_version": marker["tag"]}
        with patch.object(sync, "api", side_effect=[old, marker, old, marker]):
            self.assertFalse(sync.branch_needed("base", "patch", self.tag, self.versions))
            self.assertTrue(sync.branch_needed("base", "patch", "patch-202612151130", self.versions))

    def test_manual_and_build_sync_still_run_unconditionally(self):
        for event in ("workflow_dispatch", "workflow_run"):
            with patch.dict(os.environ, GITHUB_EVENT_NAME=event), patch.object(sync, "output") as output:
                sync.plan()
                output.assert_called_once_with(branch="true", release="true")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.asset = Path(__file__)
        self.remote = {"name": self.asset.name, "size": self.asset.stat().st_size}
        env = patch.dict(os.environ, GH_REPO="test/repo", GITHUB_SHA="test", CNB_RELEASE_TARGET="master")
        env.start()
        self.addCleanup(env.stop)

    def test_github_republish_and_retry(self):
        for tags in ("", "tag\n"):
            state = {"isDraft": True, "assets": [dict(self.remote, state="uploaded")]}
            replies = [tags, "", '{"isDraft":true}', "", json.dumps(state), ""]
            with patch.object(github, "gh", side_effect=replies) as gh:
                github.publish("tag", "test", [self.asset], "false")
            calls = gh.call_args_list
            self.assertIn("--draft", calls[1].args)
            self.assertEqual(calls[3].args[1], "upload")
            self.assertIn("--draft=false", calls[-1].args)
            self.assertIn("--latest=false", calls[-1].args)

    def test_github_incomplete_upload_stays_draft(self):
        replies = ["tag", "", '{"isDraft":true}', "", '{"isDraft":true,"assets":[]}']
        with patch.object(github, "gh", side_effect=replies) as gh:
            with self.assertRaises(RuntimeError):
                github.publish("tag", "test", [self.asset], "true")
            self.assertFalse(any("--draft=false" in call.args for call in gh.call_args_list))

    def test_cnb_new_release(self):
        state = {"draft": True, "assets": [self.remote]}
        replies = [None, [], {"id": 42}, {"draft": True}, state, {}]
        with patch.object(cnb, "api", side_effect=replies) as api, patch.object(cnb, "upload") as upload:
            cnb.publish("base", {"tagName": "tag"}, [self.asset], "true")
        calls = api.call_args_list
        self.assertTrue(calls[2].args[2]["draft"])
        self.assertEqual(calls[2].args[2]["make_latest"], "false")
        upload.assert_called_once_with("base/42", self.asset)
        self.assertFalse(calls[-1].args[2]["draft"])
        self.assertEqual(calls[-1].args[2]["make_latest"], "true")

    def test_cnb_failed_upload_does_not_publish(self):
        replies = [{"id": 42, "draft": False}, {}, {"draft": True}]
        with patch.object(cnb, "api", side_effect=replies) as api:
            with patch.object(cnb, "upload", side_effect=RuntimeError("failed")):
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    cnb.publish("base", {"tagName": "tag"}, [self.asset], "true")
        self.assertTrue(api.call_args_list[1].args[2]["draft"])
        self.assertEqual(api.call_count, 3)

    def test_cnb_retry_hidden_draft_and_reject_wrong_size(self):
        state = {"draft": True, "assets": [dict(self.remote, size=0)]}
        replies = [None, [{"id": 42, "draft": True, "tag_name": "tag"}], {"draft": True}, state]
        with patch.object(cnb, "api", side_effect=replies) as api, patch.object(cnb, "upload"):
            with self.assertRaisesRegex(RuntimeError, "sizes"):
                cnb.publish("base", {"tagName": "tag"}, [self.asset], "false")
            self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))

    def test_curl_http_status_and_redaction(self):
        api_url = "https://api.cnb.cool/org/repo/-/releases/42/asset-upload-confirmation/private/a?ttl=0"
        log = io.StringIO()
        with patch.dict(os.environ, CNB_TOKEN="dummy"), patch("sys.stdout", log):
            with patch.object(subprocess, "run", return_value=Mock(returncode=22, stdout=b"private\n503 1.2")):
                with self.assertRaisesRegex(RuntimeError, "HTTP 503") as err:
                    cnb.api("POST", api_url)
        self.assertIn("HTTP 503", log.getvalue())
        self.assertNotIn("private", str(err.exception) + log.getvalue())
        self.assertNotIn("dummy", log.getvalue())

    def test_curl_missing_distinct_from_auth_error(self):
        results = [Mock(returncode=22, stdout=b"missing\n404 0.1"),
                   Mock(returncode=22, stdout=b"denied\n403 0.1")]
        with patch.dict(os.environ, CNB_TOKEN="dummy"), patch.object(subprocess, "run", side_effect=results):
            url = "https://api.cnb.cool/org/repo/-/releases/tags/latest"
            self.assertIsNone(cnb.api("GET", url, missing_ok=True))
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                cnb.api("GET", url, missing_ok=True)

    def test_curl_upload_confirms_only_after_success(self):
        endpoint = "https://api.cnb.cool/org/repo/-/releases/42"
        urls = {"upload_url": "https://storage.invalid/signed",
                "verify_url": endpoint + "/asset-upload-confirmation/token/a"}
        size = self.asset.stat().st_size
        for sent in (size, size - 1):
            with patch.object(cnb, "api", return_value=urls) as api, patch.object(subprocess, "Popen") as popen:
                proc = popen.return_value.__enter__.return_value
                proc.returncode = 0
                proc.stderr = []
                proc.stdout.read.return_value = f"200 {sent} 1.2"
                if sent == size:
                    cnb.upload(endpoint, self.asset)
                    self.assertEqual(api.call_args.args, ("POST", urls["verify_url"] + "?ttl=0"))
                else:
                    with self.assertRaises(RuntimeError):
                        cnb.upload(endpoint, self.asset)
                    self.assertEqual(api.call_count, 1)

    def test_cnb_error_omits_signed_url(self):
        urls = {"upload_url": "https://storage.invalid/?signature=secret",
                "verify_url": "https://api.cnb.cool/verify/secret"}
        log = io.StringIO()
        with patch.object(cnb, "api", return_value=urls), patch.object(subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 22
            proc.stderr = ["#### 54.5%", "error at https://storage.invalid/?signature=secret"]
            with patch("sys.stdout", log), self.assertRaises(RuntimeError) as error:
                cnb.upload("base", self.asset)
            self.assertNotIn("secret", str(error.exception) + log.getvalue())
            self.assertIn("54%", log.getvalue())
            self.assertNotIn("--header", popen.call_args.args[0])
