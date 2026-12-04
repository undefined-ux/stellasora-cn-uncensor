#!/usr/bin/env python3
"""Secret & sensitive-file commit gate (complements Gitleaks + zero-dependency fallback).

Usage:
  python3 scripts/secret-scan.py --staged               # Check staged files + staged diff
  python3 scripts/secret-scan.py --staged --files-only  # Check forbidden staged filenames only
  python3 scripts/secret-scan.py --all                  # Check all tracked files + contents
  python3 scripts/secret-scan.py --all --files-only     # Check forbidden tracked filenames only
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

FORBIDDEN_BASENAMES = {
    ".env",
    ".dev.vars",
    ".netrc",
    ".npmrc",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
}

ALLOWED_ENV_TEMPLATES = {
    ".env.example",
    ".env.sample",
    ".env.template",
    ".dev.vars.example",
    ".dev.vars.sample",
}

FORBIDDEN_SUFFIXES = (
    ".keystore",
    ".jks",
    ".p12",
    ".pfx",
    ".pem",
    ".key",
)

IGNORED_CONTENT_PATHS = (
    re.compile(r"^proxy/builder/uv\.lock$"),
    re.compile(r"^scripts/secret-scan\.py$"),
)

# Public game client CDN index keys (not auth secrets)
ALLOWLIST_PATTERNS = (
    re.compile(r"Xf&FRcsYm48cJ2A@"),
    re.compile(r"owGYVDmfHrxi\^4pm"),
    re.compile(r"gitleaks:allow"),
)

# Narrow path-scoped allowlists (mirrors .gitleaks.toml)
PATH_ALLOWLIST_PATTERNS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        re.compile(r"^README\.md$"),
        re.compile(r"https://stellasora-cn-uncensor-router\.undefined-1\.workers\.dev"),
    ),
)

SECRET_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "github-token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    (
        "api-secret-key",
        re.compile(
            r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}|rk_live_[A-Za-z0-9]{20,})\b"
        ),
    ),
    (
        "jwt-token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "auth-header-literal",
        re.compile(r"(?i)\b(?:Bearer|Basic)\s+(?!\$|\{)[A-Za-z0-9._~+/-]{16,}={0,2}"),
    ),
    (
        "url-embedded-creds",
        re.compile(r"https?://[^/\s:@\"'$]+:[^/\s@\"'$]+@[^\s\"']+"),
    ),
    (
        "webhook-url",
        re.compile(
            r"https?://(?:discord(?:app)?\.com/api/webhooks/|api\.telegram\.org/bot|hooks\.slack\.com/)[^\s\"']+"
        ),
    ),
    (
        "cloudflare-account-id",
        re.compile(
            r"(?i)(?:account_id|cf_account_id|cloudflare_account_id)\s*[:=]\s*['\"]?([0-9a-f]{32})['\"]?"
        ),
    ),
    (
        "cloudflare-workers-dev-url",
        re.compile(r"https?://[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9-]*\.workers\.dev"),
    ),
    (
        "android-signing-password-literal",
        re.compile(r'(?i)\b(?:storePassword|keyPassword)\s*=\s*"([^"${}\s]{4,})"'),
    ),
    (
        "generic-secret-literal",
        re.compile(
            r"""(?i)\b(?:cloudflare_api_token|cf_r2_secret_access_key|cf_r2_access_key_id|aws_secret_access_key|android_apk_release_cert_base64|android_apk_release_cert_password|android_keystore_base64|android_keystore_password|android_key_password|api_secret|client_secret|access_token|private_key)\s*[:=]\s*['"](?!(?:\$\{|\$|YOUR_|REPLACE_|CHANGE_|EXAMPLE|DUMMY|TEST|PLACEHOLDER))([^\s'"]{12,})['"]"""
        ),
    ),
]


def redact(value: str) -> str:
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}...{value[-4:]}"


def run_git(args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def is_forbidden_path(rel_path: str) -> str | None:
    name = Path(rel_path).name
    lower = name.lower()
    if lower in ALLOWED_ENV_TEMPLATES:
        return None
    if lower in FORBIDDEN_BASENAMES:
        return f"forbidden secret filename ({name})"
    if lower.startswith(".env.") or lower.startswith(".dev.vars."):
        return f"forbidden environment secret file ({name})"
    for suffix in FORBIDDEN_SUFFIXES:
        if lower.endswith(suffix):
            return f"forbidden key/keystore file (*{suffix})"
    return None


def should_skip_content(rel_path: str) -> bool:
    return any(p.search(rel_path) for p in IGNORED_CONTENT_PATHS)


def scan_line(rel_path: str, lineno: int, line: str) -> list[tuple[str, str, int, str]]:
    if any(p.search(line) for p in ALLOWLIST_PATTERNS):
        return []
    if any(path_re.search(rel_path) and line_re.search(line) for path_re, line_re in PATH_ALLOWLIST_PATTERNS):
        return []
    hits: list[tuple[str, str, int, str]] = []
    for rule_id, pattern in SECRET_RULES:
        for match in pattern.finditer(line):
            secret = match.group(1) if match.lastindex else match.group(0)
            hits.append((rule_id, rel_path, lineno, redact(secret)))
    return hits


def get_staged_files() -> list[str]:
    out = run_git(["diff", "--cached", "--name-only", "--diff-filter=ACMR"])
    return [p for p in out.splitlines() if p.strip()]


def get_tracked_files() -> list[str]:
    out = run_git(["ls-files"])
    return [p for p in out.splitlines() if p.strip()]


def scan_staged_diff() -> list[tuple[str, str, int, str]]:
    diff = run_git(["diff", "--cached", "-U0", "--no-color", "--diff-filter=ACMR"])
    findings: list[tuple[str, str, int, str]] = []
    current_file = ""
    current_line = 0
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for raw in diff.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:]
            continue
        if raw.startswith("@@ "):
            m = hunk_re.match(raw)
            if m:
                current_line = int(m.group(1))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            if current_file and not should_skip_content(current_file):
                findings.extend(scan_line(current_file, current_line, raw[1:]))
            current_line += 1
    return findings


def scan_tracked_contents(files: list[str]) -> list[tuple[str, str, int, str]]:
    findings: list[tuple[str, str, int, str]] = []
    for rel_path in files:
        if should_skip_content(rel_path):
            continue
        p = Path(rel_path)
        if not p.is_file():
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            findings.extend(scan_line(rel_path, lineno, line))
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Secret & sensitive-file guard")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="Scan staged files and diff")
    mode.add_argument("--all", action="store_true", help="Scan all git-tracked files")
    parser.add_argument(
        "--files-only",
        action="store_true",
        help="Only validate filenames/extensions (e.g. alongside Gitleaks)",
    )
    args = parser.parse_args()

    files = get_staged_files() if args.staged else get_tracked_files()
    file_violations: list[tuple[str, str]] = []
    for rel_path in files:
        reason = is_forbidden_path(rel_path)
        if reason:
            file_violations.append((rel_path, reason))

    content_violations: list[tuple[str, str, int, str]] = []
    if not args.files_only:
        content_violations = (
            scan_staged_diff() if args.staged else scan_tracked_contents(files)
        )

    if not file_violations and not content_violations:
        return 0

    print("\n[secret-scan] BLOCKED: Potential secret or sensitive file detected!\n", file=sys.stderr)
    for rel_path, reason in file_violations:
        print(f"  - FILE   {rel_path}: {reason}", file=sys.stderr)
    for rule_id, rel_path, lineno, redacted in content_violations:
        print(f"  - SECRET [{rule_id}] {rel_path}:{lineno} ({redacted})", file=sys.stderr)

    print(
        "\nRemove the secret/file from the staging area, move credentials to environment/Secrets,\n"
        "or add an explicit `# gitleaks:allow` comment if this is a verified non-secret constant.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
