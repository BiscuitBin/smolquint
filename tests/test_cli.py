# Copyright 2026 Steven Cutting
"""CLI behaviour tests, in-process via CliRunner and out-of-process as installed."""

import importlib.metadata
import os
import shutil
import sys
from pathlib import Path

import pytest
from typer import rich_utils
from typer.testing import CliRunner

from smolquint.cli import app
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

USAGE_ERROR = 2


@pytest.fixture(autouse=True)
def plain_help_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force plain text help output regardless of terminal or CI color settings."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def runner() -> CliRunner:
    """Build a CliRunner with fixed wide columns to prevent help line wrapping."""
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


def version_line() -> str:
    """Return the expected version output from installed package metadata."""
    return f"smolquint {importlib.metadata.version('smolquint')}\n"


@pytest.mark.parametrize("args", [["--version"], ["version"]])
def test_version_prints_installed_version(args: list[str]) -> None:
    """Both `--version` and `version` print `smolquint <version>` and exit 0."""
    result = runner().invoke(app, args, prog_name="smolquint")

    assert result.exit_code == 0, result.output
    assert result.stdout == version_line()
    assert result.stderr == ""


def test_help_lists_version_option_and_command() -> None:
    """`--help` prints usage naming `--version` and `version`, and exits 0."""
    result = runner().invoke(app, ["--help"], prog_name="smolquint")

    assert result.exit_code == 0, result.output
    assert "Usage: smolquint [OPTIONS] COMMAND [ARGS]..." in result.stdout
    assert "--version" in result.stdout
    assert "Print the version." in result.stdout
    assert result.stderr == ""


def test_no_arguments_prints_help_and_exits_2() -> None:
    """Bare `smolquint` prints help on stdout and exits 2."""
    result = runner().invoke(app, [], prog_name="smolquint")

    assert result.exit_code == USAGE_ERROR, result.output
    assert "Usage: smolquint [OPTIONS] COMMAND [ARGS]..." in result.stdout
    assert result.stderr == ""


def test_unknown_command_reports_usage_error() -> None:
    """An unknown command exits 2 and reports the error on stderr."""
    result = runner().invoke(app, ["no-such-command"], prog_name="smolquint")

    assert result.exit_code == USAGE_ERROR, result.output
    assert "No such command 'no-such-command'." in result.stderr
    assert result.stdout == ""


async def run_cli(command: list[str]) -> ProcessResult:
    """Run a CLI invocation out of process without a shell, forcing plain output."""
    env = os.environ.copy()
    for var in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS", "CLICOLOR_FORCE"):
        env.pop(var, None)
    env.update(
        {
            "NO_COLOR": "1",
            "_TYPER_FORCE_DISABLE_TERMINAL": "1",
            "COLUMNS": "200",
            "TERMINAL_WIDTH": "200",
        }
    )
    return await AnyioProcessRunner().run(ProcessRequest(argv=tuple(command), env=env))


@pytest.mark.anyio
async def test_installed_console_script_version_and_help() -> None:
    """The installed `smolquint` console script handles `--version` and `--help`."""
    script = shutil.which("smolquint", path=str(Path(sys.executable).parent))
    assert script is not None, f"no smolquint console script beside {sys.executable}"

    version_result = await run_cli([script, "--version"])
    assert version_result.returncode == 0, version_result.stderr
    assert version_result.stdout == version_line()

    help_result = await run_cli([script, "--help"])
    assert help_result.returncode == 0, help_result.stderr
    assert "--version" in help_result.stdout


@pytest.mark.anyio
async def test_python_m_smolquint_prints_version() -> None:
    """`python -I -m smolquint --version` prints the version line."""
    result = await run_cli([sys.executable, "-I", "-m", "smolquint", "--version"])

    assert result.returncode == 0, result.stderr
    assert result.stdout == version_line()


@pytest.mark.anyio
async def test_run_cli_forces_plain_help_under_ci_color_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Out-of-process `--help` stays plain text even when CI color env vars are set."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("PY_COLORS", "1")
    script = shutil.which("smolquint", path=str(Path(sys.executable).parent))
    assert script is not None, f"no smolquint console script beside {sys.executable}"

    result = await run_cli([script, "--help"])

    assert result.returncode == 0, result.stderr
    assert "\x1b[" not in result.stdout
    assert "--version" in result.stdout
