# Copyright 2026 Steven Cutting
"""Tests for prek hook configuration, worktree-safe installation, and secret redaction."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_HOOKS_SCRIPT = REPO_ROOT / "scripts" / "install_hooks.py"
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
THIRD_PARTY_REPO_RE = re.compile(r"^\s*-\s*repo:\s*(https?://\S+)\s*$")
REV_RE = re.compile(r"^\s*rev:\s*(\S+)")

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

MUTATING_BUILTIN_IDS = frozenset(
    {
        "end-of-file-fixer",
        "fix-byte-order-marker",
        "mixed-line-ending",
        "trailing-whitespace",
    }
)


def _load_install_hooks_module() -> "ModuleType":
    """Load scripts/install_hooks.py as a module without mutating sys.path."""
    spec = importlib.util.spec_from_file_location("install_hooks", INSTALL_HOOKS_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment without repo-scoping Git vars or foreign VIRTUAL_ENV."""
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    for key in GIT_REPO_ENV_VARS:
        env.pop(key, None)
    if extra is not None:
        env.update(extra)
    return env


def _require_bin(name: str) -> str:
    resolved = shutil.which(name)
    assert resolved is not None, f"{name} executable not found on PATH"
    return resolved


def _prek_bin() -> Path:
    candidate = Path(sys.executable).parent / "prek"
    assert candidate.is_file(), f"prek not found beside {sys.executable}"
    return candidate


def _run_git(
    cwd: Path,
    *args: str,
    check_ok: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _clean_env(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            **(extra_env or {}),
        }
    )
    proc = subprocess.run(
        [_require_bin("git"), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check_ok:
        assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}"
    return proc


def _provision_worktree_venv(worktree: Path) -> None:
    """Create a minimal per-worktree .venv containing prek without network access."""
    proc = subprocess.run(
        [
            _require_bin("uv"),
            "venv",
            "--offline",
            "--no-python-downloads",
            "--quiet",
            "--python",
            sys.executable,
            ".venv",
        ],
        cwd=worktree,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    (worktree / ".venv" / "bin" / "prek").symlink_to(_prek_bin())


def _init_hook_test_repo(repo: Path, config_yaml: str) -> Path:
    """Initialize a temporary git repo suitable for offline prek hook tests."""
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "hook-test"\nversion = "0.0.0"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / ".pre-commit-config.yaml").write_text(config_yaml, encoding="utf-8")
    _run_git(repo, "add", ".gitignore", "pyproject.toml", "uv.lock", ".pre-commit-config.yaml")
    _run_git(repo, "commit", "-m", "initial")
    return repo


@pytest.mark.parametrize("filename", [".pre-commit-config.yaml", ".pre-commit-fix.yaml"])
def test_third_party_hooks_are_pinned_to_commit_shas(filename: str) -> None:
    """Every third-party hook repository in prek configs is pinned to a 40-hex commit SHA."""
    lines = (REPO_ROOT / filename).read_text(encoding="utf-8").splitlines()
    found_repos = 0
    for idx, line in enumerate(lines):
        repo_match = THIRD_PARTY_REPO_RE.match(line)
        if repo_match is None:
            continue
        found_repos += 1
        assert idx + 1 < len(lines), f"missing rev after {repo_match.group(1)}"
        rev_match = REV_RE.match(lines[idx + 1])
        assert rev_match is not None, f"expected rev line after {repo_match.group(1)}"
        rev = rev_match.group(1)
        assert COMMIT_SHA_RE.match(rev), f"{repo_match.group(1)} rev {rev!r} is not a commit SHA"
    assert found_repos > 0


def test_check_config_has_no_mutating_hooks() -> None:
    """The commit/check config contains only read-only hooks and disables typos auto-write."""
    raw_lines = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8").splitlines()
    non_comment_lines = [line for line in raw_lines if not line.lstrip().startswith("#")]
    text = "\n".join(non_comment_lines)
    for hook_id in MUTATING_BUILTIN_IDS:
        assert f"id: {hook_id}" not in text
    assert "--write-changes" not in text
    assert "args: [--force-exclude]" in text


def test_parse_lychee_pin_matches_repo_config() -> None:
    """parse_lychee_pin validates the real .pre-commit-config.yaml pin and version."""
    mod = _load_install_hooks_module()
    rev, version = mod.parse_lychee_pin(REPO_ROOT / ".pre-commit-config.yaml")
    assert COMMIT_SHA_RE.match(rev)
    assert re.match(r"^[0-9]+\.[0-9]+\.[0-9]+$", version)


def test_parse_lychee_pin_rejects_mismatched_version_and_comment(tmp_path: Path) -> None:
    """parse_lychee_pin rejects a LYCHEE_VERSION that drifts from the rev tag comment."""
    mod = _load_install_hooks_module()
    bad_config = tmp_path / ".pre-commit-config.yaml"
    bad_config.write_text(
        "repos:\n"
        "  - repo: https://github.com/lycheeverse/lychee\n"
        "    rev: 2bba271688c1abb1503097a064e6c3bc1d1b6a9b # lychee-v0.24.2\n"
        "    hooks:\n"
        "      - id: lychee\n"
        "        args: [LYCHEE_VERSION=0.25.0, --offline]\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="must match"):
        mod.parse_lychee_pin(bad_config)


def test_find_warmed_lychee_binary(tmp_path: Path) -> None:
    """find_warmed_lychee_binary matches repo URL, exact rev, and executable binary."""
    mod = _load_install_hooks_module()
    rev = "2bba271688c1abb1503097a064e6c3bc1d1b6a9b"
    version = "0.24.2"

    repo_dir = tmp_path / "repos" / "abc123"
    bin_dir = repo_dir / ".cargo" / "bin"
    bin_dir.mkdir(parents=True)
    (repo_dir / ".prek-repo.json").write_text(
        json.dumps({"repo": "https://github.com/lycheeverse/lychee", "rev": rev}),
        encoding="utf-8",
    )
    binary = bin_dir / f"lychee-{version}"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")

    # Not executable yet.
    assert mod.find_warmed_lychee_binary(tmp_path, rev, version) is None

    binary.chmod(0o755)
    assert mod.find_warmed_lychee_binary(tmp_path, rev, version) == binary
    assert mod.find_warmed_lychee_binary(tmp_path, "0" * 40, version) is None


def test_shared_hook_survives_worktree_deletion_and_blocks_bad_commits(tmp_path: Path) -> None:
    """Hook installed from a secondary worktree works everywhere and survives its removal."""
    builtin_config = (
        "repos:\n"
        "  - repo: builtin\n"
        "    hooks:\n"
        "      - id: check-yaml\n"
        "      - id: check-merge-conflict\n"
        "        args: [--assume-in-merge]\n"
    )
    primary = _init_hook_test_repo(tmp_path / "primary", builtin_config)
    secondary_a = tmp_path / "secondary-a"
    secondary_b = tmp_path / "secondary-b"
    _run_git(primary, "worktree", "add", "-b", "branch-a", str(secondary_a))
    _run_git(primary, "worktree", "add", "-b", "branch-b", str(secondary_b))

    for worktree in (primary, secondary_a, secondary_b):
        _provision_worktree_venv(worktree)

    # Install the shared hook from secondary_a, which we will later delete.
    install_proc = subprocess.run(
        [sys.executable, str(INSTALL_HOOKS_SCRIPT), "--skip-prepare"],
        cwd=secondary_a,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    # Verify shared git metadata contains no path into any worktree's .venv.
    common_git_dir = primary / ".git"
    git_config_text = (common_git_dir / "config").read_text(encoding="utf-8")
    hook_shim = common_git_dir / "hooks" / "pre-commit"
    installed_text = git_config_text
    if hook_shim.is_file():
        installed_text += "\n" + hook_shim.read_text(encoding="utf-8")

    assert "prek" in installed_text
    assert ".venv" not in installed_text
    assert str(secondary_a) not in installed_text
    assert str(primary) not in installed_text

    # Before deletion: both primary and secondary_b enforce hooks.
    for worktree, label in ((primary, "primary-before"), (secondary_b, "secondary-before")):
        bad_yaml = worktree / f"{label}-bad.yaml"
        bad_yaml.write_text("key: [unclosed\n", encoding="utf-8")
        _run_git(worktree, "add", bad_yaml.name)
        blocked = _run_git(worktree, "commit", "-m", "should block", check_ok=False)
        assert blocked.returncode != 0, f"expected hook to block in {label}"

        bad_yaml.write_text("key: valid\n", encoding="utf-8")
        _run_git(worktree, "add", bad_yaml.name)
        allowed = _run_git(worktree, "commit", "-m", f"good commit {label}")
        assert allowed.returncode == 0

    # Delete the worktree that installed the hook (along with its .venv).
    _run_git(primary, "worktree", "remove", "--force", str(secondary_a))
    assert not secondary_a.exists()

    # After deletion: commits in primary and secondary_b still run the hook,
    # even when VIRTUAL_ENV points at the deleted worktree's .venv.
    stale_venv = {"VIRTUAL_ENV": str(secondary_a / ".venv")}
    for worktree, label in ((primary, "primary-after"), (secondary_b, "secondary-after")):
        bad_yaml = worktree / f"{label}-bad.yaml"
        bad_yaml.write_text("key: [still-unclosed\n", encoding="utf-8")
        _run_git(worktree, "add", bad_yaml.name)
        blocked = _run_git(
            worktree,
            "commit",
            "-m",
            "should block after deletion",
            check_ok=False,
            extra_env=stale_venv,
        )
        assert blocked.returncode != 0, f"expected hook to block in {label} after worktree removal"

        bad_yaml.write_text("key: valid-after\n", encoding="utf-8")
        _run_git(worktree, "add", bad_yaml.name)
        allowed = _run_git(
            worktree,
            "commit",
            "-m",
            f"good commit {label}",
            extra_env=stale_venv,
        )
        assert allowed.returncode == 0


def test_shim_hook_contains_no_worktree_venv_path(tmp_path: Path) -> None:
    """The legacy .git/hooks/pre-commit shim (Git < 2.54) never embeds a worktree .venv path."""
    builtin_config = "repos:\n  - repo: builtin\n    hooks:\n      - id: check-yaml\n"
    repo = _init_hook_test_repo(tmp_path / "repo", builtin_config)
    shim_git_dir = tmp_path / "shim-git-dir"
    shim_git_dir.mkdir()

    proc = subprocess.run(
        [
            sys.executable,
            str(INSTALL_HOOKS_SCRIPT),
            "--skip-prepare",
            "--git-dir",
            str(shim_git_dir),
        ],
        cwd=repo,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    shim = shim_git_dir / "hooks" / "pre-commit"
    assert shim.is_file()
    assert os.access(shim, os.X_OK)
    content = shim.read_text(encoding="utf-8")
    assert "prek hook-impl" in content
    assert ".venv" not in content
    assert str(repo) not in content


def test_gitleaks_blocks_secret_without_printing_value(tmp_path: Path) -> None:
    """The gitleaks hook rejects a fake token and never prints the secret value."""
    repo = _init_hook_test_repo(
        tmp_path / "secret-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    # Build a synthetic high-entropy token at runtime so no literal token lives in the repo.
    token_chunks = ("9X7k", "Q2mW", "4pL8", "nR5v", "T3bY", "6cZ1", "dF0h", "J8sK", "2uM4")
    token_body = "".join(token_chunks)
    fake_token = "gh" + "p_" + token_body
    candidate = repo / "leaked.txt"
    candidate.write_text(f'API_TOKEN = "{fake_token}"\n', encoding="utf-8")

    proc = subprocess.run(
        [str(_prek_bin()), "run", "gitleaks", "--files", candidate.name],
        cwd=repo,
        env=_clean_env({"UV_OFFLINE": "1"}),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert "REDACTED" in combined
    assert fake_token not in combined
    assert token_body not in combined


def test_detect_private_key_blocks_without_printing_body(tmp_path: Path) -> None:
    """The builtin detect-private-key hook rejects PEM keys without printing key contents."""
    repo = _init_hook_test_repo(
        tmp_path / "key-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    sentinel_body = "synthetic-private-key-body-never-print"
    header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    footer = "-----END " + "OPENSSH PRIVATE KEY-----"
    candidate = repo / "key.txt"
    candidate.write_text(f"{header}\n{sentinel_body}\n{footer}\n", encoding="utf-8")

    proc = subprocess.run(
        [str(_prek_bin()), "run", "detect-private-key", "--files", candidate.name],
        cwd=repo,
        env=_clean_env({"UV_OFFLINE": "1"}),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert sentinel_body not in combined


def test_typos_reports_without_modifying_file(tmp_path: Path) -> None:
    """The typos hook reports spelling mistakes in read-only mode without rewriting files."""
    repo = _init_hook_test_repo(
        tmp_path / "typos-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    misspelling = "sen" + "tance"
    original = f"This {misspelling} has a spelling error.\n"
    candidate = repo / "prose.txt"
    candidate.write_text(original, encoding="utf-8")

    proc = subprocess.run(
        [str(_prek_bin()), "run", "typos", "--files", candidate.name],
        cwd=repo,
        env=_clean_env({"UV_OFFLINE": "1"}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert candidate.read_text(encoding="utf-8") == original


def test_fix_config_repairs_text_hygiene(tmp_path: Path) -> None:
    """Running .pre-commit-fix.yaml repairs trailing whitespace, CRLF, and missing EOF newline."""
    repo = _init_hook_test_repo(
        tmp_path / "fix-repo",
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
    )
    fix_config = repo / ".pre-commit-fix.yaml"
    fix_config.write_text(
        (REPO_ROOT / ".pre-commit-fix.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    candidate = repo / "messy.txt"
    candidate.write_bytes(b"hello   \r\nworld")
    _run_git(repo, "add", ".pre-commit-fix.yaml", candidate.name)

    first = subprocess.run(
        [str(_prek_bin()), "run", "--all-files", "--config", str(fix_config)],
        cwd=repo,
        env=_clean_env({"UV_OFFLINE": "1"}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode != 0  # Fixed files in place on pass 1.
    assert candidate.read_bytes() == b"hello\nworld\n"

    second = subprocess.run(
        [str(_prek_bin()), "run", "--all-files", "--config", str(fix_config)],
        cwd=repo,
        env=_clean_env({"UV_OFFLINE": "1"}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0, second.stdout + second.stderr
