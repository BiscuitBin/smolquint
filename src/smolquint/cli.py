# Copyright 2026 Steven Cutting
"""Command-line interface for smolquint."""

from pathlib import Path
from typing import Annotated

import typer

import smolquint
from smolquint.config import CONFIG_FILENAME, STARTER_SPEC_RELPATH, init_project
from smolquint.errors import SmolquintError
from smolquint.process import CancellationError, cancellation_scope
from smolquint.quint import TypecheckSpecResult
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyReport,
)
from smolquint.workflows import Runtime, default_runtime, run_check, run_verify

app = typer.Typer(name="smolquint", no_args_is_help=True, add_completion=False)


def _build_runtime() -> Runtime:
    """Construct the runtime seams for a CLI command invocation."""
    return default_runtime()


def _print_version(*, requested: bool) -> None:
    """Print the package version and exit when `--version` is passed."""
    if requested:
        typer.echo(f"smolquint {smolquint.__version__}")
        raise typer.Exit


def _format_failure_details(result: TypecheckSpecResult) -> str:
    """Collect diagnostic text for a failed typecheck result."""
    parts: list[str] = []
    if result.error:
        parts.append(result.error)
    if result.stderr.strip():
        parts.append(result.stderr.strip())
    if result.stdout.strip():
        parts.append(result.stdout.strip())
    return "\n".join(parts)


def _format_verify_details(result: VerifyCheckResult) -> str:
    """Collect diagnostic text for a violated or tool-errored verify check result."""
    parts: list[str] = []
    if result.detail:
        parts.append(result.detail)
    if result.invariants and result.outcome is VerifyOutcome.VIOLATED:
        parts.append(f"invariants: {', '.join(result.invariants)}")
    if result.stderr.strip():
        parts.append(result.stderr.strip())
    if result.stdout.strip():
        parts.append(result.stdout.strip())
    return "\n".join(parts)


def _emit_verify_report(report: VerifyReport) -> None:
    """Print per-check verify results and summary, raising `typer.Exit` on non-zero exit."""
    for item in report.checks:
        label = f"{item.check_id} ({item.spec.as_posix()} :: {item.main})"
        if item.outcome is VerifyOutcome.HELD:
            typer.echo(f"HELD {label}")
        else:
            prefix = "VIOLATED" if item.outcome is VerifyOutcome.VIOLATED else "TOOL_ERROR"
            typer.echo(f"{prefix} {label}", err=True)
            details = _format_verify_details(item)
            if details:
                for line in details.splitlines():
                    typer.echo(f"  {line}", err=True)

    summary = (
        f"Verified {len(report.checks)} check(s): "
        f"{report.held_count} held, {report.violated_count} violated, "
        f"{report.tool_error_count} tool error(s)."
    )
    exit_code = report.exit_code
    if exit_code == VERIFY_EXIT_OK:
        typer.echo(summary)
        return

    typer.echo(summary, err=True)
    raise typer.Exit(code=exit_code)


@app.callback()
def main(
    *,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Print the version and exit.",
            is_eager=True,
            callback=lambda value: _print_version(requested=value),
        ),
    ] = False,
) -> None:
    """Install, manage and configure Quint and Quint Studio inside a project."""
    del version


@app.command("version")
def version_command() -> None:
    """Print the version."""
    typer.echo(f"smolquint {smolquint.__version__}")


@app.command("init")
def init_command() -> None:
    """Write `smolquint.toml` and a starter Quint spec in the current directory."""
    try:
        init_project(Path.cwd())
    except SmolquintError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"Created {CONFIG_FILENAME}")
    typer.echo(f"Created {STARTER_SPEC_RELPATH.as_posix()}")


@app.command("check")
def check_command() -> None:
    """Install the pinned Quint into the user cache and typecheck every configured spec."""
    try:
        runtime = _build_runtime()
        report = run_check(Path.cwd(), runtime)
    except SmolquintError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    for item in report.specs:
        spec_label = item.spec.as_posix()
        if item.passed:
            typer.echo(f"PASS {spec_label}")
        else:
            typer.echo(f"FAIL {spec_label}", err=True)
            details = _format_failure_details(item)
            if details:
                for line in details.splitlines():
                    typer.echo(f"  {line}", err=True)

    summary = (
        f"Checked {len(report.specs)} spec(s): "
        f"{report.passed_count} passed, {report.failed_count} failed."
    )
    if report.passed:
        typer.echo(summary)
        return

    typer.echo(summary, err=True)
    raise typer.Exit(code=1)


@app.command("verify")
def verify_command() -> None:
    """Verify each configured instance in `smolquint.toml` with Apalache."""
    try:
        with cancellation_scope():
            runtime = _build_runtime()
            report = run_verify(Path.cwd(), runtime)
            _emit_verify_report(report)
    except SmolquintError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=VERIFY_EXIT_TOOL_ERROR) from exc
    except (KeyboardInterrupt, CancellationError) as exc:
        typer.echo("Error: Verification interrupted.", err=True)
        raise typer.Exit(code=VERIFY_EXIT_TOOL_ERROR) from exc
