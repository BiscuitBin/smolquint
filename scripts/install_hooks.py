# Copyright 2026 Steven Cutting
"""Install worktree-safe prek commit hooks and warm hook caches for offline checks."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HOOK_COMMAND = "env -u VIRTUAL_ENV uv run --frozen --offline --no-sync prek"
LYCHEE_REPO_URL = "https://github.com/lycheeverse/lychee"
LYCHEE_VERSION_RE = re.compile(r"LYCHEE_VERSION=([0-9][0-9.]*)")
LYCHEE_REV_RE = re.compile(
    r"^\s*rev:\s*([0-9a-f]{40})\s*#\s*lychee-v([0-9][0-9.]*)\s*$",
)
DEFAULT_WARM_ATTEMPTS = 3
TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GH_TOKEN")


def _require_executable(name: str) -> str:
    """Resolve an executable on PATH or raise RuntimeError."""
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"install-hooks: executable not found: {name}"
        raise RuntimeError(msg)
    return resolved


def _resolve_prek() -> str:
    """Resolve prek from the current Python environment before falling back to PATH."""
    sibling = Path(sys.executable).parent / "prek"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return _require_executable("prek")


def _repo_root(git_bin: str, cwd: Path) -> Path:
    """Return the top-level directory of the current git worktree."""
    result = subprocess.run(
        [git_bin, "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"install-hooks: not inside a git worktree: {detail}"
        raise RuntimeError(msg)
    return Path(os.fsdecode(result.stdout.rstrip(b"\r\n")))


def _env_without_tokens() -> dict[str, str]:
    """Return a copy of the environment without GitHub tokens or foreign VIRTUAL_ENV."""
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    for key in TOKEN_ENV_VARS:
        env.pop(key, None)
    return env


def _run_checked(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    description: str,
) -> None:
    """Run a command and raise RuntimeError on a non-zero exit code."""
    proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    if proc.returncode != 0:
        msg = f"install-hooks: {description} failed with exit code {proc.returncode}"
        raise RuntimeError(msg)


def parse_lychee_pin(config_path: Path) -> tuple[str, str]:
    """Parse and validate the pinned lychee commit SHA and LYCHEE_VERSION argument."""
    text = config_path.read_text(encoding="utf-8")
    versions = sorted(set(LYCHEE_VERSION_RE.findall(text)))
    if len(versions) != 1:
        msg = (
            "install-hooks: expected exactly one LYCHEE_VERSION in "
            f"{config_path.name}, found: {versions!r}"
        )
        raise RuntimeError(msg)
    version = versions[0]

    lines = text.splitlines()
    found_rev: str | None = None
    found_tag: str | None = None
    for idx, line in enumerate(lines):
        if line.strip() == f"- repo: {LYCHEE_REPO_URL}":
            if idx + 1 >= len(lines):
                break
            match = LYCHEE_REV_RE.match(lines[idx + 1])
            if match is None:
                msg = (
                    "install-hooks: expected 40-hex rev with `# lychee-vX.Y.Z` comment "
                    f"after {LYCHEE_REPO_URL}, found: {lines[idx + 1]!r}"
                )
                raise RuntimeError(msg)
            found_rev, found_tag = match.group(1), match.group(2)
            break

    if found_rev is None or found_tag is None:
        msg = f"install-hooks: could not find {LYCHEE_REPO_URL} rev in {config_path.name}"
        raise RuntimeError(msg)

    if found_tag != version:
        msg = (
            f"install-hooks: lychee rev comment names lychee-v{found_tag} "
            f"but LYCHEE_VERSION is {version}; they must match"
        )
        raise RuntimeError(msg)

    return found_rev, version


def find_warmed_lychee_binary(cache_dir: Path, rev: str, version: str) -> Path | None:
    """Locate the pre-downloaded lychee binary inside prek's repo cache."""
    repos_dir = cache_dir / "repos"
    if not repos_dir.is_dir():
        return None

    for repo_dir in sorted(repos_dir.iterdir()):
        meta_path = repo_dir / ".prek-repo.json"
        if not meta_path.is_file():
            continue
        try:
            meta: object = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        if meta.get("repo") != LYCHEE_REPO_URL or meta.get("rev") != rev:
            continue
        candidate = repo_dir / ".cargo" / "bin" / f"lychee-{version}"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _prek_cache_dir(prek_bin: str, repo_root: Path) -> Path:
    """Query prek for its cache directory."""
    result = subprocess.run(
        [prek_bin, "cache", "dir"],
        cwd=repo_root,
        env=_env_without_tokens(),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"install-hooks: failed to locate prek cache dir: {detail}"
        raise RuntimeError(msg)
    return Path(os.fsdecode(result.stdout.rstrip(b"\r\n")))


def install_shared_hook(
    repo_root: Path,
    prek_bin: str,
    *,
    git_dir: Path | None = None,
) -> None:
    """Install the worktree-safe pre-commit hook into the shared repository metadata."""
    cmd = [
        prek_bin,
        "install",
        "--force",
        "--hook-type=pre-commit",
        "--hook-command",
        HOOK_COMMAND,
    ]
    if git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    else:
        cmd.extend(["--scope", "repo"])
    _run_checked(
        cmd,
        cwd=repo_root,
        env=_env_without_tokens(),
        description="prek install",
    )


def prepare_hook_envs(repo_root: Path, prek_bin: str) -> None:
    """Pre-build all hook environments for both check and fix configs without GitHub tokens."""
    env = _env_without_tokens()
    _run_checked(
        [prek_bin, "prepare-hooks"],
        cwd=repo_root,
        env=env,
        description="prek prepare-hooks (.pre-commit-config.yaml)",
    )
    fix_config = repo_root / ".pre-commit-fix.yaml"
    if fix_config.is_file():
        _run_checked(
            [prek_bin, "prepare-hooks", "--config", str(fix_config)],
            cwd=repo_root,
            env=env,
            description="prek prepare-hooks (.pre-commit-fix.yaml)",
        )


def warm_lychee(
    repo_root: Path,
    prek_bin: str,
    *,
    attempts: int = DEFAULT_WARM_ATTEMPTS,
) -> Path:
    """Ensure lychee's pre-commit wrapper has downloaded its pinned binary into prek's cache."""
    rev, version = parse_lychee_pin(repo_root / ".pre-commit-config.yaml")
    cache_dir = _prek_cache_dir(prek_bin, repo_root)

    existing = find_warmed_lychee_binary(cache_dir, rev, version)
    if existing is not None:
        sys.stdout.write(f"lychee {version} warmed: {existing}\n")
        return existing

    # Preserve GITHUB_TOKEN if present (e.g. CI runners) so cargo-binstall avoids
    # anonymous GitHub API rate limits when fetching the pinned release asset.
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    for attempt in range(1, attempts + 1):
        subprocess.run(
            [prek_bin, "run", "lychee", "--files", "README.md"],
            cwd=repo_root,
            env=env,
            check=False,
        )
        warmed = find_warmed_lychee_binary(cache_dir, rev, version)
        if warmed is not None:
            sys.stdout.write(f"lychee {version} warmed: {warmed}\n")
            return warmed
        sys.stderr.write(
            f"install-hooks: no lychee-{version} binary after attempt {attempt}/{attempts}\n",
        )

    msg = f"install-hooks: failed to warm lychee {version} after {attempts} attempts"
    raise RuntimeError(msg)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Install worktree-safe prek commit hooks and warm offline hook caches.",
    )
    parser.add_argument(
        "--skip-prepare",
        action="store_true",
        help="Install only the shared Git hook without preparing remote hook environments.",
    )
    parser.add_argument(
        "--git-dir",
        type=Path,
        default=None,
        help="Optional git directory to install a hook shim into instead of --scope repo.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run hook installation, environment preparation, and lychee cache warming."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        git_bin = _require_executable("git")
        prek_bin = _resolve_prek()
        repo_root = _repo_root(git_bin, Path.cwd())
        install_shared_hook(repo_root, prek_bin, git_dir=args.git_dir)
        if not args.skip_prepare:
            prepare_hook_envs(repo_root, prek_bin)
            warm_lychee(repo_root, prek_bin)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
