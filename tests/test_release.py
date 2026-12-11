# Copyright 2026 Steven Cutting
"""Tests for release verification rules and PyPI packaging metadata."""

import re
import sys
import tomllib
from pathlib import Path

import pytest

from git_helpers import isolated_git_env, run_git
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

REPO_ROOT = Path(__file__).resolve().parent.parent
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_release.py"

_MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


async def _git(cwd: Path, *args: str) -> str:
    return (await run_git(cwd, *args)).stdout.strip()


def _write_pyproject(repo: Path, version: str) -> None:
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "smolquint"\nversion = "{version}"\n',
        encoding="utf-8",
    )


async def _init_repo_with_origin(tmp_path: Path, *, version: str = "0.0.1") -> tuple[Path, Path]:
    """Create a bare origin remote and a local clone on `main` with `origin/main` fetched."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    await _git(origin, "init", "--bare")
    await _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    work = tmp_path / "work"
    work.mkdir()
    await _git(work, "init")
    await _git(work, "symbolic-ref", "HEAD", "refs/heads/main")
    await _git(work, "remote", "add", "origin", str(origin))

    _write_pyproject(work, version)
    await _git(work, "add", "pyproject.toml")
    await _git(work, "commit", "-m", f"chore: set version {version}")
    await _git(work, "push", "-u", "origin", "main")
    return work, origin


async def _run_verify(
    repo: Path,
    *args: str,
) -> ProcessResult:
    return await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(sys.executable, "-I", str(VERIFY_SCRIPT), "--repo-root", str(repo), *args),
            cwd=repo,
            env=isolated_git_env(),
        )
    )


@pytest.mark.anyio
async def test_annotated_tag_on_main_tip_passes(tmp_path: Path) -> None:
    """An annotated tag matching [project].version on `origin/main` passes."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    await _git(repo, "tag", "-a", "v0.0.1", "-m", "smolquint 0.0.1")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "0.0.1" in result.stdout


@pytest.mark.anyio
async def test_lightweight_tag_on_main_tip_passes(tmp_path: Path) -> None:
    """A lightweight tag matching [project].version on `origin/main` also passes."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    await _git(repo, "tag", "v0.0.1")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.anyio
async def test_tag_on_earlier_main_commit_passes(tmp_path: Path) -> None:
    """A tag on an ancestor commit of `origin/main` passes even after `main` advances."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    tagged_sha = await _git(repo, "rev-parse", "HEAD")
    await _git(repo, "tag", "-a", "v0.0.1", "-m", "smolquint 0.0.1")

    (repo / "README.md").write_text("# later commit on main\n", encoding="utf-8")
    await _git(repo, "add", "README.md")
    await _git(repo, "commit", "-m", "docs: later change on main")
    await _git(repo, "push", "origin", "main")

    await _git(repo, "checkout", "--detach", "v0.0.1")
    result = await _run_verify(repo, "--tag", "v0.0.1", "--commit", tagged_sha)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("version", ["0.1.0rc1", "0.1.0.post1", "1.2.3a0", "2.0.0b2"])
async def test_prerelease_and_postrelease_tags_pass(tmp_path: Path, version: str) -> None:
    """Canonical PEP 440 pre-release and post-release versions pass when tag matches."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version=version)
    tag = f"v{version}"
    await _git(repo, "tag", "-a", tag, "-m", f"smolquint {version}")

    result = await _run_verify(repo, "--tag", tag)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.anyio
async def test_dry_run_without_tag_passes_even_off_main(tmp_path: Path) -> None:
    """Manual/rehearsal runs without `--tag` validate pyproject.toml and succeed off main."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.0")
    await _git(repo, "checkout", "-b", "feature/rehearsal")
    (repo / "note.txt").write_text("unmerged work\n", encoding="utf-8")
    await _git(repo, "add", "note.txt")
    await _git(repo, "commit", "-m", "feat: unmerged commit")

    result = await _run_verify(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "0.0.0" in result.stdout


@pytest.mark.anyio
async def test_mismatched_tag_version_fails(tmp_path: Path) -> None:
    """Tag differing from pyproject.toml [project].version fails."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    await _git(repo, "tag", "-a", "v0.0.2", "-m", "wrong tag")

    result = await _run_verify(repo, "--tag", "v0.0.2")

    assert result.returncode != 0
    assert "v0.0.2" in result.stderr
    assert "0.0.1" in result.stderr


@pytest.mark.anyio
async def test_tag_without_v_prefix_fails(tmp_path: Path) -> None:
    """A tag missing the leading `v` prefix fails even when the numbers match."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    await _git(repo, "tag", "-a", "0.0.1", "-m", "missing v")

    result = await _run_verify(repo, "--tag", "0.0.1")

    assert result.returncode != 0
    assert "v0.0.1" in result.stderr


@pytest.mark.anyio
async def test_tagged_commit_on_unmerged_branch_fails(tmp_path: Path) -> None:
    """A matching version tag on a commit not merged into `origin/main` fails."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.0")
    await _git(repo, "checkout", "-b", "release/v0.0.1")
    _write_pyproject(repo, "0.0.1")
    await _git(repo, "add", "pyproject.toml")
    await _git(repo, "commit", "-m", "chore: bump version to 0.0.1")
    await _git(repo, "tag", "-a", "v0.0.1", "-m", "smolquint 0.0.1")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode != 0
    assert "origin/main" in result.stderr


@pytest.mark.anyio
async def test_tagged_commit_on_orphan_branch_fails(tmp_path: Path) -> None:
    """A matching version tag on an orphan commit with no shared history fails."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.0")
    await _git(repo, "checkout", "--orphan", "orphan-release")
    _write_pyproject(repo, "0.0.1")
    await _git(repo, "add", "pyproject.toml")
    await _git(repo, "commit", "-m", "orphan commit")
    await _git(repo, "tag", "-a", "v0.0.1", "-m", "smolquint 0.0.1")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode != 0
    assert "origin/main" in result.stderr


@pytest.mark.anyio
async def test_missing_tag_ref_fails(tmp_path: Path) -> None:
    """Passing a tag name that does not exist in git fails closed."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode != 0
    assert "refs/tags/v0.0.1" in result.stderr


@pytest.mark.anyio
async def test_tag_pointing_to_different_commit_than_head_fails(tmp_path: Path) -> None:
    """Tag pointing to a different commit than the checked-out commit fails."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    await _git(repo, "tag", "-a", "v0.0.1", "-m", "smolquint 0.0.1")

    (repo / "extra.txt").write_text("moved head\n", encoding="utf-8")
    await _git(repo, "add", "extra.txt")
    await _git(repo, "commit", "-m", "chore: extra commit")
    await _git(repo, "push", "origin", "main")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode != 0
    assert "not checked-out commit" in result.stderr


@pytest.mark.anyio
async def test_missing_main_ref_fails_closed(tmp_path: Path) -> None:
    """A repository missing `origin/main` fails closed instead of skipping ancestry."""
    repo = tmp_path / "no-origin"
    repo.mkdir()
    await _git(repo, "init")
    await _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _write_pyproject(repo, "0.0.1")
    await _git(repo, "add", "pyproject.toml")
    await _git(repo, "commit", "-m", "initial")
    await _git(repo, "tag", "-a", "v0.0.1", "-m", "smolquint 0.0.1")

    result = await _run_verify(repo, "--tag", "v0.0.1")

    assert result.returncode != 0
    assert "origin/main" in result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("bad_version", ["", "not-a-version", "0.0.1+local", "v0.0.1", "01.0.0"])
async def test_invalid_pyproject_version_fails(tmp_path: Path, bad_version: str) -> None:
    """Non-PEP-440 or local versions in pyproject.toml are rejected."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version=bad_version)

    result = await _run_verify(repo)

    assert result.returncode != 0
    assert "version" in result.stderr.lower()


@pytest.mark.anyio
async def test_dist_dir_exact_match_passes(tmp_path: Path) -> None:
    """`--dist-dir` passes when only the expected wheel and sdist for [project].version exist."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "smolquint-0.0.1-py3-none-any.whl").write_bytes(b"wheel")
    (dist_dir / "smolquint-0.0.1.tar.gz").write_bytes(b"sdist")

    result = await _run_verify(repo, "--dist-dir", str(dist_dir))

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    "files",
    [
        ["smolquint-0.0.2-py3-none-any.whl", "smolquint-0.0.1.tar.gz"],
        ["smolquint-0.0.1-py3-none-any.whl"],
        [
            "smolquint-0.0.1-py3-none-any.whl",
            "smolquint-0.0.1.tar.gz",
            "extra.txt",
        ],
    ],
)
async def test_dist_dir_mismatched_or_extra_files_fail(tmp_path: Path, files: list[str]) -> None:
    """`--dist-dir` fails on missing, misnamed, or extra distribution files."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    for name in files:
        (dist_dir / name).write_bytes(b"data")

    result = await _run_verify(repo, "--dist-dir", str(dist_dir))

    assert result.returncode != 0
    assert "dist" in result.stderr.lower()


@pytest.mark.anyio
async def test_dist_dir_subdirectory_fails(tmp_path: Path) -> None:
    """`--dist-dir` fails if a subdirectory is present alongside distributions."""
    repo, _origin = await _init_repo_with_origin(tmp_path, version="0.0.1")
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "smolquint-0.0.1-py3-none-any.whl").write_bytes(b"wheel")
    (dist_dir / "smolquint-0.0.1.tar.gz").write_bytes(b"sdist")
    (dist_dir / "nested").mkdir()

    result = await _run_verify(repo, "--dist-dir", str(dist_dir))

    assert result.returncode != 0
    assert "nested" in result.stderr


def test_readme_has_no_relative_links() -> None:
    """README.md is rendered on PyPI, so every Markdown link must use an absolute URL."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    in_fence = False
    relative_links: list[str] = []
    for line in readme.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in _MARKDOWN_LINK_RE.finditer(line):
            target = match.group(1)
            if not target.startswith(("https://", "http://", "mailto:", "#")):
                relative_links.append(target)

    assert relative_links == [], (
        f"README.md contains relative links that break on PyPI: {relative_links}"
    )


def test_changelog_exists_and_is_in_sdist_allowlist() -> None:
    """CHANGELOG.md exists and is listed in Hatch's sdist allowlist."""
    assert (REPO_ROOT / "CHANGELOG.md").is_file()
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    sdist_include = data["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"]
    assert "CHANGELOG.md" in sdist_include


@pytest.mark.anyio
async def test_git_helpers_ignore_host_gpg_signing_and_editor_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test Git helpers never invoke host gpg.program or an interactive editor."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    gpg_log = tmp_path / "gpg-calls.log"
    editor_log = tmp_path / "editor-calls.log"

    fake_gpg = tmp_path / "fake-gpg"
    fake_gpg.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{gpg_log}"\nexit 1\n',
        encoding="utf-8",
    )
    fake_gpg.chmod(0o755)

    fake_editor = tmp_path / "fake-editor"
    fake_editor.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{editor_log}"\nexit 1\n',
        encoding="utf-8",
    )
    fake_editor.chmod(0o755)

    hostile_gitconfig = fake_home / ".gitconfig"
    hostile_gitconfig.write_text(
        "[commit]\n"
        "    gpgsign = true\n"
        "[tag]\n"
        "    gpgsign = true\n"
        "[gpg]\n"
        f"    program = {fake_gpg}\n"
        "[core]\n"
        f"    editor = {fake_editor}\n"
        "    hooksPath = /nonexistent/hooks\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(hostile_gitconfig))
    monkeypatch.setenv("GIT_EDITOR", str(fake_editor))

    isolated = tmp_path / "isolated"
    isolated.mkdir()
    repo, _origin = await _init_repo_with_origin(isolated, version="0.0.1")
    await run_git(repo, "tag", "v0.0.1")
    await run_git(repo, "tag", "-a", "v0.0.2", "-m", "annotated")

    assert (await run_git(repo, "cat-file", "-t", "v0.0.1")).stdout.strip() == "commit"
    assert (await run_git(repo, "cat-file", "-t", "v0.0.2")).stdout.strip() == "tag"

    # An annotated tag without -m would open an editor; GIT_EDITOR=false fails immediately.
    no_msg = await run_git(repo, "tag", "-a", "v0.0.3", check_ok=False)
    assert no_msg.returncode != 0

    assert not gpg_log.exists(), f"gpg.program was invoked: {gpg_log.read_text(encoding='utf-8')}"
    assert not editor_log.exists(), (
        f"core.editor was invoked: {editor_log.read_text(encoding='utf-8')}"
    )
