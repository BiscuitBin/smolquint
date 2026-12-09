# 0003: Dependency pinning policy

## Status

Accepted

## Context

`smolquint` is distributed as a Python package. Exact pins on runtime dependencies cause version conflicts when users install `smolquint` alongside other packages. Development and build tools are the opposite: unpinned tool versions cause lint, type, and build results to drift between contributors and over time.

## Decision

- **Runtime dependencies** (`dependencies` under `[project]` in `pyproject.toml`) use compatible ranges with a tested lower bound (currently `typer>=0.29.3,<0.30`, capped at the next minor while pre-1.0).
- **Development tools** (`dev` under `[dependency-groups]`) and the **build backend** (`requires` under `[build-system]`) use exact `==` pins.
- **`uv.lock`** is committed, generated only by `just lock` (`uv lock`), and never hand-edited. Every recipe runs via `uv run --frozen`, and `just lock-check` verifies `uv.lock` matches `pyproject.toml` offline.

## Consequences

- Every contributor runs the exact same versions of `ruff`, `mypy`, and `pytest`, keeping `just check` deterministic.
- Installers can resolve runtime dependencies within the declared range, though the lower bound is only exercised directly while `uv.lock` sits on it.
- `uv.lock` does not lock `[build-system]` transitive dependencies; only `hatchling` itself is exact-pinned there.
- Dependency updates are deliberate, reviewable diffs to `pyproject.toml` and `uv.lock`.
