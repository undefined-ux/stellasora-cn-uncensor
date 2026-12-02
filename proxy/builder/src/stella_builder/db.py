"""SQLite route database (`routes.db`) bridging the build layer and the reverse proxy."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS routes (
    filename TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    family TEXT NOT NULL,
    layer TEXT NOT NULL,
    action TEXT NOT NULL,
    strategy TEXT NOT NULL,
    request_path TEXT NOT NULL,
    cn_request_path TEXT NOT NULL,
    proxy_target TEXT NOT NULL,
    cn_upstream_url TEXT NOT NULL,
    foreign_upstream_url TEXT NOT NULL,
    official_md5 TEXT NOT NULL,
    official_size INTEGER NOT NULL,
    official_crc TEXT NOT NULL,
    target_md5 TEXT NOT NULL,
    target_sha256 TEXT NOT NULL,
    target_size INTEGER NOT NULL,
    target_crc TEXT NOT NULL,
    recipe_json TEXT NOT NULL,
    exceptions_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_routes_request_path ON routes(request_path);
CREATE INDEX IF NOT EXISTS idx_routes_cn_request_path ON routes(cn_request_path);
CREATE INDEX IF NOT EXISTS idx_routes_action ON routes(action);
"""


def write_routes_db(
    db_path: Path,
    meta: dict[str, str],
    rows: list[dict[str, Any]],
) -> Path:
    """Atomically create/replace `routes.db` with metadata and all route entries."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_suffix(db_path.suffix + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [(str(k), str(v)) for k, v in meta.items()],
        )
        conn.executemany(
            """
            INSERT INTO routes (
                filename, platform, family, layer, action, strategy,
                request_path, cn_request_path, proxy_target,
                cn_upstream_url, foreign_upstream_url,
                official_md5, official_size, official_crc,
                target_md5, target_sha256, target_size, target_crc,
                recipe_json, exceptions_json
            ) VALUES (
                :filename, :platform, :family, :layer, :action, :strategy,
                :request_path, :cn_request_path, :proxy_target,
                :cn_upstream_url, :foreign_upstream_url,
                :official_md5, :official_size, :official_crc,
                :target_md5, :target_sha256, :target_size, :target_crc,
                :recipe_json, :exceptions_json
            )
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    tmp_path.replace(db_path)
    return db_path


def read_routes_db(db_path: Path) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Read back `(meta, rows)` from `routes.db`."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        rows = [dict(r) for r in conn.execute("SELECT * FROM routes ORDER BY filename")]
        return meta, rows
    finally:
        conn.close()


def lookup_route_by_path(db_path: Path, path: str) -> dict[str, Any] | None:
    """Lookup a route by logical `request_path` (`/res/<plat>/<file>`) or versioned `cn_request_path`."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM routes WHERE request_path = ? OR cn_request_path = ? LIMIT 1",
            (path, path),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def build_recipe_json(strategy: str, authorized_slices: list[Any]) -> str:
    if strategy == "patch_textures":
        return json.dumps(
            {"op": "patch_textures", "slices": [asdict(s) for s in authorized_slices]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return json.dumps({"op": strategy}, ensure_ascii=False, separators=(",", ":"))
