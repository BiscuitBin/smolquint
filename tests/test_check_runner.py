# Copyright 2026 Steven Cutting
"""Tests for scripts/check.py step orchestration and worktree mutation detection."""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check.py"
STEP_FAILURE_EXIT_CODE = 7


GIT_REPO_ENV_VARS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_SUPER_PREFIX",
    "GIT_WORK_TREE",
)


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment without repo-scoping Git hook variables."""
    env = os.environ.copy()
    for key in GIT_REPO_ENV_VARS:
        env.pop(key, None)
    if extra is not None:
        env.update(extra)
    return env


def _git_bin() -> str:
    git = shutil.which("git")
    assert git is not None, "git executable not found on PATH"
    return git


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = _clean_git_env(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    result = subprocess.run(
        [_git_bin(), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed:\n{result.stderr}"
    return result


def _init_repo(repo: Path) -> Path:
    """Create a minimal git repository with one commit and a .gitignore."""
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    (repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("alpha\n", encoding="utf-8")
    (repo / "link.txt").symlink_to("tracked.txt")
    _run_git(repo, "add", ".gitignore", "tracked.txt", "link.txt")
    _run_git(repo, "commit", "-m", "initial")
    return repo


def _make_fake_just(directory: Path, body: str) -> Path:
    """Write an executable Python script mimicking `just <step>`."""
    script = directory / "fake-just"
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(0o755)
    return script


def _run_check(
    repo: Path,
    fake_just: Path,
    *steps: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--just", str(fake_just), *steps],
        cwd=repo,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def test_runs_steps_in_order_with_uv_offline(tmp_path: Path) -> None:
    """All steps run in order with UV_OFFLINE=1 and no inherited VIRTUAL_ENV."""
    repo = _init_repo(tmp_path / "repo")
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
    env = _clean_git_env({"VIRTUAL_ENV": str(tmp_path / "other-venv")})

    result = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--just", str(fake_just), "step-one", "step-two"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "step-one:1:None",
        "step-two:1:None",
    ]


def test_stops_at_first_failing_step(tmp_path: Path) -> None:
    """A non-zero step halts immediately and later steps do not run."""
    repo = _init_repo(tmp_path / "repo")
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

    result = _run_check(repo, fake_just, "ok", "bad", "never")

    assert result.returncode == STEP_FAILURE_EXIT_CODE
    assert log_file.read_text(encoding="utf-8").splitlines() == ["ok", "bad"]


def test_passes_with_preexisting_uncommitted_and_untracked_changes(tmp_path: Path) -> None:
    """Pre-existing staged, unstaged, and untracked changes are allowed if untouched."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("staged-content\n", encoding="utf-8")
    _run_git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged-content\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    fake_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")

    result = _run_check(repo, fake_just, "noop")

    assert result.returncode == 0, result.stderr


def test_ignores_gitignored_files_written_by_step(tmp_path: Path) -> None:
    """Writing into gitignored cache directories does not fail the worktree check."""
    repo = _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
cache = Path(".cache")
cache.mkdir(exist_ok=True)
(cache / "tool.dat").write_text("cached\\n", encoding="utf-8")
""",
    )

    result = _run_check(repo, fake_just, "cache-writer")

    assert result.returncode == 0, result.stderr


def test_fails_when_step_creates_untracked_file_and_stops(tmp_path: Path) -> None:
    """A new non-ignored file fails the step and prevents subsequent steps from running."""
    repo = _init_repo(tmp_path / "repo")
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

    result = _run_check(repo, fake_just, "dirty", "never")

    assert result.returncode != 0
    assert "leftover.txt" in result.stderr
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dirty"]


def test_fails_when_step_modifies_already_modified_tracked_file(tmp_path: Path) -> None:
    """Content changes to an already-modified tracked file are detected."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("dirty-1\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("dirty-2\\n", encoding="utf-8")
""",
    )

    result = _run_check(repo, fake_just, "mutate-dirty-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


def test_fails_when_step_modifies_already_untracked_file(tmp_path: Path) -> None:
    """Content changes to an already-untracked file are detected."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "scratch.txt").write_text("draft-1\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("scratch.txt").write_text("draft-2\\n", encoding="utf-8")
""",
    )

    result = _run_check(repo, fake_just, "mutate-untracked")

    assert result.returncode != 0
    assert "scratch.txt" in result.stderr


def test_fails_when_step_deletes_tracked_file(tmp_path: Path) -> None:
    """Deleting a tracked file during a step is detected."""
    repo = _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").unlink()
""",
    )

    result = _run_check(repo, fake_just, "delete-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


def test_fails_when_step_deletes_untracked_file(tmp_path: Path) -> None:
    """Deleting an already-untracked file during a step is detected."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "scratch.txt").write_text("keep-me\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("scratch.txt").unlink()
""",
    )

    result = _run_check(repo, fake_just, "delete-untracked")

    assert result.returncode != 0
    assert "scratch.txt" in result.stderr


def test_fails_when_step_changes_file_mode(tmp_path: Path) -> None:
    """Changing file permission bits during a step is detected."""
    repo = _init_repo(tmp_path / "repo")
    initial_mode = stat.S_IMODE((repo / "tracked.txt").stat().st_mode)
    new_mode = initial_mode | stat.S_IXUSR
    fake_just = _make_fake_just(
        tmp_path,
        f"""
from pathlib import Path
Path("tracked.txt").chmod({new_mode:#o})
""",
    )

    result = _run_check(repo, fake_just, "chmod-tracked")

    assert result.returncode != 0
    assert "tracked.txt" in result.stderr


def test_fails_when_step_mutates_symlink_target(tmp_path: Path) -> None:
    """Changing a symlink target during a step is detected."""
    repo = _init_repo(tmp_path / "repo")
    fake_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
link = Path("link.txt")
link.unlink()
link.symlink_to(".gitignore")
""",
    )

    result = _run_check(repo, fake_just, "repoint-link")

    assert result.returncode != 0
    assert "link.txt" in result.stderr


def test_fails_when_step_stages_existing_modification(tmp_path: Path) -> None:
    """Mutating the Git index without changing worktree bytes is detected."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("edited\n", encoding="utf-8")
    fake_just = _make_fake_just(
        tmp_path,
        f"""
import subprocess
subprocess.run([{_git_bin()!r}, "add", "tracked.txt"], check=True)
""",
    )

    result = _run_check(repo, fake_just, "stage-change")

    assert result.returncode != 0
    assert "index" in result.stderr.lower()


def test_works_in_secondary_git_worktree(tmp_path: Path) -> None:
    """Snapshot checks operate cleanly inside a secondary git worktree."""
    primary = _init_repo(tmp_path / "primary")
    secondary = tmp_path / "secondary"
    _run_git(primary, "worktree", "add", "-b", "wt-branch", str(secondary))

    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    ok_result = _run_check(secondary, noop_just, "noop")
    assert ok_result.returncode == 0, ok_result.stderr

    dirty_just = _make_fake_just(
        tmp_path,
        """
from pathlib import Path
Path("tracked.txt").write_text("changed-in-wt\\n", encoding="utf-8")
""",
    )
    bad_result = _run_check(secondary, dirty_just, "dirty")
    assert bad_result.returncode != 0
    assert "tracked.txt" in bad_result.stderr


def test_ignores_inherited_git_hook_env_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Temporary repo tests stay isolated when GIT_DIR and GIT_INDEX_FILE are inherited."""
    monkeypatch.setenv("GIT_DIR", str(REPO_ROOT / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(REPO_ROOT / ".git" / "index"))
    monkeypatch.setenv("GIT_WORK_TREE", str(REPO_ROOT))

    repo = _init_repo(tmp_path / "isolated-repo")
    noop_just = _make_fake_just(tmp_path, "import sys; sys.exit(0)\n")
    result = _run_check(repo, noop_just, "noop")

    assert result.returncode == 0, result.stderr
