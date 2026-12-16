# Copyright 2026 Steven Cutting
"""Command-line interface for smolquint."""

import functools
import signal
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Annotated, TypeVar

import anyio
import typer

import smolquint
from smolquint.command import HANDLED_SIGNALS, CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME, STARTER_SPEC_RELPATH, init_project
from smolquint.doctor import (
    DoctorReport,
    DoctorRuntime,
    default_doctor_runtime,
    format_doctor_human,
    format_doctor_json,
    run_doctor,
)
from smolquint.errors import SmolquintError
from smolquint.pins import SHIPPED_PINS, PinSet
from smolquint.quint import SIGNAL_EXIT_OFFSET, SpecTestResult, TypecheckSpecResult
from smolquint.split import (
    VerifyJoinReport,
    VerifyPart,
    parse_verify_part,
    prepare_receipt_output_path,
)
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyReport,
)
from smolquint.workflows import (
    CheckReport,
    Runtime,
    default_runtime,
    run_check,
    run_quint,
    run_verify,
    run_verify_join,
)

_T = TypeVar("_T")

app = typer.Typer(name="smolquint", no_args_is_help=True, add_completion=False)
verify_app = typer.Typer(
    name="verify",
    help="Verify configured instances with Apalache, optionally split across CI jobs.",
    invoke_without_command=True,
    add_completion=False,
)
app.add_typer(verify_app, name="verify")


class _PassthroughCommand(typer.core.TyperCommand):
    """Typer command that collects every following argument verbatim for passthrough."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # type: ignore[override]
        """Store all trailing arguments verbatim without interpreting options or `--help`."""
        ctx.args = list(args)
        return ctx.args


def _build_runtime() -> Runtime:
    """Construct the runtime seams for a CLI command invocation."""
    return default_runtime()


def _build_doctor_runtime() -> DoctorRuntime:
    """Construct the runtime seams for a `smolquint doctor` invocation."""
    return default_doctor_runtime()


def _build_pin_set() -> PinSet:
    """Return the active PinSet for offline `smolquint verify join` validation."""
    return SHIPPED_PINS


async def run_command_async(
    body: Callable[[CommandContext], Awaitable[_T]],
    *,
    command_label: str,
) -> _T:
    """Run a command body that SIGINT, SIGTERM, or SIGHUP cancels (decision 0024).

    The first signal is recorded and cancels the body. The receiver keeps consuming signals until
    the body has cleaned up, so a second Ctrl-C cannot interrupt process teardown. A signal that
    arrives too late to stop the body is ignored and the completed result is returned.
    """
    ctx = CommandContext()
    # Signals the parent chose to ignore stay ignored, so `nohup smolquint ...` keeps working.
    handled = [sig for sig in HANDLED_SIGNALS if signal.getsignal(sig) is not signal.SIG_IGN]
    if not handled:
        return await body(ctx)

    interruption: CommandCancelledError | None = None
    error: Exception | None = None
    results: list[_T] = []

    with anyio.open_signal_receiver(*handled) as signals:
        async with anyio.create_task_group() as tg:
            with anyio.CancelScope() as body_scope:

                async def _watch_signals() -> None:
                    nonlocal interruption
                    async for sig in signals:
                        if ctx.forward_signal(sig) or interruption is not None:
                            continue
                        interruption = CommandCancelledError(
                            sig, command_label=command_label, check_id=ctx.active_check_id
                        )
                        body_scope.cancel()

                tg.start_soon(_watch_signals)
                try:
                    results.append(await body(ctx))
                except Exception as exc:  # noqa: BLE001  Re-raised below, outside the task group.
                    error = exc
            tg.cancel_scope.cancel()

    if results:
        return results[0]
    if interruption is not None:
        raise interruption from error
    assert error is not None  # noqa: S101  The body returned, was cancelled, or raised.
    raise error


def run_command(
    body: Callable[[CommandContext], Awaitable[_T]],
    *,
    command_label: str,
    error_exit_code: int = 1,
    cancel_exit_code: int | None = None,
) -> _T:
    """Run `body` in the command's one event loop, mapping errors and signals to exit codes."""
    try:
        return anyio.run(  # noqa: TID251  The one event-loop entry point.
            functools.partial(run_command_async, body, command_label=command_label),
            backend="asyncio",
        )
    except SmolquintError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=error_exit_code) from exc
    except (CommandCancelledError, KeyboardInterrupt) as exc:
        # KeyboardInterrupt covers Ctrl-C in the moments before the signal receiver opens.
        interruption = (
            exc
            if isinstance(exc, CommandCancelledError)
            else CommandCancelledError(signal.SIGINT, command_label=command_label)
        )
        typer.echo(f"Error: {interruption}", err=True)
        raise typer.Exit(
            code=SIGNAL_EXIT_OFFSET + int(interruption.sig)
            if cancel_exit_code is None
            else cancel_exit_code
        ) from exc


def _print_version(*, requested: bool) -> None:
    """Print the package version and exit when `--version` is passed."""
    if requested:
        typer.echo(f"smolquint {smolquint.__version__}")
        raise typer.Exit


def _format_failure_details(result: TypecheckSpecResult | SpecTestResult) -> str:
    """Collect diagnostic text for a failed typecheck or test result."""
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
    if (
        result.kind is VerifyCheckKind.INSTANCE
        and result.invariants
        and result.outcome is VerifyOutcome.VIOLATED
    ):
        parts.append(f"invariants: {', '.join(result.invariants)}")
    if result.stderr.strip():
        parts.append(result.stderr.strip())
    if result.stdout.strip():
        parts.append(result.stdout.strip())
    return "\n".join(parts)


def _emit_verify_checks(checks: Sequence[VerifyCheckResult]) -> None:
    """Print one line per check, plus indented details for checks that did not hold."""
    for item in checks:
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


def _emit_verify_report(
    report: VerifyReport,
    *,
    part: VerifyPart | None = None,
    receipt_path: Path | None = None,
) -> None:
    """Print per-check verify results and the summary, exiting with the report's code."""
    _emit_verify_checks(report.checks)
    if receipt_path is not None:
        typer.echo(f"Wrote receipt {receipt_path}")

    if part is None:
        summary = (
            f"Verified {len(report.checks)} check(s): "
            f"{report.held_count} held, {report.violated_count} violated, "
            f"{report.tool_error_count} tool error(s)."
        )
    else:
        summary = (
            f"Verified part {part.label} ({len(report.checks)} check(s)): "
            f"{report.held_count} held, {report.violated_count} violated, "
            f"{report.tool_error_count} tool error(s)."
        )
    exit_code = report.exit_code
    if exit_code == VERIFY_EXIT_OK:
        typer.echo(summary)
        return

    typer.echo(summary, err=True)
    raise typer.Exit(code=exit_code)


def _emit_verify_join_report(report: VerifyJoinReport) -> None:
    """Print joined check results, join errors, and the summary, exiting with the report's code."""
    _emit_verify_checks(report.checks)
    for issue in report.issues:
        typer.echo(f"JOIN_ERROR {issue}", err=True)

    summary = (
        f"Joined {len(report.receipts)} receipt(s), "
        f"{len(report.checks)}/{report.expected_check_count} check(s): "
        f"{report.held_count} held, {report.violated_count} violated, "
        f"{report.tool_error_count} tool error(s), {len(report.issues)} join error(s)."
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


@app.command("quint", cls=_PassthroughCommand)
def quint_command(ctx: typer.Context) -> None:
    """Run the pinned Quint binary with isolated QUINT_HOME and arguments passed through."""
    cwd = Path.cwd()
    args = list(ctx.args)

    async def _run(command_ctx: CommandContext) -> int:
        return await run_quint(cwd, args, _build_runtime(), command_context=command_ctx)

    exit_code = run_command(_run, command_label="Quint")
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


def _echo_spec_result(item: TypecheckSpecResult) -> None:
    """Emit one spec typecheck result to stdout (pass) or stderr (fail)."""
    spec_label = item.spec.as_posix()
    if item.passed:
        typer.echo(f"PASS {spec_label}")
        return
    typer.echo(f"FAIL {spec_label}", err=True)
    details = _format_failure_details(item)
    if details:
        for line in details.splitlines():
            typer.echo(f"  {line}", err=True)


def _echo_test_result(item: SpecTestResult) -> None:
    """Emit one `quint test` target result to stdout (pass) or stderr (fail)."""
    target_label = item.target.label
    if item.passed:
        typer.echo(f"PASS test {target_label} ({len(item.passed_tests)} passed)")
        return
    typer.echo(f"FAIL test {target_label}", err=True)
    for failed_name in item.failed_tests:
        typer.echo(f"  FAIL {failed_name}", err=True)
    details = _format_failure_details(item)
    if details:
        for line in details.splitlines():
            typer.echo(f"  {line}", err=True)


def _emit_check_report(report: CheckReport) -> None:
    """Emit check spec/test results and summary, raising `typer.Exit(1)` on any failure."""
    for item in report.specs:
        _echo_spec_result(item)

    for test_item in report.tests:
        _echo_test_result(test_item)

    spec_summary = (
        f"Checked {len(report.specs)} spec(s): "
        f"{report.passed_count} passed, {report.failed_count} failed"
    )
    if report.tests:
        summary = (
            f"{spec_summary}; {len(report.tests)} test target(s): "
            f"{report.test_passed_count} passed, {report.test_failed_count} failed."
        )
    else:
        summary = f"{spec_summary}."

    if report.passed:
        typer.echo(summary)
        return

    typer.echo(summary, err=True)
    raise typer.Exit(code=1)


@app.command("check")
def check_command() -> None:
    """Install pinned Quint tools, typecheck configured specs, and run configured spec tests."""
    cwd = Path.cwd()

    async def _run(_ctx: CommandContext) -> CheckReport:
        return await run_check(cwd, _build_runtime())

    _emit_check_report(run_command(_run, command_label="Check"))


@verify_app.callback(invoke_without_command=True)
def verify_command(
    ctx: typer.Context,
    *,
    part: Annotated[
        str | None,
        typer.Option(
            "--part",
            help="Run only part N/M (1-based, e.g. 1/4) of all verification checks.",
        ),
    ] = None,
    receipt: Annotated[
        Path | None,
        typer.Option(
            "--receipt",
            help="Write a JSON verification receipt to this path (required with --part).",
        ),
    ] = None,
) -> None:
    """Verify configured instances, canaries, witnesses, and mutants with Apalache."""
    if ctx.invoked_subcommand is not None:
        if part is not None or receipt is not None:
            msg = "`--part` and `--receipt` cannot be used with `verify` subcommands."
            raise typer.BadParameter(msg)
        return

    parsed_part: VerifyPart | None = None
    if part is not None:
        try:
            parsed_part = parse_verify_part(part)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="'--part'") from exc
        if receipt is None:
            msg = "`--part` requires `--receipt PATH` to write the verification receipt."
            raise typer.BadParameter(msg, param_hint="'--receipt'")

    cwd = Path.cwd()

    async def _run(command_ctx: CommandContext) -> VerifyReport:
        if receipt is not None:
            prepare_receipt_output_path(receipt)
        return await run_verify(
            cwd,
            _build_runtime(),
            part=parsed_part,
            receipt_path=receipt,
            command_ctx=command_ctx,
        )

    report = run_command(
        _run,
        command_label="Verification",
        error_exit_code=VERIFY_EXIT_TOOL_ERROR,
        cancel_exit_code=VERIFY_EXIT_TOOL_ERROR,
    )
    _emit_verify_report(report, part=parsed_part, receipt_path=receipt)


@verify_app.command("join")
def verify_join_command(
    receipts: Annotated[
        list[Path],
        typer.Argument(
            help="JSON receipt files produced by `smolquint verify --part N/M --receipt ...`.",
        ),
    ],
) -> None:
    """Validate and join split-verify receipts offline against the current config and pin set."""
    cwd = Path.cwd()

    async def _run(_ctx: CommandContext) -> VerifyJoinReport:
        return await run_verify_join(cwd, receipts, pins=_build_pin_set())

    report = run_command(
        _run,
        command_label="Verification",
        error_exit_code=VERIFY_EXIT_TOOL_ERROR,
        cancel_exit_code=VERIFY_EXIT_TOOL_ERROR,
    )
    _emit_verify_join_report(report)


def _emit_doctor_report(report: DoctorReport, *, json_output: bool) -> None:
    """Emit doctor report in human or JSON format, raising `typer.Exit(1)` on cache errors."""
    if json_output:
        typer.echo(format_doctor_json(report))
    else:
        typer.echo(format_doctor_human(report))
    if report.has_errors:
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

    async def _run(_ctx: CommandContext) -> DoctorReport:
        return await run_doctor(_build_doctor_runtime())

    _emit_doctor_report(run_command(_run, command_label="Doctor"), json_output=json_output)
