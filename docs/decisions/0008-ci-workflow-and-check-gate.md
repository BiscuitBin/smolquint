# 0008: CI workflow and required check gate

## Status

Accepted

## Context

Every pull request and every push to `main` must run the same offline `just check` gate contributors run locally across Linux (Python 3.11 floor and 3.14 default) and Apple Silicon macOS (Python 3.14). The check suite will grow (coverage, wheel smoke tests, `prek` hooks, and an Allium spec gate) without requiring workflow edits, and branch protection on `main` needs one stable required check name that survives matrix or job changes.

## Decision

- **Thin workflow over `just initialize` and `just check`:** `.github/workflows/ci.yml` delegates setup to a local composite action (`.github/actions/setup`), which installs pinned `uv` and `just`, selects the matrix Python via `astral-sh/setup-uv`'s `python-version` input (`UV_PYTHON`, overriding `.python-version`), restores and saves `prek`'s cache (`PREK_HOME=~/.cache/prek`), and runs `just initialize`. CI carries no check logic of its own and runs only `just check`.
- **Pinned `uv` and `just` for Renovate:** All GitHub Actions are pinned to 40-character commit SHAs with version comments. `uv` is pinned via `astral-sh/setup-uv`'s `version` input (tracked natively by Renovate's `github-actions` manager). `just` is installed via `uv tool install rust-just==<version>` rather than a third-party setup-just action so it reuses `uv`'s cache, avoids an extra action dependency, and exposes a PyPI pin Renovate can update with a regex manager.
- **Proactive `uv` and `prek` caching:** `setup-uv` caches `UV_CACHE_DIR` keyed by OS, arch, Python version, and `uv.lock`. `prek`'s cache is restored before `just initialize` and saved immediately after when populated and not an exact hit, keyed by OS, arch, Python version, hook config files, `pyproject.toml`, and `uv.lock`. Saving right after `just initialize` keeps hook environments warm even when `just check` fails, while skipping empty saves keeps runs clean until `prek` is configured.
- **Least privilege and no secrets:** The workflow uses `permissions: contents: read`, disables `persist-credentials` on checkout, and uses no repository secrets. The read-only `github.token` is passed only to `just initialize` so future GitHub release downloads (such as hooks or tools) avoid shared-runner anonymous rate limits.
- **Single `check` summary job:** One job named `check` (`needs: [gate]`, `if: always()`) runs a step guarded with `always()` that fails if `needs.*.result` contains `failure`, `cancelled`, or `skipped`. Branch protection requires `check` alone, and cannot pass silently if an upstream job fails, is cancelled, or is skipped.
- **Concurrency:** Pull requests share `ci-${{ github.workflow }}-${{ github.ref }}` with `cancel-in-progress: true`, so a newer push cancels the older run. Non-pull-request runs (including pushes to `main`) use `github.run_id` in the group name with `cancel-in-progress: false`, ensuring neither in-progress nor queued runs on `main` are ever cancelled.
- **No VMs:** CI runs on standard GitHub-hosted `ubuntu-latest` and `macos-latest` (Apple Silicon) runners and never starts a Quint or `smolmachines` VM.

## Consequences

- New checks added to `just check` and new setup steps added to `just initialize` run in CI with no workflow edits.
- Branch protection on `main` depends only on `check`, and future gate jobs only need to join `check`'s `needs` list.
- Renovate configuration (ticket 09) needs one custom PyPI regex manager for `rust-just==` in `.github/actions/setup/action.yml` alongside its native `github-actions` manager.
- Python 3.11 compatibility is verified on Linux while Apple Silicon, BSD tools, and bash 3.2 compatibility are verified on macOS 3.14; macOS 3.11 is not run to avoid doubling macOS runner minutes.
