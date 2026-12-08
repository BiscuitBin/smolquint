# 0007: Coverage floor and offline wheel smoke test

## Status

Accepted

## Context

`just check` must verify both that tests cover the package (including subprocess invocations of the installed `smolquint` command) and that the built wheel and source distribution install and run cleanly outside the source tree. Both checks must run offline after `just initialize`, leave the worktree untouched, support Python 3.11 and 3.14 on Linux and macOS, and allow release workflows (ticket 11) to smoke-test the exact distribution files they publish.

## Decision

- **Coverage (`coverage.py`, pinned in `[dependency-groups].dev`):** Configured in `.coveragerc` with `branch = True`, `parallel = True`, `patch = subprocess`, `source_pkgs = smolquint`, `precision = 2`, and `fail_under = 95` as the single definition of the combined line-and-branch floor. `just coverage` points `COVERAGE_FILE` at a fresh temporary directory outside the worktree and removes it on exit, while `.gitignore` also ignores `.coverage` and `.coverage.*` in case `coverage` is invoked directly or from a git hook. `just check` runs `coverage` in place of uncovered `py-test`, leaving `just py-test` for fast local iteration.
- **Sdist allowlist (`pyproject.toml`):** `[tool.hatch.build.targets.sdist]` uses `only-include` (`LICENSE`, `README.md`, `pyproject.toml`, `src/smolquint`, `tests`) so tickets, CI config, and scratch files are excluded by default even as new repository files are added.
- **Offline wheel smoke test (`scripts/wheel_smoke.py`):** By default builds the wheel and sdist offline into a fresh temporary directory so stale wheels cannot be picked up and nothing is written to the worktree. Also accepts `--dist-dir DIR` (requiring exactly one `.whl` and one `.tar.gz`) or `--wheel PATH [--sdist PATH]` so release workflows can test already-built artifacts. Validates sdist contents, installs the wheel alone (`--no-deps --no-index --offline`) into a clean temporary venv to confirm `import smolquint` loads no CLI dependencies and resolves inside the clean venv, then installs locked runtime dependencies via `UV_PROJECT_ENVIRONMENT=<venv> uv sync --frozen --offline --no-default-groups --no-install-project --inexact` and runs `python -I -m smolquint --version` and `smolquint --version` from an empty working directory outside the repository.
- **Cold-cache warming (`scripts/initialize.sh`):** After `uv sync --locked`, warms `UV_CACHE_DIR` with a temporary `uv build` and runtime-only `uv sync` (trying `--offline` first so warm runs do no network I/O), ensuring `just check` works offline even when `.venv` already existed against a cold cache.

## Consequences

- `just check` catches untested branches, broken wheels, eager CLI imports, leaked sdist files, and accidental source-tree imports without writing to the worktree or touching the network.
- `scripts/wheel_smoke.py` runs two isolated venv checks per `just check` (plus unit tests), adding a few seconds to the full gate.
- `uv sync --frozen --offline --no-default-groups --no-install-project --inexact` relies on `uv.lock` remaining committed and up to date with `pyproject.toml`, which `lock-check` enforces earlier in `just check`.
