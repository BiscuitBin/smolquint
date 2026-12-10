# Copyright 2026 Steven Cutting
"""Command-line interface for smolquint."""

from pathlib import Path
from typing import Annotated

import typer

import smolquint
from smolquint.config import CONFIG_FILENAME, STARTER_SPEC_RELPATH, init_project
from smolquint.doctor import (
    DoctorRuntime,
    default_doctor_runtime,
    format_doctor_human,
    format_doctor_json,
    run_doctor,
)
from smolquint.errors import SmolquintError
from smolquint.quint import TypecheckSpecResult
from smolquint.workflows import Runtime, default_runtime, run_check

app = typer.Typer(name="smolquint", no_args_is_help=True, add_completion=False)


def _build_runtime() -> Runtime:
    """Construct the runtime seams for a CLI command invocation."""
    return default_runtime()


def _build_doctor_runtime() -> DoctorRuntime:
    """Construct the runtime seams for a `smolquint doctor` invocation."""
    return default_doctor_runtime()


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


@app.command("doctor")
def doctor_command(
    *,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit a machine-readable JSON diagnostic report.",
        ),
    ] = False,
) -> None:
    """Inspect host platform, virtualization, pinned tool cache, and runnable features."""
    runtime = _build_doctor_runtime()
    report = run_doctor(runtime)
    if json_output:
        typer.echo(format_doctor_json(report))
    else:
        typer.echo(format_doctor_human(report))
    if report.has_errors:
        raise typer.Exit(code=1)
