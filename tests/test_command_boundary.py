# Copyright 2026 Steven Cutting
"""Tests for the CLI command boundary: signals, exit codes, and process cleanup."""

import os
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import anyio.lowlevel
import pytest
import typer

from process_helpers import (
    STUBBORN_GROUP,
    assert_all_gone,
    cli_request,
    python_tool,
    wait_for_file,
)
from smolquint.cli import run_command, run_command_async
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.errors import ConfigError
from smolquint.process import AnyioProcessRunner

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
VERIFY_EXIT = 3


def _signal_self(sig: signal.Signals) -> None:
    os.kill(os.getpid(), sig)


@pytest.fixture
def check_project(tmp_path: Path) -> Path:
    """Create a project with one spec to typecheck."""
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text("module counter {}\n")
    (project / "smolquint.toml").write_text('specs = ["specs/counter.qnt"]\n')
    return project


# --------------------------------------------------------- run_command_async ---


@pytest.mark.anyio
async def test_body_result_error_and_outer_cancellation_pass_through() -> None:
    """Without a signal the boundary is transparent, and errors are not wrapped in a group."""

    async def _ok(_ctx: CommandContext) -> str:
        await anyio.lowlevel.checkpoint()
        return "done"

    async def _fail(_ctx: CommandContext) -> None:
        await anyio.lowlevel.checkpoint()
        msg = "bad config"
        raise ConfigError(msg)

    async def _hang(_ctx: CommandContext) -> None:
        scope.cancel()
        await anyio.sleep_forever()

    assert await run_command_async(_ok, command_label="Check") == "done"
    with pytest.raises(ConfigError, match="bad config"):
        await run_command_async(_fail, command_label="Check")
    with anyio.CancelScope() as scope:
        await run_command_async(_hang, command_label="Check")
    assert scope.cancelled_caught


@pytest.mark.anyio
async def test_first_signal_wins_and_cannot_interrupt_cleanup() -> None:
    """The first signal names the active check; later ones do not cut cleanup short."""
    cleaned_up = False

    async def _body(ctx: CommandContext) -> None:
        nonlocal cleaned_up
        with ctx.check_context("outer"), ctx.check_context("instance:demo"):
            try:
                _signal_self(signal.SIGTERM)
                await anyio.sleep_forever()
            finally:
                with anyio.move_on_after(5, shield=True):
                    _signal_self(signal.SIGINT)
                    await anyio.sleep(0.05)
                    cleaned_up = True

    with pytest.raises(CommandCancelledError) as caught:
        await run_command_async(_body, command_label="Verification")
    assert str(caught.value) == "Verification interrupted by SIGTERM during instance:demo."
    assert cleaned_up


@pytest.mark.anyio
async def test_signal_after_the_work_is_done_reports_the_result() -> None:
    """A signal that arrives too late to stop the body leaves its result intact."""

    async def _body(_ctx: CommandContext) -> str:
        await anyio.lowlevel.checkpoint()
        _signal_self(signal.SIGINT)
        return "done"

    assert await run_command_async(_body, command_label="Check") == "done"


@pytest.mark.anyio
async def test_error_raised_while_being_cancelled_is_reported_as_the_interruption() -> None:
    """Cleanup that fails after a signal does not hide that the command was interrupted."""
    error = OSError("cleanup failed")

    async def _body(_ctx: CommandContext) -> None:
        _signal_self(signal.SIGINT)
        try:
            await anyio.sleep_forever()
        finally:
            raise error

    with pytest.raises(CommandCancelledError, match=r"^Check interrupted by SIGINT\.$") as caught:
        await run_command_async(_body, command_label="Check")
    assert caught.value.__cause__ is error


@pytest.mark.anyio
async def test_forwarded_signals_do_not_cancel_the_command() -> None:
    """While forwarding is active signals go to the forwarder; afterwards they cancel again."""
    forwarded: list[signal.Signals] = []

    async def _body(ctx: CommandContext) -> None:
        with ctx.forward_signals_to(forwarded.append):
            _signal_self(signal.SIGINT)
            await anyio.sleep(0.05)
        _signal_self(signal.SIGHUP)
        await anyio.sleep_forever()

    with pytest.raises(CommandCancelledError, match="SIGHUP"):
        await run_command_async(_body, command_label="Quint")
    assert forwarded == [signal.SIGINT]


# --------------------------------------------------------------- run_command ---


@pytest.mark.parametrize(
    ("error", "exit_code", "message"),
    [
        (ConfigError("bad config"), 1, "bad config"),
        (
            CommandCancelledError(signal.SIGTERM, command_label="Check"),
            128 + signal.SIGTERM,
            "Check interrupted by SIGTERM.",
        ),
        (KeyboardInterrupt(), 128 + signal.SIGINT, "Check interrupted by SIGINT."),
    ],
)
def test_run_command_maps_failures_to_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    exit_code: int,
    message: str,
) -> None:
    """Errors and interruptions print one line and exit with the code the command asked for."""

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise error

    async def _body(_ctx: CommandContext) -> int:
        raise AssertionError  # Entering the event loop is replaced.

    monkeypatch.setattr(anyio, "run", _raise)
    with pytest.raises(typer.Exit) as default:
        run_command(_body, command_label="Check")
    with pytest.raises(typer.Exit) as verify:
        run_command(
            _body,
            command_label="Check",
            error_exit_code=VERIFY_EXIT,
            cancel_exit_code=VERIFY_EXIT,
        )
    assert (default.value.exit_code, verify.value.exit_code) == (exit_code, VERIFY_EXIT)
    assert capsys.readouterr().err == f"Error: {message}\n" * 2


def test_ctrl_c_after_the_body_finishes_does_not_change_the_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-C while the event loop shuts down keeps the completed command's exit code."""
    real_run = anyio.run  # noqa: TID251  Wrapped to add the interrupt.

    def _run_then_interrupt(main: Callable[[], Awaitable[None]], *, backend: str) -> None:
        real_run(main, backend=backend)
        raise KeyboardInterrupt

    async def _body(_ctx: CommandContext) -> int:
        return 0

    monkeypatch.setattr(anyio, "run", _run_then_interrupt)
    run_command(_body, command_label="Check")
    assert capsys.readouterr().err == ""


# ------------------------------------------------------------------ real CLI ---


@pytest.mark.anyio
@pytest.mark.parametrize("sig", SIGNALS)
async def test_signal_to_real_check_stops_every_process_and_exits_128_plus_signal(
    check_project: Path, tmp_path: Path, sig: signal.Signals
) -> None:
    """One signal to `smolquint check` kills Quint and its helper, which both ignore SIGTERM."""
    ready = tmp_path / "pids"
    request = cli_request(
        "check", project=check_project, quint=python_tool(STUBBORN_GROUP, ready=ready)
    )
    async with AnyioProcessRunner().start(request) as cli:
        await wait_for_file(ready)
        os.kill(cli.pid, sig)
        with anyio.fail_after(15):
            assert await cli.wait() == 128 + sig
        result = await cli.terminate()
    assert (result.stdout, result.stderr) == ("", f"Error: Check interrupted by {sig.name}.\n")
    await assert_all_gone(ready)


@pytest.mark.anyio
@pytest.mark.parametrize("ignored", [("SIGHUP",), ("SIGHUP", "SIGINT", "SIGTERM")])
async def test_signals_ignored_by_the_parent_stay_ignored(
    check_project: Path, tmp_path: Path, ignored: tuple[str, ...]
) -> None:
    """`nohup smolquint check` survives SIGHUP and completes."""
    ready, release = tmp_path / "ready", tmp_path / "release"
    request = cli_request(
        "check",
        project=check_project,
        quint=python_tool(
            "import time\nready.touch()\nwhile not release.exists(): time.sleep(0.01)\n",
            ready=ready,
            release=release,
        ),
        setup="\n".join(f"signal.signal(signal.{name}, signal.SIG_IGN)" for name in ignored),
    )
    async with AnyioProcessRunner().start(request) as cli:
        await wait_for_file(ready)
        os.kill(cli.pid, signal.SIGHUP)
        await anyio.sleep(0.1)
        release.touch()
        with anyio.fail_after(15):
            assert await cli.wait() == 0
        result = await cli.terminate()
    assert "PASS specs/counter.qnt" in result.stdout
    assert result.stderr == ""


@pytest.mark.anyio
@pytest.mark.parametrize("sig", SIGNALS)
async def test_signal_while_the_report_prints_keeps_the_completed_result(
    check_project: Path, sig: signal.Signals
) -> None:
    """A signal that lands between report lines neither cuts the report nor changes the exit."""
    request = cli_request(
        "check",
        project=check_project,
        quint=b"#!/bin/sh\n",
        setup=f"""
import os
real_echo = cli.typer.echo
def echo(*args, **kwargs):
    os.kill(os.getpid(), {int(sig)})
    real_echo(*args, **kwargs)
cli.typer.echo = echo
""",
    )
    result = await AnyioProcessRunner().run(request)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout.splitlines() == [
        "PASS specs/counter.qnt",
        "Checked 1 spec(s): 1 passed, 0 failed.",
    ]
