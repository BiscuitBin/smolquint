# Copyright 2026 Steven Cutting
"""Command-line interface for smolquint."""

import functools
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Annotated, NoReturn, TypeVar

import anyio
import anyio.abc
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
_SignalHandler = Callable[[int, FrameType | None], object] | int | None
_SIGNAL_DRAIN_IDLE_TURNS = 5
_MAX_SIGNAL_DRAIN_TURNS = 64
_SIGNAL_DRAIN_TIMEOUT_SECONDS = 0.2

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


async def _cancel_checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


async def _drain_pending_signals(get_seen_count: Callable[[], int]) -> None:
    """Drain already-delivered signals from the watcher task without blocking."""
    idle_turns = 0
    last_seen = get_seen_count()
    with anyio.move_on_after(_SIGNAL_DRAIN_TIMEOUT_SECONDS, shield=True):
        for _ in range(_MAX_SIGNAL_DRAIN_TURNS):
            await _cancel_checkpoint()
            current_seen = get_seen_count()
            if current_seen != last_seen:
                last_seen = current_seen
                idle_turns = 0
            else:
                idle_turns += 1
                if idle_turns >= _SIGNAL_DRAIN_IDLE_TURNS:
                    break


def _active_signal_dispositions() -> dict[signal.Signals, _SignalHandler]:
    """Return prior handlers for handled signals that are not currently `SIG_IGN`."""
    active: dict[signal.Signals, _SignalHandler] = {}
    for sig in HANDLED_SIGNALS:
        handler = signal.getsignal(sig)
        if handler != signal.SIG_IGN:
            active[sig] = handler
    return active


def _restore_signal_dispositions(prior: Mapping[signal.Signals, _SignalHandler]) -> None:
    """Restore host dispositions after anyio's asyncio receiver; not used for cancellation."""
    for sig, handler in prior.items():
        if handler is None:
            continue
        signal.signal(sig, handler)  # noqa: TID251  Restore host dispositions; not cancel.


def _run_on_cancel(on_cancel: Callable[[], None] | None) -> Exception | None:
    """Invoke `on_cancel` without letting cleanup errors hide the primary interruption."""
    if on_cancel is None:
        return None
    try:
        on_cancel()
    except Exception as exc:  # noqa: BLE001  Cleanup errors must not mask the interrupt.
        return exc
    return None


def _finalize_command_outcome(
    *,
    command_label: str,
    received_signal: signal.Signals | None,
    cancelled_check_id: str | None,
    body_error: BaseException | None,
    body_result: list[_T],
) -> _T:
    """Return the body result or raise `CommandCancelledError` / unwrapped `body_error`."""
    if received_signal is not None:
        cancel_exc = CommandCancelledError(
            received_signal,
            command_label=command_label,
            check_id=cancelled_check_id,
        )
        if body_error is not None:
            raise cancel_exc from body_error
        raise cancel_exc
    if body_error is not None:
        raise body_error
    return body_result[0]


async def run_command_async(
    body: Callable[[CommandContext], Awaitable[_T]],
    *,
    command_label: str,
) -> _T:
    """Run an async CLI command body alongside one `open_signal_receiver` task (decision 0024).

    Inherited `SIG_IGN` dispositions are skipped so background/`nohup` semantics stay intact,
    pending deliveries are drained non-blockingly before closing the receiver (leaving nothing
    dropped on asyncio or re-delivered on Trio), and prior host dispositions are restored on exit.
    """
    active_prior = _active_signal_dispositions()
    if not active_prior:
        return await body(CommandContext())

    received_signal: signal.Signals | None = None
    cancelled_check_id: str | None = None
    seen_signals = 0
    body_result: list[_T] = []
    body_error: BaseException | None = None
    command_scope_box: list[anyio.CancelScope] = []
    scope_ready = anyio.Event()

    async def _drain() -> None:
        await _drain_pending_signals(lambda: seen_signals)

    ctx = CommandContext(signal_drainer=_drain)

    try:
        with anyio.open_signal_receiver(*active_prior) as signals:
            async with anyio.create_task_group() as tg:

                async def _watch_signals(
                    *,
                    task_status: anyio.abc.TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
                ) -> None:
                    nonlocal received_signal, cancelled_check_id, seen_signals
                    task_status.started()
                    async for sig in signals:
                        seen_signals += 1
                        if received_signal is not None or ctx.forward_signal(sig):
                            continue
                        received_signal = sig
                        cancelled_check_id = ctx.active_check_id
                        if not command_scope_box:
                            await scope_ready.wait()
                        command_scope_box[0].cancel()

                await tg.start(_watch_signals)
                try:
                    with anyio.CancelScope() as command_scope:
                        command_scope_box.append(command_scope)
                        if received_signal is not None:
                            command_scope.cancel()
                        scope_ready.set()
                        body_result.append(await body(ctx))
                except BaseException as exc:
                    if isinstance(exc, anyio.get_cancelled_exc_class()):
                        raise
                    body_error = exc
                finally:
                    await _drain()
                tg.cancel_scope.cancel()
    finally:
        _restore_signal_dispositions(active_prior)

    await _cancel_checkpoint()
    return _finalize_command_outcome(
        command_label=command_label,
        received_signal=received_signal,
        cancelled_check_id=cancelled_check_id,
        body_error=body_error,
        body_result=body_result,
    )


def handle_command_cancelled(
    exc: CommandCancelledError,
    *,
    cancel_exit_code: int | None = None,
    on_cancel: Callable[[], None] | None = None,
) -> NoReturn:
    """Map a signal-driven `CommandCancelledError` to its CLI stderr message and `typer.Exit`."""
    cleanup_error = _run_on_cancel(on_cancel)
    typer.echo(f"Error: {exc}", err=True)
    if cleanup_error is not None:
        typer.echo(f"Error: Cleanup after interruption failed: {cleanup_error}", err=True)
    exit_code = SIGNAL_EXIT_OFFSET + int(exc.sig) if cancel_exit_code is None else cancel_exit_code
    raise typer.Exit(code=exit_code) from exc


def run_command(  # noqa: PLR0913  Explicit command-boundary options avoid config indirection.
    body: Callable[[CommandContext], Awaitable[_T]],
    *,
    command_label: str,
    error_exit_code: int = 1,
    cancel_exit_code: int | None = None,
    on_cancel: Callable[[], None] | None = None,
    keyboard_interrupt_label: str | None = None,
) -> _T:
    """Single CLI AnyIO boundary running `body` on `asyncio` with signal and error mapping."""
    try:
        return anyio.run(  # noqa: TID251  The one event-loop entry point.
            functools.partial(run_command_async, body, command_label=command_label),
            backend="asyncio",
        )
    except SmolquintError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=error_exit_code) from exc
    except CommandCancelledError as exc:
        handle_command_cancelled(
            exc,
            cancel_exit_code=cancel_exit_code,
            on_cancel=on_cancel,
        )
    except KeyboardInterrupt as exc:
        cleanup_error = _run_on_cancel(on_cancel)
        label = command_label if keyboard_interrupt_label is None else keyboard_interrupt_label
        typer.echo(f"Error: {label} interrupted.", err=True)
        if cleanup_error is not None:
            typer.echo(f"Error: Cleanup after interruption failed: {cleanup_error}", err=True)
        exit_code = (
            SIGNAL_EXIT_OFFSET + int(signal.SIGINT)
            if cancel_exit_code is None
            else cancel_exit_code
        )
        raise typer.Exit(code=exit_code) from exc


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


async def _emit_verify_checks(
    checks: Sequence[VerifyCheckResult],
    *,
    ctx: CommandContext,
) -> None:
    """Print per-check verify results one item at a time, settling signals between lines."""
    for item in checks:
        await ctx.settle_signals()
        label = f"{item.check_id} ({item.spec.as_posix()} :: {item.main})"
        if item.outcome is VerifyOutcome.HELD:
            typer.echo(f"HELD {label}")
        else:
            prefix = "VIOLATED" if item.outcome is VerifyOutcome.VIOLATED else "TOOL_ERROR"
            typer.echo(f"{prefix} {label}", err=True)
            details = _format_verify_details(item)
            if details:
                for line in details.splitlines():
                    await ctx.settle_signals()
                    typer.echo(f"  {line}", err=True)


async def _emit_verify_report(
    report: VerifyReport,
    *,
    ctx: CommandContext,
    part: VerifyPart | None = None,
    receipt_path: Path | None = None,
) -> None:
    """Print per-check verify results and summary, settling signals between outputs."""
    await _emit_verify_checks(report.checks, ctx=ctx)
    if receipt_path is not None:
        await ctx.settle_signals()
        typer.echo(f"Wrote receipt {receipt_path}")

    await ctx.settle_signals()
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


async def _emit_verify_join_report(
    report: VerifyJoinReport,
    *,
    ctx: CommandContext,
) -> None:
    """Print joined verify check results, join errors, and summary, settling between outputs."""
    await _emit_verify_checks(report.checks, ctx=ctx)
    for issue in report.issues:
        await ctx.settle_signals()
        typer.echo(f"JOIN_ERROR {issue}", err=True)

    await ctx.settle_signals()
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
    command_ctx_box: list[CommandContext] = []

    async def _run(command_ctx: CommandContext) -> int:
        command_ctx_box.append(command_ctx)
        runtime = _build_runtime()
        exit_code = await run_quint(cwd, args, runtime, command_context=command_ctx)
        await command_ctx.settle_signals()
        if command_ctx.post_exit_signal is not None:
            return SIGNAL_EXIT_OFFSET + int(command_ctx.post_exit_signal)
        return exit_code

    exit_code = run_command(_run, command_label="Quint")
    if command_ctx_box and command_ctx_box[0].post_exit_signal is not None:
        exit_code = SIGNAL_EXIT_OFFSET + int(command_ctx_box[0].post_exit_signal)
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

    async def _run(ctx: CommandContext) -> None:
        runtime = _build_runtime()
        report = await run_check(cwd, runtime)
        await ctx.settle_signals()
        _emit_check_report(report)

    run_command(_run, command_label="Check")


@dataclass
class _VerifyReceiptState:
    """Tracks whether this `smolquint verify` run wrote a receipt to unlink on cancellation."""

    written_path: Path | None = None


def _cleanup_cancelled_receipt(receipt_path: Path | None) -> None:
    """Directly unlink a receipt written by this interrupted verify run without re-reading it."""
    if receipt_path is not None:
        receipt_path.unlink(missing_ok=True)


async def _verify_command_body(
    cmd_ctx: CommandContext,
    *,
    cwd: Path,
    parsed_part: VerifyPart | None,
    receipt: Path | None,
    receipt_state: _VerifyReceiptState,
) -> None:
    """Execute `smolquint verify`, track any written receipt, and render with signal checks."""
    if receipt is not None:
        prepare_receipt_output_path(receipt)
    runtime = _build_runtime()
    report = await run_verify(
        cwd,
        runtime,
        part=parsed_part,
        receipt_path=receipt,
        command_ctx=cmd_ctx,
    )
    receipt_state.written_path = receipt
    await _emit_verify_report(report, ctx=cmd_ctx, part=parsed_part, receipt_path=receipt)


async def _verify_join_command_body(
    cmd_ctx: CommandContext,
    *,
    cwd: Path,
    receipts: Sequence[Path],
) -> None:
    """Execute `smolquint verify join` and render the report with per-line signal settling."""
    report = await run_verify_join(cwd, receipts, pins=_build_pin_set())
    await _emit_verify_join_report(report, ctx=cmd_ctx)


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
    receipt_state = _VerifyReceiptState()

    run_command(
        functools.partial(
            _verify_command_body,
            cwd=cwd,
            parsed_part=parsed_part,
            receipt=receipt,
            receipt_state=receipt_state,
        ),
        command_label="Verification",
        error_exit_code=VERIFY_EXIT_TOOL_ERROR,
        cancel_exit_code=VERIFY_EXIT_TOOL_ERROR,
        on_cancel=lambda: _cleanup_cancelled_receipt(receipt_state.written_path),
    )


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

    run_command(
        functools.partial(_verify_join_command_body, cwd=cwd, receipts=receipts),
        command_label="Verification",
        error_exit_code=VERIFY_EXIT_TOOL_ERROR,
        cancel_exit_code=VERIFY_EXIT_TOOL_ERROR,
        keyboard_interrupt_label="Verification join",
    )


def _emit_doctor_report(report: DoctorReport, *, json_output: bool) -> None:
    """Emit doctor report in human or JSON format, raising `typer.Exit(1)` on cache errors."""
    if json_output:
        typer.echo(format_doctor_json(report))
    else:
        typer.echo(format_doctor_human(report))
    if report.has_errors:
        raise typer.Exit(code=1)


async def _doctor_command_body(ctx: CommandContext, *, json_output: bool) -> None:
    """Execute `smolquint doctor`, settle pending signals, and render the report."""
    runtime = _build_doctor_runtime()
    report = await run_doctor(runtime)
    await ctx.settle_signals()
    _emit_doctor_report(report, json_output=json_output)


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
    run_command(
        functools.partial(_doctor_command_body, json_output=json_output),
        command_label="Doctor",
    )
