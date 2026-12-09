#!/bin/sh
set -eu

project_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$project_root"

git rev-parse --is-inside-work-tree >/dev/null

# Sync this worktree's own .venv to uv.lock without rewriting the lockfile.
unset VIRTUAL_ENV
uv sync --locked

# Warm UV_CACHE_DIR with the build backend and locked runtime dependencies so
# `just wheel-smoke` works offline from a cold cache, even if `.venv` already
# existed. Everything goes into a temporary directory outside the worktree.
tmp_base=${TMPDIR:-/tmp}
warm_dir=$(mktemp -d "${tmp_base%/}/smolquint-init.XXXXXX")
trap 'rm -rf "$warm_dir"' EXIT
uv build --offline --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null 2>&1 \
    || uv build --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null
UV_PROJECT_ENVIRONMENT="$warm_dir/venv" \
    uv sync --locked --offline --no-default-groups --no-install-project >/dev/null 2>&1 \
    || UV_PROJECT_ENVIRONMENT="$warm_dir/venv" \
        uv sync --locked --no-default-groups --no-install-project >/dev/null

# Install the worktree-safe commit hook and prepare hook caches for offline checks.
uv run --frozen python scripts/install_hooks.py

printf '\n%s\n' 'Ready. Next: just check.'
printf '%s\n' 'Nothing has been formatted, staged, committed, tagged, or pushed.'
