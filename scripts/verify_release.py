# Copyright 2026 Steven Cutting
"""Verify release version, tag rules, `main` ancestry, and built distribution names."""

import argparse
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

# Canonical public PEP 440 version (no local `+...` versions, which PyPI rejects).
_PEP440_PUBLIC_VERSION_RE = re.compile(
    r"^(?:[1-9][0-9]*!)?"
    r"(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))*"
    r"(?:(?:a|b|rc)(0|[1-9][0-9]*))?"
    r"(?:\.post(0|[1-9][0-9]*))?"
    r"(?:\.dev(0|[1-9][0-9]*))?$"
)


class _VerifyError(Exception):
    """Raised when a release verification check fails."""


def _read_package_metadata(repo_root: Path) -> tuple[str, str]:
    """Read and validate `[project].name` and `[project].version` from pyproject.toml."""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        msg = f"pyproject.toml not found at {pyproject_path}"
        raise _VerifyError(msg)

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        msg = f"failed to parse {pyproject_path}: {exc}"
        raise _VerifyError(msg) from exc

    project = data.get("project")
    if not isinstance(project, dict):
        msg = "pyproject.toml is missing a [project] table"
        raise _VerifyError(msg)

    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not name:
        msg = "pyproject.toml [project].name must be a non-empty string"
        raise _VerifyError(msg)
    if not isinstance(version, str) or not _PEP440_PUBLIC_VERSION_RE.fullmatch(version):
        msg = f"pyproject.toml [project].version {version!r} is not a canonical PEP 440 version"
        raise _VerifyError(msg)

    return name, version


def _run_git(git_bin: str, repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [git_bin, *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )


def _rev_parse_commit(git_bin: str, repo_root: Path, ref: str, *, label: str) -> str:
    proc = _run_git(git_bin, repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        msg = f"{label} ({ref!r}) does not resolve to a commit"
        raise _VerifyError(msg)
    return sha


def _verify_tag_and_main(
    *,
    repo_root: Path,
    version: str,
    tag: str,
    commit_ref: str,
    main_ref: str,
) -> None:
    """Confirm `tag` equals `v<version>`, resolves to `commit_ref`, and is on `main_ref`."""
    expected_tag = f"v{version}"
    if tag != expected_tag:
        msg = (
            f"tag {tag!r} does not match pyproject.toml [project].version "
            f"{version!r} (expected {expected_tag!r})"
        )
        raise _VerifyError(msg)

    git_bin = shutil.which("git")
    if git_bin is None:
        msg = "executable not found: git"
        raise _VerifyError(msg)

    tag_ref = f"refs/tags/{tag}"
    tagged_sha = _rev_parse_commit(git_bin, repo_root, tag_ref, label=f"tag ref {tag_ref}")
    checked_out_sha = _rev_parse_commit(git_bin, repo_root, commit_ref, label="checked-out commit")
    if tagged_sha != checked_out_sha:
        msg = f"tag {tag!r} points to {tagged_sha}, not checked-out commit {checked_out_sha}"
        raise _VerifyError(msg)

    main_sha = _rev_parse_commit(
        git_bin,
        repo_root,
        main_ref,
        label=f"main ref {main_ref!r} (ensure full history is fetched)",
    )
    ancestry = _run_git(git_bin, repo_root, "merge-base", "--is-ancestor", tagged_sha, main_sha)
    if ancestry.returncode == 1:
        msg = f"tagged commit {tagged_sha} for {tag!r} is not on {main_ref!r} ({main_sha})"
        raise _VerifyError(msg)
    if ancestry.returncode != 0:
        detail = (ancestry.stderr or ancestry.stdout).strip()
        msg = f"git merge-base failed checking {tagged_sha} against {main_ref!r}: {detail}"
        raise _VerifyError(msg)


def _verify_dist_dir(dist_dir: Path, *, package_name: str, version: str) -> None:
    """Confirm `dist_dir` holds only the exact wheel and sdist for `version`."""
    if not dist_dir.is_dir():
        msg = f"dist directory does not exist: {dist_dir}"
        raise _VerifyError(msg)

    entries = sorted(dist_dir.iterdir(), key=lambda p: p.name)
    non_files = [entry.name for entry in entries if not entry.is_file()]
    if non_files:
        msg = f"dist directory contains non-file entries: {non_files}"
        raise _VerifyError(msg)

    normalized_name = re.sub(r"[-_.]+", "_", package_name).lower()
    expected = sorted(
        [
            f"{normalized_name}-{version}-py3-none-any.whl",
            f"{normalized_name}-{version}.tar.gz",
        ]
    )
    actual = [entry.name for entry in entries]
    if actual != expected:
        msg = f"dist directory files {actual} do not match expected {expected}"
        raise _VerifyError(msg)


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Verify pyproject.toml version, release tag/main ancestry rules, "
            "and optionally built distribution filenames."
        ),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root containing pyproject.toml (defaults to this repository).",
    )
    parser.add_argument(
        "--tag",
        help="Git tag name (for example v0.0.1) to check against [project].version and main.",
    )
    parser.add_argument(
        "--commit",
        default="HEAD",
        help="Checked-out commit ref or SHA that --tag must resolve to (default: HEAD).",
    )
    parser.add_argument(
        "--main-ref",
        default="origin/main",
        help="Git ref representing the main branch (default: origin/main).",
    )
    parser.add_argument(
        "--dist-dir",
        type=Path,
        help="Optional directory of built distributions to verify against [project].version.",
    )
    return parser.parse_args(list(argv))


def main(argv: Sequence[str] | None = None) -> int:
    """Run release verification checks and return an exit status."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo_root = args.repo_root.resolve()

    try:
        package_name, version = _read_package_metadata(repo_root)
        if args.tag is not None:
            _verify_tag_and_main(
                repo_root=repo_root,
                version=version,
                tag=args.tag,
                commit_ref=args.commit,
                main_ref=args.main_ref,
            )
        if args.dist_dir is not None:
            _verify_dist_dir(
                args.dist_dir.resolve(),
                package_name=package_name,
                version=version,
            )
    except _VerifyError as exc:
        sys.stderr.write(f"verify_release: {exc}\n")
        return 1

    if args.tag is not None:
        sys.stdout.write(
            f"verify_release: {package_name} {version} verified for tag {args.tag} "
            f"on {args.main_ref}\n"
        )
    elif args.dist_dir is not None:
        sys.stdout.write(
            f"verify_release: {package_name} {version} dist files verified in {args.dist_dir}\n"
        )
    else:
        sys.stdout.write(
            f"verify_release: {package_name} {version} metadata valid (no tag; dry-run mode)\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
