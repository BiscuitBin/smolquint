# 0001: Python and task toolchain

## Status

Accepted

## Context

`smolquint` is a pure-Python CLI distribution with no native extensions. Contributors and CI need reproducible, isolated per-worktree environments across Linux and macOS (including Apple Silicon), a single entry point for checks that runs offline without mutating the worktree, and standard Python linting, type checking, and testing.

## Decision

- **Environment and packaging:** `uv` manages Python interpreters, per-worktree `.venv` directories, and `uv.lock`. `hatchling` (exact-pinned in `[build-system]`) builds the `src/smolquint/` package.
- **Task runner and gate:** `just` (`Justfile`) is the single task interface. `just check` runs gate recipes offline (`UV_OFFLINE=1` and `uv run --frozen`) through `scripts/check.py`, which fails if any step exits non-zero or modifies the worktree or git index. `just initialize` prepares a worktree via POSIX `scripts/initialize.sh`.
- **Python tools and CLI framework:** `typer` provides the CLI; `ruff` handles linting and formatting; `mypy` runs in strict mode; `pytest` runs the test suite.

## Consequences

- Contributors only install `uv` and `just` globally; `just initialize` provisions everything else inside each worktree's `.venv`.
- Pure-Python tooling avoids heavier cross-ecosystem managers (such as conda or pixi) and keeps setup fast on Linux and macOS.
- Two worktrees never share a virtual environment, preventing cross-branch state leaks.
- Adding native extensions later would require revisiting `hatchling` as the build backend.
