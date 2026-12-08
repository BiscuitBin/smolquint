# Copyright 2026 Steven Cutting
"""Run gate recipes in order, stopping at the first failure or worktree change."""

import argparse
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorktreeSnapshot:
    """Content-addressed snapshot of a git worktree, its index, and HEAD."""

    head: tuple[str, str]
    index: bytes
    files: dict[str, tuple[str, ...]]


def _require_executable(name: str) -> str:
    """Resolve an executable path or exit with an error."""
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"check: executable not found: {name}"
        raise RuntimeError(msg)
    return resolved


def _run_git(git_bin: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run a git command and return raw byte output without invoking a shell."""
    return subprocess.run(
        [git_bin, *args],
        cwd=cwd,
        capture_output=True,
        check=False,
    )


def _repo_root(git_bin: str, cwd: Path) -> Path:
    """Return the top-level directory of the current git worktree."""
    result = _run_git(git_bin, cwd, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: not inside a git worktree: {detail}"
        raise RuntimeError(msg)
    return Path(os.fsdecode(result.stdout.rstrip(b"\r\n")))


def _snapshot_head(git_bin: str, repo_root: Path) -> tuple[str, str]:
    """Capture current HEAD commit hash and symbolic ref, handling unborn or detached HEAD."""
    commit = _run_git(git_bin, repo_root, "rev-parse", "--verify", "HEAD")
    commit_oid = (
        commit.stdout.decode("utf-8", errors="replace").strip()
        if commit.returncode == 0
        else "<unborn>"
    )
    symref = _run_git(git_bin, repo_root, "symbolic-ref", "-q", "HEAD")
    ref_name = (
        symref.stdout.decode("utf-8", errors="replace").strip()
        if symref.returncode == 0
        else "<detached>"
    )
    return (commit_oid, ref_name)


def _fingerprint_path(path: Path) -> tuple[str, ...]:
    """Return a content- and metadata-sensitive fingerprint for one worktree path."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ("missing",)

    mode = st.st_mode
    if stat.S_ISLNK(mode):
        return ("symlink", str(path.readlink()))
    if stat.S_ISDIR(mode):
        return ("dir",)
    if stat.S_ISREG(mode):
        with path.open("rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        return ("file", f"{stat.S_IMODE(mode):o}", digest)
    return ("other", f"{mode:o}")


def _snapshot_worktree(git_bin: str, repo_root: Path) -> WorktreeSnapshot:
    """Snapshot HEAD, the git index, and all tracked and non-ignored untracked files."""
    head = _snapshot_head(git_bin, repo_root)

    index_proc = _run_git(git_bin, repo_root, "ls-files", "-z", "--stage")
    if index_proc.returncode != 0:
        detail = index_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to read git index: {detail}"
        raise RuntimeError(msg)

    files_proc = _run_git(
        git_bin,
        repo_root,
        "ls-files",
        "-z",
        "--cached",
        "--others",
        "--exclude-standard",
    )
    if files_proc.returncode != 0:
        detail = files_proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"check: failed to list worktree files: {detail}"
        raise RuntimeError(msg)

    rel_paths = sorted({os.fsdecode(entry) for entry in files_proc.stdout.split(b"\x00") if entry})
    files = {rel: _fingerprint_path(repo_root / rel) for rel in rel_paths}
    return WorktreeSnapshot(head=head, index=index_proc.stdout, files=files)


def _diff_snapshots(before: WorktreeSnapshot, after: WorktreeSnapshot) -> list[str]:
    """Describe any differences between two worktree snapshots."""
    changes: list[str] = []
    if before.head != after.head:
        changes.append(f"HEAD changed: {before.head!r} -> {after.head!r}")
    if before.index != after.index:
        changes.append("git index changed")

    before_paths = set(before.files)
    after_paths = set(after.files)

    changes.extend(f"added: {path}" for path in sorted(after_paths - before_paths))
    changes.extend(f"removed: {path}" for path in sorted(before_paths - after_paths))
    changes.extend(
        f"modified: {path}"
        for path in sorted(before_paths & after_paths)
        if before.files[path] != after.files[path]
    )
    return changes


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run just gate recipes offline and fail if any step fails or mutates git.",
    )
    parser.add_argument(
        "--just",
        default="just",
        help="Path to the just executable to invoke for each step.",
    )
    parser.add_argument(
        "steps",
        nargs="+",
        help="Just recipes to execute in order.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run each requested just recipe offline and verify the worktree stays unchanged."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        git_bin = _require_executable("git")
        just_bin = _require_executable(args.just)
        repo_root = _repo_root(git_bin, Path.cwd())
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    sys.stdout.write(f"Python {platform.python_version()}\n")
    sys.stdout.flush()

    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    env["UV_OFFLINE"] = "1"

    baseline = _snapshot_worktree(git_bin, repo_root)

    for step in args.steps:
        sys.stdout.write(f"==> just {step}\n")
        sys.stdout.flush()

        proc = subprocess.run([just_bin, step], cwd=repo_root, env=env, check=False)
        after = _snapshot_worktree(git_bin, repo_root)
        changes = _diff_snapshots(baseline, after)

        if proc.returncode != 0:
            sys.stderr.write(f"check: step '{step}' failed with exit code {proc.returncode}\n")
            if changes:
                sys.stderr.write(f"check: step '{step}' also changed the worktree:\n")
                for line in changes:
                    sys.stderr.write(f"  {line}\n")
            return proc.returncode

        if changes:
            sys.stderr.write(f"check: step '{step}' changed the worktree:\n")
            for line in changes:
                sys.stderr.write(f"  {line}\n")
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
