# AGENTS.md

Instructions for AI coding agents working in `stellasora-cn-uncensor`.

## Repository Architecture & Strict Module Isolation

This repository has **three strictly isolated subprojects** plus CI workflows and security gates. Keep dependencies, configs, and build outputs strictly within their respective directories:

1. **`client/`** — Standalone Kotlin Multiplatform (KMP) + Compose Multiplatform Gradle project (`:shared`, `:androidApp`, `:desktopApp`, Miuix KMP UI, JDK 25).
   - **`:shared`**: Shared KMP library (`androidLibrary` `minSdk = 32`, `compileSdk = 37` + `jvm("desktop")`) containing the local HTTP reverse proxy (`127.0.0.1:5123`), multi-platform (`and` / `win`) AES-128-CBC + Protobuf `/meta/{and,win}.html` & `.mani` rewriter (`CdnIndex.kt`, `ResourceRouter.kt`), streaming `BSDIFF40` + `SSPATCH1` delta patcher (`DeltaPatcher.kt`), lossless `client_config.ini` JSON helper (`GameClientConfigJson.kt`), and shared Miuix KMP UI (`ProxyApp.kt`).
   - **`:androidApp`**: Android application shell (`com.android.application`), multi-channel `client_config.ini` writer (Root / Shizuku AIDL / SAF / Direct I/O), `AssetBackedProxyRouteStore`, and foreground keep-alive service.
   - **`:desktopApp`**: Windows / Desktop JVM application (`Compose Desktop` + system tray + `sqlite-jdbc`), dual-source `FileBackedProxyRouteStore` (external directory priority → bundled resources → dynamic fallback), direct `WindowsGameConfigManager`, and `.msi` / portable packaging.
   - Do **not** couple client Gradle scripts to `proxy/` source files. Bundled diff assets (`routes.db` + `deltas/`) are injected at build/CI time under `client/androidApp/src/main/assets/proxy/` and `client/desktopApp/src/main/resources/proxy/win/` (both gitignored).
2. **`proxy/builder/`** — Python 3.11+ (`uv`) build, verification, and discovery CLI (`stella-builder`).
   - Handles CDN index/manifest parsing, `BSDIFF40` patch chain reconstruction, in-place texture patching, Live2D `/noncen/` → `/cen/` rewriting, Unity AssetBundle IEEE CRC32 recomputation, `SSPATCH1` delta packaging, 4-stage unknown-asset discovery (`discover`), GitHub Release packaging (`package-release`), and zero-CPU Worker static site export (`export-worker`).
3. **`proxy/cf-worker/`** — TypeScript Cloudflare Worker router (`wrangler` v4, Node.js 24 built-in test runner).
   - Designed for **zero runtime CPU (`< 1 ms`) and Cloudflare Workers Free Tier** (no AES/Protobuf/MD5/diff work in the Worker; serves pre-rendered full `.unity3d` bundles, rewritten manifests, and encrypted `/meta/*.html` from GitHub Release `worker-{platform}-latest` or optional R2 `PATCH_BUCKET`).

## Critical Architectural Invariants

- **SHA-256 Git Repository**: This repo uses `extensions.objectformat = sha256`.
  - All GitHub Actions workflows **must** use `actions/checkout@v6` (older checkout versions fail on SHA-256 repos).
  - Never assume 40-character SHA-1 commit hashes in scripts or regexes; commit SHAs are 64-character hex.
- **CF Worker Zero-CPU & Free Tier Constraints**:
  - Do **not** re-introduce AES crypto, Protobuf decoding, MD5 hashing, or binary diff synthesis into `proxy/cf-worker/src/index.ts`. All heavy work belongs in `proxy/builder/` (`export-worker`).
  - Keep `proxy/cf-worker/wrangler.toml` portable for the **Deploy to Cloudflare** button (no hardcoded `account_id`, no mandatory R2 binding, keep `[limits]` commented for Free Plan compatibility).
  - Preserve multi-layer rate limiters (`[[ratelimits]]`: `period` must be `10` or `60`) and isolate circuit breakers (`WINDOW_MAX_ORIGIN_BYTES`, `MAX_CONCURRENT_ORIGIN_FETCHES`, `EMERGENCY_BYPASS`).
  - Do not hardcode personal `*.workers.dev` URLs anywhere in the repo.
- **Release Tag Separation**:
  - Patch releases use `patch-and-v<GAME_VER>-cn<CN_RES_VER>-intl<INTL_RES_VER>` (`--latest`, includes `release-meta.json`).
  - Versioned client releases use `app-v<APP_VER>-cn<CN_RES_VER>` (or `app-v<APP_VER>`).
  - Rolling full-diff client downloads use `app-latest` (`--prerelease --latest=false`, stable asset names for README Android/Windows download widgets).
  - Rolling CF Worker pre-rendered origin uses `worker-and-latest` (`--prerelease --latest=false` so it never hijacks the Latest release badge; its `worker-manifest.json` also drives README dynamic version widgets).
- **Android Build & Signing**:
  - Release signing credentials come exclusively from environment variables (`ANDROID_APK_RELEASE_CERT_PATH`, `ANDROID_APK_RELEASE_CERT_ALIAS`, `ANDROID_APK_RELEASE_CERT_PASSWORD`; CI decodes `ANDROID_APK_RELEASE_CERT_BASE64` into the path). Never commit keystores or literal passwords.
  - Keep `androidResources.noCompress += listOf("unity3d", "db", "sspatch")` intact.

## Security & Secret-Scanning Gate (Mandatory)

- **Never commit**:
  - API tokens, R2 S3 keys, GitHub PATs, private keys, or hardcoded Gradle signing passwords.
  - Personal Cloudflare `account_id` (32-hex) or personal `*.workers.dev` URLs.
  - Secret/binary files: `.env`, `.env.*` (except `.env.example`), `.dev.vars`, `*.keystore`, `*.jks`, `*.p12`, `*.pfx`, `*.pem`, `*.key`.
  - Game copyrighted binary assets (`.unity3d`, `routes.db`, `deltas/`, `outputs/`, `dist/`).
- **Shared rules**: `.gitleaks.toml` (shared by local hooks and `.github/workflows/secret-scan.yml`) + `scripts/secret-scan.py`.
- **Known non-secret constants**: The public game client CDN index AES-128 keys in `proxy/builder/src/stella_builder/cdn.py` and `client/shared/src/jvmCommonMain/kotlin/.../CdnIndex.kt` are explicitly allowlisted in `.gitleaks.toml` and `scripts/secret-scan.py`. Do not broaden allowlists globally.
- **Local hook**: `.githooks/pre-commit` is enabled via `git config core.hooksPath .githooks`. Never bypass it with `--no-verify`.

## Build, Test & Verification Commands

Run the relevant suite(s) after editing any module:

### KMP Client — Android & Windows Desktop (`client/`)
```bash
cd client
./gradlew :shared:desktopTest :androidApp:testDebugUnitTest :desktopApp:test
./gradlew :androidApp:assembleRelease
./gradlew :desktopApp:createDistributable
```

### Python Builder (`proxy/builder/`)
```bash
cd proxy/builder
uv sync
uv run pytest -v
```

### Cloudflare Worker (`proxy/cf-worker/`)
```bash
cd proxy/cf-worker
npm test
npm run typecheck
```
*(Note: `test/router.test.mjs` runs via `node --test` directly without needing `npm install`; `npm run typecheck` requires `node_modules`.)*

### Secret & Config Gate (repo root)
```bash
python3 scripts/secret-scan.py --all
# If gitleaks is installed locally:
gitleaks dir . --config .gitleaks.toml --redact --verbose
```

## Editing Guidelines

- Pin third-party GitHub Actions versions consistently (e.g., `actions/checkout@v6`, `astral-sh/setup-uv@v10.4.1`, `actions/setup-node@v6`, `actions/setup-java@v5`).
- Keep unit tests offline and deterministic (mock CDN/R2/GitHub HTTP responses; never hit live game CDNs or GitHub API inside unit tests).
- When modifying CLI flags, Worker routes/vars, or CI workflows, keep `README.md`, `proxy/builder/README.md`, and `proxy/cf-worker/README.md` in sync.
