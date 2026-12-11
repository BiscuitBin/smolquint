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

# Install the shared pre-commit hook and warm hook caches for offline checks.
install-hooks:
    uv run --frozen python scripts/install_hooks.py

# ----------------------------------------------------------------- format ---

# Apply automatic Python lint fixes and formatting (also run by fix).
format:
    uv run --frozen ruff check --fix-only .
    uv run --frozen ruff format .

# Apply all automatic repairs (Python, whitespace, line endings, and Markdown).
fix: format
    -uv run --frozen prek run --all-files --config .pre-commit-fix.yaml
    uv run --frozen prek run --all-files --config .pre-commit-fix.yaml

# ------------------------------------------------------------------ check ---

# Run ruff lint and format checks without modifying files.
py-lint:
    uv run --frozen ruff check .
    uv run --frozen ruff format --check .

# Run mypy in strict mode.
py-typecheck:
    uv run --frozen mypy

# Run all pre-commit hooks across the repository without modifying files.
lint:
    uv run --frozen prek run --all-files

# Run the test suite (uncovered, for quick local iteration).
# Accepts a leading backend name (`asyncio` or `trio`), `--backend <name>`,
# or `SMOLQUINT_ANYIO_BACKEND`, plus any pytest arguments.
py-test *args:
    #!/bin/sh
    set -eu
    if [ "$#" -gt 0 ] && { [ "$1" = "asyncio" ] || [ "$1" = "trio" ]; }; then
        backend=$1
        shift
        exec uv run --frozen pytest --backend "$backend" ${1+"$@"}
    fi
    exec uv run --frozen pytest ${1+"$@"}

# Run the structured-concurrency AST gate across src/ and tests/.
concurrency-gate *paths:
    if [ "$#" -eq 0 ]; then uv run --frozen python scripts/check_structured_concurrency.py; else uv run --frozen python scripts/check_structured_concurrency.py "$@"; fi

# Run the test suite under coverage and enforce the floor in .coveragerc.
# With no backend argument and SMOLQUINT_ANYIO_BACKEND unset, runs both
# asyncio and trio and enforces the 95% floor on each backend.
coverage backend="":
    #!/bin/sh
    set -eu
    selected="${1:-${SMOLQUINT_ANYIO_BACKEND:-}}"
    case "$selected" in
        "") backends="asyncio trio" ;;
        asyncio|trio) backends="$selected" ;;
        *)
            printf 'coverage: unsupported backend %s (expected asyncio or trio)\n' "$selected" >&2
            exit 2
            ;;
    esac
    tmp_base=${TMPDIR:-/tmp}
    tmpdir=$(mktemp -d "${tmp_base%/}/smolquint-coverage.XXXXXX")
    trap 'rm -rf "$tmpdir"' EXIT
    for backend in $backends; do
        printf '==> coverage (%s)\n' "$backend"
        mkdir -p "$tmpdir/$backend"
        export COVERAGE_FILE="$tmpdir/$backend/.coverage"
        uv run --frozen coverage run -m pytest --backend "$backend"
        uv run --frozen coverage combine --quiet
        uv run --frozen coverage report
    done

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
        concurrency-gate \
        lint \
        coverage \
        wheel-smoke \
        spec-gate

# ------------------------------------------------------------------ audit ---

# Check locked dependencies for known vulnerabilities via OSV.
# Requires network access, so it is intentionally excluded from `just check`.
audit *args:
    uv audit --locked ${1+"$@"}

# ------------------------------------------------------------------- live ---

# Download pinned Quint, Rust evaluator, JRE, and Apalache and run live passthrough, check, and verify smoke tests.
# Requires network access, so it is intentionally excluded from `just check`.
live *args:
    uv run --frozen python scripts/live_smoke.py ${1+"$@"}
