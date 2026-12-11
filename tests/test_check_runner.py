# Copyright 2026 Steven Cutting
"""Tests for scripts/check.py step orchestration and worktree mutation detection."""

import stat
import sys
from pathlib import Path

import pytest

from git_helpers import git_bin, isolated_git_env, run_git
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check.py"
STEP_FAILURE_EXIT_CODE = 7


def _prepare_repo_dir(repo: Path) -> None:
    """Create `repo` directory before running `git init`."""
    repo.mkdir(parents=True, exist_ok=True)


async def _init_repo(repo: Path) -> Path:
    """Create a minimal git repository with one commit and a .gitignore."""
    _prepare_repo_dir(repo)
    await run_git(repo, "init")
    (repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("alpha\n", encoding="utf-8")
    (repo / "link.txt").symlink_to("tracked.txt")
    await run_git(repo, "add", ".gitignore", "tracked.txt", "link.txt")
    await run_git(repo, "commit", "-m", "initial")
    return repo


def _make_fake_just(directory: Path, body: str) -> Path:
    """Write an executable Python script mimicking `just <step>`."""
    script = directory / "fake-just"
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(0o755)
    return script


async def _run_check(
    repo: Path,
    fake_just: Path,
    *steps: str,
    env: dict[str, str] | None = None,
) -> ProcessResult:
    return await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(sys.executable, str(CHECK_SCRIPT), "--just", str(fake_just), *steps),
            cwd=repo,
            env=isolated_git_env() if env is None else env,
        )
    )


@pytest.mark.anyio
async def test_runs_steps_in_order_with_uv_offline(tmp_path: Path) -> None:
    """All steps run in order with UV_OFFLINE=1 and no inherited VIRTUAL_ENV."""
    repo = await _init_repo(tmp_path / "repo")
    log_file = tmp_path / "steps.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import os, sys
from pathlib import Path
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{sys.argv[1]}}:{{os.environ.get('UV_OFFLINE')}}:{{os.environ.get('VIRTUAL_ENV')}}\\n")
""",
    )
    env = isolated_git_env({"VIRTUAL_ENV": str(tmp_path / "other-venv")})

    result = await _run_check(repo, fake_just, "step-one", "step-two", env=env)

    assert result.returncode == 0, result.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "step-one:1:None",
        "step-two:1:None",
    ]


@pytest.mark.anyio
async def test_stops_at_first_failing_step(tmp_path: Path) -> None:
    """A non-zero step halts immediately and later steps do not run."""
    repo = await _init_repo(tmp_path / "repo")
    log_file = tmp_path / "steps.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import sys
from pathlib import Path
step = sys.argv[1]
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(step + "\\n")
if step == "bad":
    sys.exit({STEP_FAILURE_EXIT_CODE})
""",
    )

    result = await _run_check(repo, fake_just, "ok", "bad", "never")

    assert result.returncode == STEP_FAILURE_EXIT_CODE
    assert log_file.read_text(encoding="utf-8").splitlines() == ["ok", "bad"]


@pytest.mark.anyio
async def test_passes_with_preexisting_uncommitted_and_untracked_changes(tmp_path: Path) -> None:
    """Pre-existing staged, unstaged, and untracked changes are allowed if untouched."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("staged-content\n", encoding="utf-8")
    await run_git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged-content\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    fake_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")

    result = await _run_check(repo, fake_just, "noop")

    assert result.returncode == 0, result.stderr


@pytest.mark.anyio
async def test_ignores_gitignored_files_written_by_step(tmp_path: Path) -> None:
    """Writing into gitignored cache directories does not fail the worktree check."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
cache = Path(".cache")
cache.mkdir(exist_ok=True)
(cache / "tool.dat").write_text("cached\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "cache-writer")

    assert result.returncode == 0, result.stderr


@pytest.mark.anyio
async def test_fails_when_step_creates_untracked_file_and_stops(tmp_path: Path) -> None:
    """A new non-ignored file fails the step and prevents subsequent steps from running."""
    repo = await _init_repo(tmp_path / "repo")
    log_file = tmp_path / "steps.log"
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import sys
from pathlib import Path
step = sys.argv[1]
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(step + "\\n")
if step == "dirty":
    Path("leftover.txt").write_text("oops\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "dirty", "never")

    assert result.returncode != 0
    assert "leftover.txt" in result.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dirty"]


@pytest.mark.anyio
async def test_fails_when_step_modifies_already_modified_tracked_file(tmp_path: Path) -> None:
    """Content changes to an already-modified tracked file are detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("dirty-1\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("dirty-2\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "mutate-dirty-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


@pytest.mark.anyio
async def test_fails_when_step_modifies_already_untracked_file(tmp_path: Path) -> None:
    """Content changes to an already-untracked file are detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "scratch.txt").write_text("draft-1\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("scratch.txt").write_text("draft-2\\n", encoding="utf-8")
""",
    )

    result = await _run_check(repo, fake_just, "mutate-untracked")

    assert result.returncode != 0
    assert "scratch.txt" in result.stderr


@pytest.mark.anyio
async def test_fails_when_step_deletes_tracked_file(tmp_path: Path) -> None:
    """Deleting a tracked file during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").unlink()
""",
    )

    result = await _run_check(repo, fake_just, "delete-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


@pytest.mark.anyio
async def test_fails_when_step_deletes_untracked_file(tmp_path: Path) -> None:
    """Deleting an already-untracked file during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "scratch.txt").write_text("keep-me\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("scratch.txt").unlink()
""",
    )

    result = await _run_check(repo, fake_just, "delete-untracked")

    assert result.returncode != 0
    assert "scratch.txt" in result.stderr


@pytest.mark.anyio
async def test_fails_when_step_changes_file_mode(tmp_path: Path) -> None:
    """Changing file permission bits during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    initial_mode = stat.S_IMODE((repo / "tracked.txt").stat().st_mode)
    new_mode = initial_mode | stat.S_IXUSR
    fake_just = _make_fake_just(
        tmp_path,
        f"""
from pathlib import Path
Path("tracked.txt").chmod({new_mode:#o})
""",
    )

    result = await _run_check(repo, fake_just, "chmod-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


@pytest.mark.anyio
async def test_fails_when_step_mutates_symlink_target(tmp_path: Path) -> None:
    """Changing a symlink target during a step is detected."""
    repo = await _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
link = Path("link.txt")
link.unlink()
link.symlink_to(".gitignore")
""",
    )

    result = await _run_check(repo, fake_just, "repoint-link")

    assert result.returncode != 0
    assert "link.txt" in result.stderr


@pytest.mark.anyio
async def test_fails_when_step_stages_existing_modification(tmp_path: Path) -> None:
    """Mutating the Git index without changing worktree bytes is detected."""
    repo = await _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("edited\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import subprocess
subprocess.run([{git_bin()!r}, "add", "tracked.txt"], stdin=subprocess.DEVNULL, check=True)
""",
    )

    result = await _run_check(repo, fake_just, "stage-change")

    assert result.returncode != 0
    assert "index" in result.stderr.lower()


@pytest.mark.anyio
async def test_works_in_secondary_git_worktree(tmp_path: Path) -> None:
    """Snapshot checks operate cleanly inside a secondary git worktree."""
    primary = await _init_repo(tmp_path / "primary")
    secondary = tmp_path / "secondary"
    await run_git(primary, "worktree", "add", "-b", "wt-branch", str(secondary))

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    ok_result = await _run_check(secondary, noop_just, "noop")
    assert ok_result.returncode == 0, ok_result.stderr

    dirty_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("changed-in-wt\\n", encoding="utf-8")
""",
    )
    bad_result = await _run_check(secondary, dirty_just, "dirty")
    assert bad_result.returncode != 0
    assert "tracked.txt" in bad_result.stderr


@pytest.mark.anyio
async def test_ignores_inherited_git_hook_env_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Temporary repo tests stay isolated when GIT_DIR and GIT_INDEX_FILE are inherited."""
    monkeypatch.setenv("GIT_DIR", str(REPO_ROOT / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(REPO_ROOT / ".git" / "index"))
    monkeypatch.setenv("GIT_WORK_TREE", str(REPO_ROOT))

    repo = await _init_repo(tmp_path / "isolated-repo")
    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    result = await _run_check(repo, noop_just, "noop")

    assert result.returncode == 0, result.stderr
