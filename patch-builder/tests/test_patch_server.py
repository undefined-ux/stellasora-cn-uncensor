import hashlib
import json
from pathlib import Path
import zlib

import pytest

from stella_builder import cli, patch_server, pipeline
from stella_builder.cdn import RegionSnapshot
from stella_builder.classifier import BundlePlan
from stella_builder.manifest import ResolvedAssetState, parse_manifest
from stella_builder.verifier import VerificationError


NAME = "icon-0.unity3d"


@pytest.fixture
def site(tmp_path, monkeypatch):
    class OfflineCDN:
        def __init__(self, cache_dir, merge_threads):
            self.cache_dir = cache_dir

        def fetch_snapshot(self, region, platform):
            data = (region + platform).encode()
            row = f"{NAME}|{hashlib.md5(data).hexdigest()}|{len(data)}|0|tag-{platform}"
            client = {"win": "2.0.0", "and": "2.1.0", "ios": "2.2.0"}[platform]
            manifest = parse_manifest(f"$CLIENT_VER:{client}\n{row}\n".encode())
            entry = manifest.entries[NAME]
            return RegionSnapshot(region, platform, {}, manifest, manifest,
                                  {NAME: ResolvedAssetState(NAME, "IR", entry, entry)})

        def fetch_latest_asset(self, snapshot, name):
            return (snapshot.region + snapshot.platform).encode()

    def plan(**kwargs):
        return BundlePlan(NAME, "icon", "IR", "reuse_foreign", "offline test"), {}

    monkeypatch.setattr(pipeline, "CdnClient", OfflineCDN)
    monkeypatch.setattr(pipeline, "analyze_bundle_pair", plan)
    monkeypatch.setattr(pipeline, "inspect_bundle_pptrs", lambda *args: None)
    for module in (pipeline, patch_server):
        monkeypatch.setattr(module, "compute_unity_bundle_crc32", zlib.crc32)
    monkeypatch.chdir(tmp_path)
    return tmp_path / "out/site"


def build(version=1, *args):
    return cli.main(["build", "--patch-version", str(version), *args])


def test_default_runs_all_platforms_and_verifies(site):
    assert build() == 0
    assert cli.main(["verify"]) == 0
    assert {p.name for p in site.iterdir()} == {"patch", "client_config.ini.example"}
    assert json.loads((site / "client_config.ini.example").read_text()) == {
        "PatchResServerUrl": "http://127.0.0.1:5123/patch"
    }
    assert {p.name for p in (site / "patch").iterdir()} == {"win", "and", "ios"}
    for code, client in [("win", "2.0.0"), ("and", "2.1.0"), ("ios", "2.2.0")]:
        folder = site / "patch" / code
        assert {p.name for p in folder.iterdir()} == {NAME, f"ss_{code}.mani"}
        raw = (folder / f"ss_{code}.mani").read_bytes()
        assert b"\r" not in raw
        manifest = parse_manifest(raw)
        assert manifest.res_ver == "1" and manifest.client_ver == client
        assert manifest.entries[NAME].extra == "tag-" + code
        assert (folder / NAME).read_bytes() == ("intl" + code).encode()


@pytest.mark.parametrize("platform, code", [("android", "and"), ("ios", "ios")])
def test_single_platform_and_preflight(site, monkeypatch, platform, code):
    assert build(3, "--platform", platform, "--mode", "patch-server", "--workers", "1") == 0
    assert {p.name for p in (site / "patch").iterdir()} == {code}
    assert cli.main(["verify", "--platform", platform]) == 0
    before = {p: p.read_bytes() for p in (site / "patch" / code).iterdir()}
    assert build(1, "--platform", "win") == 0
    assert before == {p: p.read_bytes() for p in (site / "patch" / code).iterdir()}
    monkeypatch.setattr(cli, "run_build_pipeline", lambda **kw: pytest.fail("started too early"))
    with pytest.raises(VerificationError, match=f"{code}: patch version"):
        build(3)


@pytest.mark.parametrize("mode", ["proxy", "proxy-delta", "full-pack"])
def test_removed_modes(mode):
    with pytest.raises(SystemExit):
        build(1, "--mode", mode)


@pytest.mark.parametrize("version", ["0", "1.2", "-1", str(2**63)])
def test_invalid_version(version):
    with pytest.raises(SystemExit):
        build(version)


@pytest.mark.parametrize("failed_platform", ["and", "ios"])
def test_failed_later_build_does_not_publish_earlier(site, monkeypatch, failed_platform):
    build()
    before = {p: p.read_bytes() for p in site.rglob("*") if p.is_file()}
    real_build = cli.run_build_pipeline

    def broken(**kwargs):
        real_build(**kwargs)
        if kwargs["platform"] == failed_platform:
            (kwargs["out_dir"] / NAME).write_bytes(b"bad")

    monkeypatch.setattr(cli, "run_build_pipeline", broken)
    with pytest.raises(VerificationError, match="MD5"):
        build(2)
    assert before == {p: p.read_bytes() for p in site.rglob("*") if p.is_file()}


@pytest.mark.parametrize("locked_platform", ["and", "ios"])
def test_rollback_on_locked_manifest(site, monkeypatch, locked_platform):
    build()
    before = {p: p.read_bytes() for p in site.rglob("*") if p.is_file()}
    replace = Path.replace

    def locked(source, dest):
        name = f"ss_{locked_platform}.mani"
        if source.name == name and dest == Path("out/site/patch") / locked_platform / name:
            raise PermissionError("locked")
        return replace(source, dest)

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(PermissionError):
        build(2)
    assert cli.main(["verify"]) == 0
    assert before == {p: p.read_bytes() for p in site.rglob("*") if p.is_file()}
    for code in ("win", "and", "ios"):
        assert parse_manifest((site / f"patch/{code}/ss_{code}.mani").read_bytes()).res_ver == "1"


def test_corruption_and_empty_snapshot(site):
    with pytest.raises(VerificationError, match="No changed"):
        build(1, "--only", "missing-*")
    build()
    (site / "patch/win" / NAME).write_bytes(b"broken")
    with pytest.raises(VerificationError, match="MD5"):
        cli.main(["verify"])


def test_verify_crc_and_confined_names(site):
    build(1, "--platform", "win")
    manifest = site / "patch/win/ss_win.mani"
    original = manifest.read_text(encoding="utf-8")
    crc = parse_manifest(original.encode()).entries[NAME].crc
    manifest.write_text(original.replace(f"|{crc}|", "|0|"), encoding="utf-8")
    with pytest.raises(VerificationError, match="CRC"):
        cli.main(["verify"])
    manifest.write_text(original.replace(NAME, "../" + NAME), encoding="utf-8")
    with pytest.raises(VerificationError, match="Invalid"):
        cli.main(["verify"])


def test_update_all_with_new_version(site):
    build(10)
    build(11)
    for code in ("win", "and", "ios"):
        snapshot = patch_server.verify_platform(site / "patch" / code, code)
        assert snapshot["version"] == 11
        assert snapshot["bundles"] == 1


def test_candidate_completed_before_callback_registration(site, monkeypatch):
    from concurrent.futures import Future
    from threading import Thread

    def immediate_submit(self, fn, *args, **kwargs):
        future = Future()
        future.set_result(fn(*args, **kwargs))
        return future

    monkeypatch.setattr(pipeline.ThreadPoolExecutor, "submit", immediate_submit)
    result = Future()

    def run():
        try:
            result.set_result(build(1, "--platform", "win"))
        except BaseException as exc:
            result.set_exception(exc)

    # Bound the wait even if callback registration starts deadlocking again.
    thread = Thread(target=run, daemon=True)
    thread.start()
    assert result.result(timeout=5) == 0
    thread.join(timeout=1)


def test_transient_stage_cleanup_error_preserves_original_failure(tmp_path, monkeypatch):
    cleanup = patch_server.TemporaryDirectory.cleanup
    calls = []

    def delayed_cleanup(tmp):
        calls.append(tmp.name)
        if len(calls) == 1:
            exc = OSError("directory not empty")
            exc.winerror = 145
            raise exc
        cleanup(tmp)

    monkeypatch.setattr(patch_server.TemporaryDirectory, "cleanup", delayed_cleanup)
    with pytest.raises(PermissionError, match="locked"):
        with patch_server._build_stage(tmp_path) as stage:
            raise PermissionError("locked")
    assert calls == [str(stage), str(stage)]
    assert not stage.exists()
