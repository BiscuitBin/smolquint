# 0017: Dual installation routes (`uvx`/`pipx` and Python dev dependency) and offline/live fixture testing

## Status

Accepted

## Context

`smolquint` must work equally well in non-Python repositories (where adding `pyproject.toml` or a project virtual environment solely for Quint is undesirable) and in Python repositories (where teams manage development CLIs alongside `ruff`, `mypy`, and `pytest` as dev dependencies). Both routes run the exact same `smolquint` CLI commands (`init`, `check`, `--version`, `version`) and share the per-user tool cache outside any project ([decision 0012](0012-smolquint-toml-config.md), [decision 0013](0013-per-user-tool-cache.md)).

Testing both installed routes offline in `just check` presents two constraints:

1. Out-of-process invocations (`uvx --offline --from <wheel> smolquint check` and `uv run --offline smolquint check`) cross a subprocess boundary where in-process pytest monkeypatching cannot replace `smolquint.cli._build_runtime`, yet production `smolquint` must not grow an environment-variable backdoor that bypasses SHA-256 verification or real tool execution ([decision 0014](0014-single-shipped-pin-set.md), [decision 0015](0015-process-and-download-seams.md)).
2. `uv sync --locked` warms `UV_CACHE_DIR` with locked wheel URLs, but does not populate the registry simple-index metadata that `uvx --offline --from <wheel>` and `uv sync --offline` (for the fixture Python project) need to resolve `smolquint`'s runtime dependencies offline.

## Decision

- **Two committed fixture projects:** Add `fixtures/non-python/` (no `pyproject.toml`, virtual environment, or `smolquint.toml`) and `fixtures/python-dev/` (minimal Python project declaring `smolquint` under `[dependency-groups].dev`, no `smolquint.toml`).
- **Exact local wheel pinning and environment isolation:** In temporary copies of `fixtures/python-dev/` (during `scripts/initialize.sh` warm-up, offline tests, and `scripts/live_smoke.py`), pin `[tool.uv.sources] smolquint = { path = "<wheel>" }` to the exact locally built wheel instead of `--find-links` so the registry cannot satisfy `smolquint` with another build, and verify the installed distribution's `direct_url.json` points at that wheel. Clear inherited `UV_PROJECT` and `UV_PROJECT_ENVIRONMENT` and pass the fixture's `--project` and environment explicitly so fixture operations cannot touch anything outside the temporary directory.
- **Offline fake-seam harness via temporary `sitecustomize.py` (`tests/test_install_routes.py`):** Keep `src/smolquint/` free of fake-mode environment variables. Offline tests build a fresh local wheel into a temporary directory and invoke both routes with poisoned proxies and `PYTHONPATH` pointing at a temporary test-only `sitecustomize.py`. That hook uses an explicit configured fake platform (independent of host OS/arch), fails closed with a clear diagnostic and non-zero exit before the CLI runs if any setup or import step fails, wires `smolquint.cli._build_runtime` inside the installed wheel/venv to `FakeDownloader` and `FakeProcessRunner`, and logs `smolquint.__file__`, download calls, and process calls so tests verify isolation, cache reuse (including sharing the per-user cache across routes), and failure attribution offline.
- **Cold-cache warming (`scripts/initialize.sh`):** Resolve the active interpreter through `uv run --frozen --no-sync python` (honouring `UV_PROJECT_ENVIRONMENT`), build a temporary wheel into `$warm_dir/dist`, and warm `UV_CACHE_DIR` for both `uvx --from <wheel>` and a wheel-pinned copy of `fixtures/python-dev` (trying `--offline` first so warm runs do zero network I/O), mirroring [decision 0007](0007-coverage-and-wheel-smoke.md).
- **Live verification (`scripts/live_smoke.py`):** Extend `just live` to build a local wheel outside the worktree and run real `init` and real pinned-Quint `check` (passing and failing specs) on copies of both `fixtures/non-python/` (through `uvx`) and `fixtures/python-dev/` (pinned to the exact wheel via `[tool.uv.sources]` and checked via `direct_url.json`).
- **Documentation and `pipx`:** Document both routes — including `uvx`, `pipx`, and Python dev dependency — with the same commands in `README.md`. Automated tests use `uvx` because `uv` is the repository's single pinned Python toolchain ([decision 0001](0001-toolchain.md)) and `pipx` executes the same `[project.scripts]` console entry point from the built wheel.

## Consequences

- `just check` verifies both installation routes against the locally built wheel completely offline while keeping `src/smolquint/` free of test-only runtime switches.
- `just live` catches real-world packaging or Quint-invocation regressions on both routes across Linux x86_64 and macOS arm64.
- `just initialize` performs two extra lightweight cache-warming steps (skipping network access when already warm), and `tests/test_install_routes.py` relies on `smolquint.cli._build_runtime` remaining the CLI runtime factory seam.
- Revisit adding a dedicated `pipx` CI leg only if `pipx`-specific packaging metadata or entrypoint issues arise in the wild.
