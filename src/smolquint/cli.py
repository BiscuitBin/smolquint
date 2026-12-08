# Copyright 2026 Steven Cutting
"""Command-line interface for smolquint."""

from typing import Annotated

import typer

import smolquint

app = typer.Typer(name="smolquint", no_args_is_help=True, add_completion=False)


def _print_version(*, requested: bool) -> None:
    """Print the package version and exit when `--version` is passed."""
    if requested:
        typer.echo(f"smolquint {smolquint.__version__}")
        raise typer.Exit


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
