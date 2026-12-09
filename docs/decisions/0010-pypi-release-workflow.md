# 0010: PyPI release workflow, trusted publishing, and release guards

## Status

Accepted

## Context

`smolquint` must publish its wheel and source distribution to PyPI when a version tag (`v<version>`) is pushed on `main`, using PyPI Trusted Publishing (OIDC) with no stored credentials. A manual workflow run must exercise everything except publishing, a running release must never be cancelled by another, the full multi-platform CI gate must run first without duplicating CI configuration or changing pull-request checks, the exact smoke-tested files must be published without rebuilding, and the build job must avoid Actions cache poisoning.

## Decision

- **Reuse `.github/workflows/ci.yml` via `workflow_call`:** Adding `workflow_call:` to `ci.yml` lets `.github/workflows/release.yml` invoke the exact Linux (Python 3.11 and 3.14) and Apple Silicon macOS (Python 3.14) check matrix without duplicating workflow logic. Pull-request runs of `ci.yml` keep their existing concurrency group (`ci-CI-<ref>`, `cancel-in-progress: true`) and required `check` job name unchanged; when called from `release.yml` on tag pushes or manual dispatches, `github.event_name != 'pull_request'` gives the called workflow its own non-cancelling concurrency group.
- **Fast pre-check with stdlib-only `scripts/verify_release.py`:** The `verify` job checks out full history (`fetch-depth: 0`, `persist-credentials: false`) and runs `python3 -I scripts/verify_release.py` before launching the multi-platform matrix. On every run it validates `[project].version` as a canonical public PEP 440 version. On tag pushes it additionally enforces that the tag equals `v<version>`, resolves to the checked-out commit, and is an ancestor of `origin/main` (failing closed if `origin/main` is absent). The same script validates built distribution filenames in `build` (`--dist-dir`) and is unit-tested against temporary local git repositories.
- **Cache-free single build with shared toolchain pins:** `.github/actions/setup` gains optional `cache` and `initialize` inputs (both defaulting to `'true'` so CI and other callers stay unchanged). The `build` job calls `.github/actions/setup` with `cache: 'false'` and `initialize: 'false'`, keeping the pinned `uv` and `rust-just` versions in one place for Renovate while restoring and saving zero GitHub Actions caches. `build` runs `uv build` once into `$RUNNER_TEMP/dist`, checks exact filenames, syncs locked dependencies freshly from PyPI, smoke-tests those exact files with `just wheel-smoke --dist-dir`, prints their SHA-256 digests, and uploads them as the `dist` artifact.
- **Isolated `publish` job with `pypa/gh-action-pypi-publish`:** `publish` runs only when `success() && github.event_name == 'push' && github.ref_type == 'tag' && startsWith(github.ref, 'refs/tags/v')`, so manual runs and pull-request rehearsals skip the job completely and never enter or auto-create the `release` environment. Workflow-level permissions are `permissions: {}`; only `publish` receives `id-token: write` (and no `contents` permission). `publish` checks out no repository code and runs no shell steps: it downloads the `dist` artifact via `actions/download-artifact` (which verifies the upload digest by default) and uploads it with SHA-pinned `pypa/gh-action-pypi-publish` (which verifies metadata via `twine check`, prints file hashes, and uploads PEP 740 attestations).
- **Non-cancelling concurrency:** `release.yml` uses `group: release-${{ github.run_id }}` with `cancel-in-progress: false` so neither an in-progress release nor a queued release can be cancelled by another run.
- **PyPI presentation and sdist changelog:** All links in `README.md` are absolute GitHub URLs so they work on PyPI, and `CHANGELOG.md` is added to Hatch's sdist allowlist and `scripts/wheel_smoke.py`'s required sdist file list.

## Consequences

- Any future gate job added to `ci.yml` automatically gates releases as well, and `uv`/`rust-just` pins remain single-sourced in `.github/actions/setup/action.yml`.
- Publishing via `pypa/gh-action-pypi-publish` adds one SHA-pinned PyPA action (tracked by Renovate's `github-actions` manager) in exchange for built-in metadata verification, PEP 740 attestations, and zero shell or repository code in the privileged `publish` job. Unlike `uv publish --check-url`, it leaves `skip-existing` disabled by default; a partial upload to PyPI is recovered by bumping to a new version as documented in `docs/releasing.md`.
- The `build` job downloads `hatchling` and locked dependencies fresh on each release run instead of restoring Actions caches, adding a few seconds to release builds in exchange for eliminating cross-run cache poisoning.
- Revisit `pypa/gh-action-pypi-publish` vs `uv publish` only if `smolquint` later publishes platform-specific native wheels where multi-file partial-upload retries become common.
