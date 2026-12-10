#!/bin/sh
set -eu

project_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$project_root"

git rev-parse --is-inside-work-tree >/dev/null

# Sync this worktree's own .venv to uv.lock without rewriting the lockfile.
unset VIRTUAL_ENV
uv sync --locked

# Warm UV_CACHE_DIR with the build backend, locked runtime dependencies, and
# index metadata for offline `uvx --from <wheel>` and `fixtures/python-dev`
# checks so `just check` works offline from a cold cache, even if `.venv`
# already existed. Everything goes into a temporary directory outside the
# worktree.
tmp_base=${TMPDIR:-/tmp}
warm_dir=$(mktemp -d "${tmp_base%/}/smolquint-init.XXXXXX")
trap 'rm -rf "$warm_dir"' EXIT
uv build --offline --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null 2>&1 \
    || uv build --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null
UV_PROJECT_ENVIRONMENT="$warm_dir/venv" \
    uv sync --locked --offline --no-default-groups --no-install-project >/dev/null 2>&1 \
    || UV_PROJECT_ENVIRONMENT="$warm_dir/venv" \
        uv sync --locked --no-default-groups --no-install-project >/dev/null

base_python=$(
    .venv/bin/python -c '
import sys
from pathlib import Path

resolved = Path(sys.executable).resolve()
prefix = Path(sys.prefix).resolve()
if not resolved.is_relative_to(prefix):
    print(resolved)
else:
    candidate = (
        Path(sys.base_prefix)
        / "bin"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
    )
    if candidate.is_file():
        print(candidate)
    else:
        print(f"{sys.version_info.major}.{sys.version_info.minor}")
'
)

wheel_path=''
for candidate in "$warm_dir"/dist/*.whl; do
    if [ -f "$candidate" ]; then
        wheel_path=$candidate
        break
    fi
done

if [ -n "$wheel_path" ]; then
    uvx --quiet --offline --no-python-downloads --isolated --no-config \
        --python "$base_python" --from "$wheel_path" smolquint --version >/dev/null 2>&1 \
        || uvx --quiet --no-python-downloads --isolated --no-config \
            --python "$base_python" --from "$wheel_path" smolquint --version >/dev/null

    if [ -d "$project_root/fixtures/python-dev" ]; then
        cp -R "$project_root/fixtures/python-dev" "$warm_dir/python-dev"
        (
            cd "$warm_dir/python-dev"
            uv sync --quiet --offline --no-python-downloads --python "$base_python" \
                --find-links "$warm_dir/dist" >/dev/null 2>&1 \
                || uv sync --quiet --no-python-downloads --python "$base_python" \
                    --find-links "$warm_dir/dist" >/dev/null
        )
    fi
fi

# Install the worktree-safe commit hook and prepare hook caches for offline checks.
uv run --frozen python scripts/install_hooks.py

printf '\n%s\n' 'Ready. Next: just check.'
printf '%s\n' 'Nothing has been formatted, staged, committed, tagged, or pushed.'
