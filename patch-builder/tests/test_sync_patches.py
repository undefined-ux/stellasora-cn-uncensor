import importlib.util
from pathlib import Path
import threading

import pytest


@pytest.fixture
def sync_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "sync_patches.py"
    spec = importlib.util.spec_from_file_location("sync_patches", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("platforms", [[], ["--platforms", "ios"]])
def test_sync_builds_missing_ios_and_skips_current_platforms(tmp_path, monkeypatch, sync_module, platforms):
    for code, version in [("win", 10), ("and", 11)]:
        folder = tmp_path / "patch" / code
        folder.mkdir(parents=True)
        (folder / f"ss_{code}.mani").write_text(f"$RES_VER:{version}\n", encoding="utf-8")

    checked = []
    built = []
    verified = []

    class OfflineCDN:
        merger = None

        def __init__(self, cache_dir, merge_threads):
            pass

        def fetch_res_version(self, region, platform):
            checked.append((platform, region))
            versions = {"cn": {"win": "11", "and": "10", "ios": "12"},
                        "intl": {"win": "10", "and": "12", "ios": "13"}}
            return versions[region][platform]

    def build_site(out_dir, codes, version, build, *, parallelism):
        built.append((out_dir, codes, version))

    def verify_platform(folder, platform):
        verified.append((folder, platform))
        return {"platform": platform, "version": 12}

    monkeypatch.setattr(sync_module, "CdnClient", OfflineCDN)
    monkeypatch.setattr(sync_module, "build_site", build_site)
    monkeypatch.setattr(sync_module, "verify_platform", verify_platform)
    summary = tmp_path / "summary.txt"
    assert sync_module.main([
        "--out-dir", str(tmp_path), "--summary-file", str(summary), *platforms,
    ]) == 0
    assert checked == [(p, r) for p in (["ios"] if platforms else ["win", "and", "ios"]) for r in ("cn", "intl")]
    assert built == [(tmp_path, ("ios",), {"ios": 12})]
    assert verified == [(tmp_path / "patch" / "ios", "ios")]
    assert summary.read_text(encoding="utf-8") == "ios=12\n"


def test_failing_last_check_prevents_first_build(tmp_path, monkeypatch, sync_module):
    def version(self, region, platform):
        if (platform, region) == ("ios", "intl"):
            raise IOError("offline")
        return "12"

    monkeypatch.setattr(sync_module.CdnClient, "fetch_res_version", version)
    monkeypatch.setattr(sync_module, "build_site", lambda *a: pytest.fail("premature build"))
    with pytest.raises(IOError, match="offline"):
        sync_module.sync_patches(tmp_path, tmp_path)


@pytest.mark.parametrize("fail", [False, True])
def test_parallel_platforms_share_budget_and_publish_together(tmp_path, monkeypatch, sync_module, fail, capsys):
    from stella_builder import patch_server

    plan = tmp_path / "plan"
    plan.write_text("win 11 15 100\nand 12 16 200\nios 13 17 300\n")
    summary = tmp_path / "summary"
    barrier = threading.Barrier(3, timeout=5)
    budgets = {}
    clients = set()

    def build(platform, out_dir, version, workers, cdn, **kwargs):
        budgets[platform] = workers
        clients.add(cdn)
        cdn.stats.download(platform, 42, 1.0)
        (out_dir / f"ss_{platform}.mani").write_text(str(version))
        barrier.wait()
        if fail and platform == "and":
            raise RuntimeError("android failed")

    def verify(folder, platform):
        return {"platform": platform, "version": int((folder / f"ss_{platform}.mani").read_text())}

    monkeypatch.setattr(sync_module, "run_build_pipeline", build)
    monkeypatch.setattr(sync_module, "verify_platform", verify)
    monkeypatch.setattr(patch_server, "verify_platform", verify)
    if fail:
        with pytest.raises(RuntimeError, match="android failed"):
            sync_module.sync_patches(tmp_path, tmp_path, plan_file=plan, summary_file=summary)
        assert not list((tmp_path / "patch").rglob("*.mani"))
        assert not summary.exists()
    else:
        sync_module.sync_patches(tmp_path, tmp_path, plan_file=plan, summary_file=summary)
        assert summary.read_text() == "win=11, and=12, ios=13\n"
    assert sum(budgets.values()) == 4
    assert len(clients) == 1
    lines = capsys.readouterr().out.splitlines()
    for platform, size in (("win", 142), ("and", 242), ("ios", 342)):
        line = next(line for line in lines if line.startswith(f"[{platform}][metrics] pipeline="))
        assert f"download_bytes={size} " in line
        assert ("pipeline=failed" in line) == (fail and platform == "and")


def test_plan_rechecks_local_versions_without_network(tmp_path, monkeypatch, sync_module):
    plan = tmp_path / "plan"
    summary = tmp_path / "summary"
    summary.write_text("stale")
    folder = tmp_path / "patch" / "win"
    folder.mkdir(parents=True)
    (folder / "ss_win.mani").write_text("$RES_VER:11\n")
    monkeypatch.setattr(sync_module.CdnClient, "fetch_res_version", lambda *a: pytest.fail("duplicate check"))
    plan.write_text("win 12 11\n")
    assert sync_module.sync_patches(tmp_path, tmp_path, plan_file=plan, summary_file=summary) == []
    assert not summary.exists()
    plan.write_text("win 12 11\nios 13 14\n")
    assert sync_module.sync_patches(tmp_path, tmp_path, plan_file=plan, dry_run=True) == [
        {"platform": "ios", "version": 13, "dryRun": True}
    ]
