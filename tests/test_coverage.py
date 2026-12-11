# Copyright 2026 Steven Cutting
"""Tests for coverage configuration, floor enforcement, and subprocess measurement."""

import ast
import configparser
import json
import os
import re
import sys
from pathlib import Path

import pytest

from git_helpers import run_git
from smolquint.process import AnyioProcessRunner, ProcessRequest

REPO_ROOT = Path(__file__).resolve().parent.parent
COVERAGERC = REPO_ROOT / ".coveragerc"
CLI_SOURCE = REPO_ROOT / "src" / "smolquint" / "cli.py"
EXPECTED_FLOOR = 95


def _clean_coverage_env(coverage_file: Path) -> dict[str, str]:
    """Build an isolated subprocess environment pointing coverage at a temp file."""
    env = os.environ.copy()
    for key in (
        "COVERAGE_FILE",
        "COVERAGE_PROCESS_START",
        "COVERAGE_PROCESS_CONFIG",
        "VIRTUAL_ENV",
    ):
        env.pop(key, None)
    env["COVERAGE_FILE"] = str(coverage_file)
    return env


def _function_body_lines(source_path: Path, function_name: str) -> set[int]:
    """Return executable statement line numbers inside the named top-level function."""
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            return {
                child.lineno
                for child in ast.walk(node)
                if isinstance(child, (ast.If, ast.Expr, ast.Raise, ast.Return))
                and not (
                    isinstance(child, ast.Expr)
                    and isinstance(child.value, ast.Constant)
                    and isinstance(child.value.value, str)
                )
            }
    msg = f"function {function_name!r} not found in {source_path}"
    raise AssertionError(msg)


def _find_cli_coverage_entry(
    files: dict[str, dict[str, object]],
) -> dict[str, object] | None:
    """Locate the coverage JSON entry matching `CLI_SOURCE`."""
    expected = CLI_SOURCE.resolve()
    return next(
        (data for name, data in files.items() if Path(name).resolve() == expected),
        None,
    )


def test_coverage_floor_is_95_and_configured_in_one_place() -> None:
    """Combined line and branch coverage floor of 95% is set only in .coveragerc."""
    assert COVERAGERC.is_file(), f"missing {COVERAGERC}"

    parser = configparser.ConfigParser()
    parser.read(COVERAGERC, encoding="utf-8")

    assert parser.getboolean("run", "branch") is True
    assert parser.getboolean("run", "parallel") is True
    assert parser.get("run", "source_pkgs").strip() == "smolquint"
    assert "subprocess" in parser.get("run", "patch").split()
    assert parser.getfloat("report", "fail_under") == EXPECTED_FLOOR

    justfile_text = (REPO_ROOT / "Justfile").read_text(encoding="utf-8")
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "--fail-under" not in justfile_text
    assert "coverage_floor" not in justfile_text
    assert not re.search(r"\bfail_under\b", pyproject_text)


@pytest.mark.anyio
async def test_gitignore_excludes_coverage_data_files() -> None:
    """Coverage data files are ignored by Git even if coverage is invoked directly."""
    for candidate in (".coverage", ".coverage.host.12345.abc"):
        result = await run_git(REPO_ROOT, "check-ignore", "--quiet", candidate, check_ok=False)
        assert result.returncode == 0, f"{candidate!r} is not ignored by .gitignore"


@pytest.mark.anyio
async def test_subprocess_console_script_counts_towards_coverage(tmp_path: Path) -> None:
    """Code executed only via the installed `smolquint` subprocess counts towards coverage."""
    subproc_test = tmp_path / "test_subproc_only.py"
    subproc_test.write_text(
        "import shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        "\n"
        "def test_installed_command_only() -> None:\n"
        '    script = shutil.which("smolquint", path=str(Path(sys.executable).parent))\n'
        "    assert script is not None\n"
        '    assert subprocess.run([script, "--version"], check=False).returncode == 0\n'
        '    assert subprocess.run([script, "version"], check=False).returncode == 0\n',
        encoding="utf-8",
    )
    cov_file = tmp_path / ".coverage"
    cov_json = tmp_path / "coverage.json"
    env = _clean_coverage_env(cov_file)
    # Simulate a git hook environment to confirm coverage data stays in COVERAGE_FILE.
    env["GIT_DIR"] = str(REPO_ROOT / ".git")
    env["GIT_INDEX_FILE"] = str(REPO_ROOT / ".git" / "index")

    runner = AnyioProcessRunner()
    run_proc = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-m", "coverage", "run", "-m", "pytest", str(subproc_test)),
            cwd=REPO_ROOT,
            env=env,
        )
    )
    assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr

    combine_proc = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-m", "coverage", "combine", "--quiet"),
            cwd=REPO_ROOT,
            env=env,
        )
    )
    assert combine_proc.returncode == 0, combine_proc.stdout + combine_proc.stderr

    json_proc = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-m", "coverage", "json", "-o", str(cov_json)),
            cwd=REPO_ROOT,
            env=env,
        )
    )
    # `coverage json` also applies fail_under=95 from .coveragerc, so a subset
    # invoking only `--version`/`version` may exit 2 once more commands exist.
    assert json_proc.returncode in {0, 2}, json_proc.stdout + json_proc.stderr
    assert cov_json.is_file(), json_proc.stdout + json_proc.stderr

    report = json.loads(cov_json.read_text(encoding="utf-8"))
    files: dict[str, dict[str, object]] = report["files"]
    cli_entry = _find_cli_coverage_entry(files)
    assert cli_entry is not None, f"cli.py missing from coverage report: {sorted(files)}"

    raw_executed = cli_entry["executed_lines"]
    assert isinstance(raw_executed, list)
    executed = {line for line in raw_executed if isinstance(line, int)}
    print_version_lines = _function_body_lines(CLI_SOURCE, "_print_version")
    assert print_version_lines.issubset(executed), (
        f"subprocess-only lines {sorted(print_version_lines - executed)} were not counted"
    )
    data_files = [
        path
        for path in REPO_ROOT.iterdir()
        if path.name == ".coverage" or path.name.startswith(".coverage.")
    ]
    assert not data_files, f"coverage data files landed in worktree: {data_files}"


@pytest.mark.anyio
async def test_untested_branch_fails_combined_coverage_floor(tmp_path: Path) -> None:
    """With 100% line coverage, an untested branch below 95% combined fails the floor."""
    pkg_dir = tmp_path / "sample_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "mod.py").write_text(
        "def choose(flag: bool) -> int:\n"
        "    value = 1\n"
        "    if flag:\n"
        "        value = 2\n"
        "    return value\n",
        encoding="utf-8",
    )
    driver = tmp_path / "run_mod.py"
    driver.write_text(
        "from sample_pkg.mod import choose\nassert choose(True) == 2\n",
        encoding="utf-8",
    )

    cov_file = tmp_path / ".coverage"
    env = _clean_coverage_env(cov_file)
    env["PYTHONPATH"] = str(tmp_path)

    runner = AnyioProcessRunner()
    run_proc = await runner.run(
        ProcessRequest(
            argv=(
                sys.executable,
                "-m",
                "coverage",
                "run",
                f"--rcfile={COVERAGERC}",
                "--source=sample_pkg",
                str(driver),
            ),
            cwd=tmp_path,
            env=env,
        )
    )
    assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr

    combine_proc = await runner.run(
        ProcessRequest(
            argv=(
                sys.executable,
                "-m",
                "coverage",
                "combine",
                f"--rcfile={COVERAGERC}",
                "--quiet",
            ),
            cwd=tmp_path,
            env=env,
        )
    )
    assert combine_proc.returncode == 0, combine_proc.stdout + combine_proc.stderr

    report_proc = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-m", "coverage", "report", f"--rcfile={COVERAGERC}"),
            cwd=tmp_path,
            env=env,
        )
    )
    assert report_proc.returncode != 0, report_proc.stdout + report_proc.stderr
    assert "fail-under=95" in (report_proc.stdout + report_proc.stderr)
