set positional-arguments := true
set shell := ["sh", "-eu", "-c"]

# uv manages Python and the per-worktree .venv; uv.lock is the pin and
# pyproject.toml is the manifest. Every check runs offline through
# `uv run --frozen`, which never resolves or rewrites uv.lock.

default:
    @just --list

# ------------------------------------------------------------------ setup ---

# Prepare this worktree's environment. Never stages, commits, or pushes.
initialize:
    sh scripts/initialize.sh

# Sync this worktree's environment to uv.lock.
sync:
    uv sync --locked

# Re-resolve uv.lock from pyproject.toml.
lock:
    uv lock

# Verify uv.lock matches pyproject.toml without network access.
lock-check:
    uv lock --check --offline

# ----------------------------------------------------------------- format ---

# Apply automatic lint fixes and formatting.
format:
    uv run --frozen ruff check --fix-only .
    uv run --frozen ruff format .

# ------------------------------------------------------------------ check ---

# Run ruff lint and format checks without modifying files.
py-lint:
    uv run --frozen ruff check .
    uv run --frozen ruff format --check .

# Run mypy in strict mode.
py-typecheck:
    uv run --frozen mypy

# Run the test suite (uncovered, for quick local iteration).
py-test *args:
    uv run --frozen pytest ${1+"$@"}

# Run the test suite under coverage and enforce the floor in .coveragerc.
coverage:
    #!/bin/sh
    set -eu
    tmp_base=${TMPDIR:-/tmp}
    tmpdir=$(mktemp -d "${tmp_base%/}/smolquint-coverage.XXXXXX")
    trap 'rm -rf "$tmpdir"' EXIT
    export COVERAGE_FILE="$tmpdir/.coverage"
    uv run --frozen coverage run -m pytest
    uv run --frozen coverage combine --quiet
    uv run --frozen coverage report

# Build wheel and sdist into a fresh temp dir and smoke-test them offline,
# or pass `--dist-dir DIR` / `--wheel PATH [--sdist PATH]` for pre-built files.
wheel-smoke *args:
    uv run --frozen python scripts/wheel_smoke.py ${1+"$@"}

# Run the Allium specification gate offline.
spec-gate *paths:
    if [ "$#" -eq 0 ]; then UV_OFFLINE=1 uv run --frozen alliumpy gate docs/specs; else UV_OFFLINE=1 uv run --frozen alliumpy gate "$@"; fi

# Run every check offline, stopping at the first failure or worktree change.
check:
    UV_OFFLINE=1 uv run --frozen python scripts/check.py --just "{{just_executable()}}" \
        lock-check \
        py-lint \
        py-typecheck \
        coverage \
        wheel-smoke \
        spec-gate
