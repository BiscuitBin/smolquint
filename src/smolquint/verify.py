# Copyright 2026 Steven Cutting
"""Apalache verification runner, `--out` parser, and result model (decisions 0011, 0019-0021)."""

import contextlib
import functools
import json
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

import anyio

from smolquint.async_process import AsyncManagedProcess, AsyncProcessRunnerProtocol
from smolquint.command import CommandContext
from smolquint.config import VerifyInstanceConfig
from smolquint.errors import ToolExecutionError
from smolquint.process import PortAllocator, ProcessRequest, ProcessResult
from smolquint.quint import build_quint_env, describe_signal, normalize_path

VERIFY_EXIT_OK = 0
VERIFY_EXIT_VIOLATION = 1
VERIFY_EXIT_TOOL_ERROR = 3

DEFAULT_MAX_PORT_ATTEMPTS = 3
APALACHE_BACKEND = "apalache"
_SERVER_POLL_INTERVAL_SECONDS = 0.02
_OWNERSHIP_RECHECK_INTERVAL_SECONDS = 0.25
_BIND_CONFLICT_MARKERS = (
    "address already in use",
    "bindexception",
    "failed to bind",
    "eaddrinuse",
)


class VerifyCheckKind(StrEnum):
    """Kind of verification check executed by `smolquint verify`."""

    INSTANCE = "instance"
    CANARY = "canary"
    WITNESS = "witness"
    MUTANT = "mutant"


class QuintVerifyStatus(StrEnum):
    """Structured outcome parsed from Quint's exit code and `--out` JSON (decision 0011)."""

    OK = "ok"
    OBSERVED = "observed"
    VIOLATION = "violation"
    DEADLOCK = "deadlock"
    NOT_OBSERVED = "not_observed"
    TOOL_ERROR = "tool_error"


class VerifyOutcome(StrEnum):
    """Normalized verification outcome across all check kinds."""

    HELD = "held"
    VIOLATED = "violated"
    TOOL_ERROR = "tool_error"


@dataclass(frozen=True)
class VerifyToolchain:
    """Resolved, verified Quint, `QUINT_HOME`, Temurin JRE, and Apalache locations."""

    quint_binary: Path
    quint_home: Path
    java_bin_dir: Path
    apalache_mc: Path
    apalache_version: str
    max_port_attempts: int = DEFAULT_MAX_PORT_ATTEMPTS


@dataclass(frozen=True)
class ParsedQuintVerify:
    """Parsed Quint `verify --out` report plus structured status and diagnostics."""

    status: QuintVerifyStatus
    detail: str | None = None
    reached: tuple[str, ...] = ()
    has_trace: bool = False
    out_file_missing: bool = False


@dataclass(frozen=True)
class VerifyCheckResult:
    """Uniform result for one verification check (instance now; canary/witness/mutant later)."""

    check_id: str
    kind: VerifyCheckKind
    instance: str
    spec: Path
    main: str
    outcome: VerifyOutcome
    raw_status: QuintVerifyStatus
    target: str | None = None
    invariants: tuple[str, ...] = ()
    detail: str | None = None
    returncode: int | None = None
    port: int | None = None
    attempts: int = 1
    stdout: str = ""
    stderr: str = ""
    has_trace: bool = False
    witness_reached: bool | None = None

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable representation suitable for CI receipts."""
        return {
            "check_id": self.check_id,
            "kind": self.kind.value,
            "instance": self.instance,
            "spec": self.spec.as_posix(),
            "main": self.main,
            "outcome": self.outcome.value,
            "raw_status": self.raw_status.value,
            "target": self.target,
            "invariants": list(self.invariants),
            "detail": self.detail,
            "returncode": self.returncode,
            "port": self.port,
            "attempts": self.attempts,
            "has_trace": self.has_trace,
            "witness_reached": self.witness_reached,
        }


@dataclass(frozen=True)
class VerifyReport:
    """Aggregated outcome of `smolquint verify` across all verification checks."""

    checks: tuple[VerifyCheckResult, ...]

    @property
    def held_count(self) -> int:
        """Return the number of checks that held."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.HELD)

    @property
    def violated_count(self) -> int:
        """Return the number of checks that were violated."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.VIOLATED)

    @property
    def tool_error_count(self) -> int:
        """Return the number of checks that hit a tool error."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.TOOL_ERROR)

    @property
    def outcome(self) -> VerifyOutcome:
        """Return overall run outcome: TOOL_ERROR takes precedence over VIOLATED and HELD."""
        if self.tool_error_count > 0:
            return VerifyOutcome.TOOL_ERROR
        if self.violated_count > 0:
            return VerifyOutcome.VIOLATED
        return VerifyOutcome.HELD

    @property
    def exit_code(self) -> int:
        """Return the CLI exit code (0 held, 1 violated, 3 tool error)."""
        overall = self.outcome
        if overall is VerifyOutcome.HELD:
            return VERIFY_EXIT_OK
        if overall is VerifyOutcome.VIOLATED:
            return VERIFY_EXIT_VIOLATION
        return VERIFY_EXIT_TOOL_ERROR


def instance_check_id(instance_name: str) -> str:
    """Build the stable deterministic check identifier for a verify instance."""
    return f"{VerifyCheckKind.INSTANCE.value}:{instance_name}"


def canary_check_id(instance_name: str, canary: str) -> str:
    """Build the stable deterministic check identifier for a canary check."""
    return f"{VerifyCheckKind.CANARY.value}:{instance_name}:{canary}"


def witness_check_id(instance_name: str, witness: str) -> str:
    """Build the stable deterministic check identifier for a witness check."""
    return f"{VerifyCheckKind.WITNESS.value}:{instance_name}:{witness}"


def _is_valid_trace_state(state: object) -> bool:
    """Return True iff `state` is a non-empty JSON object representing a Quint trace state."""
    return isinstance(state, dict) and len(state) > 0


def _has_non_empty_trace(raw_trace: object) -> bool:
    """Return True iff Quint's `--out` JSON `trace` is a non-empty list of valid state records."""
    return (
        isinstance(raw_trace, list)
        and len(raw_trace) > 0
        and all(_is_valid_trace_state(state) for state in raw_trace)
    )


def _format_report_error(data: dict[str, object]) -> str:
    """Build a concise tool-error message from a non-success Quint `--out` JSON payload."""
    parts: list[str] = []
    stage = data.get("stage")
    status = data.get("status")
    message = data.get("message")
    if isinstance(stage, str) and stage:
        parts.append(f"stage={stage}")
    if isinstance(status, str) and status:
        parts.append(f"status={status}")
    if isinstance(message, str) and message:
        parts.append(message)
    if parts:
        return ": ".join(parts)
    return "quint verify reported a tool failure"


def _parse_exit_zero_report(data: dict[str, object], *, has_trace: bool) -> ParsedQuintVerify:
    """Classify a parsed `--out` JSON payload emitted alongside exit code 0."""
    stage = data.get("stage")
    status = data.get("status")
    if stage == "verifying" and status == "ok":
        return ParsedQuintVerify(status=QuintVerifyStatus.OK, has_trace=has_trace)
    if stage == "verifying" and status == "observed":
        raw_reached = data.get("reached")
        if isinstance(raw_reached, list) and all(isinstance(item, str) for item in raw_reached):
            return ParsedQuintVerify(
                status=QuintVerifyStatus.OBSERVED,
                reached=tuple(raw_reached),
                has_trace=has_trace,
            )
    return ParsedQuintVerify(
        status=QuintVerifyStatus.TOOL_ERROR,
        detail=f"unexpected verify report on exit 0 (stage={stage!r}, status={status!r})",
        has_trace=has_trace,
    )


def _parse_exit_one_report(data: dict[str, object], *, has_trace: bool) -> ParsedQuintVerify:
    """Classify a parsed `--out` JSON payload emitted alongside exit code 1."""
    stage = data.get("stage")
    status = data.get("status")
    message = data.get("message")
    if stage == "verifying" and status == "violation":
        if message == "found a counterexample":
            if not has_trace:
                return ParsedQuintVerify(
                    status=QuintVerifyStatus.TOOL_ERROR,
                    detail="quint verify reported a counterexample without a non-empty trace",
                    has_trace=False,
                )
            return ParsedQuintVerify(
                status=QuintVerifyStatus.VIOLATION,
                detail=message,
                has_trace=True,
            )
        if message == "reached a deadlock":
            return ParsedQuintVerify(
                status=QuintVerifyStatus.DEADLOCK,
                detail=message,
                has_trace=has_trace,
            )
    if stage == "verifying" and status == "not observed":
        detail = message if isinstance(message, str) and message else "Observation not reached"
        return ParsedQuintVerify(
            status=QuintVerifyStatus.NOT_OBSERVED,
            detail=detail,
            has_trace=has_trace,
        )
    return ParsedQuintVerify(
        status=QuintVerifyStatus.TOOL_ERROR,
        detail=_format_report_error(data),
        has_trace=has_trace,
    )


def parse_quint_verify_output(returncode: int, out_path: Path) -> ParsedQuintVerify:
    """Classify a completed `quint verify --out` invocation per decision 0011."""
    if not out_path.is_file():
        return ParsedQuintVerify(
            status=QuintVerifyStatus.TOOL_ERROR,
            detail=f"quint verify exited {returncode} without writing a JSON report",
            out_file_missing=True,
        )

    try:
        raw: object = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return ParsedQuintVerify(
            status=QuintVerifyStatus.TOOL_ERROR,
            detail=f"quint verify wrote a malformed JSON report: {exc}",
        )

    if not isinstance(raw, dict):
        return ParsedQuintVerify(
            status=QuintVerifyStatus.TOOL_ERROR,
            detail="quint verify wrote a non-object JSON report",
        )

    has_trace = _has_non_empty_trace(raw.get("trace"))
    if returncode == 0:
        return _parse_exit_zero_report(raw, has_trace=has_trace)
    if returncode == 1:
        return _parse_exit_one_report(raw, has_trace=has_trace)
    return ParsedQuintVerify(
        status=QuintVerifyStatus.TOOL_ERROR,
        detail=f"quint verify exited with unexpected code {returncode}",
        has_trace=has_trace,
    )


def classify_instance_outcome(parsed: ParsedQuintVerify) -> tuple[VerifyOutcome, str | None]:
    """Map a raw Quint verify outcome onto an instance invariant-check outcome."""
    if parsed.status is QuintVerifyStatus.OK:
        return VerifyOutcome.HELD, None
    if parsed.status in {QuintVerifyStatus.VIOLATION, QuintVerifyStatus.DEADLOCK}:
        return VerifyOutcome.VIOLATED, parsed.detail
    if parsed.status in {QuintVerifyStatus.OBSERVED, QuintVerifyStatus.NOT_OBSERVED}:
        return (
            VerifyOutcome.TOOL_ERROR,
            f"unexpected verify status {parsed.status.value!r} for an invariant check",
        )
    return VerifyOutcome.TOOL_ERROR, parsed.detail


def classify_canary_outcome(
    parsed: ParsedQuintVerify,
    *,
    canary: str,
) -> tuple[VerifyOutcome, str | None]:
    """Map a raw Quint verify outcome onto a canary check outcome (decision 0021)."""
    if parsed.status is QuintVerifyStatus.VIOLATION:
        if not parsed.has_trace:
            return (
                VerifyOutcome.TOOL_ERROR,
                f"canary {canary!r} reported a violation without a non-empty trace",
            )
        return VerifyOutcome.HELD, None
    if parsed.status is QuintVerifyStatus.OK:
        return (
            VerifyOutcome.VIOLATED,
            f"canary {canary!r} held instead of failing (instance may be vacuous)",
        )
    if parsed.status is QuintVerifyStatus.DEADLOCK:
        return (
            VerifyOutcome.VIOLATED,
            f"canary {canary!r} reached a deadlock instead of a counterexample",
        )
    if parsed.status in {QuintVerifyStatus.OBSERVED, QuintVerifyStatus.NOT_OBSERVED}:
        return (
            VerifyOutcome.TOOL_ERROR,
            f"unexpected verify status {parsed.status.value!r} for canary {canary!r}",
        )
    return VerifyOutcome.TOOL_ERROR, parsed.detail or f"canary {canary!r} hit a tool error"


def classify_witness_outcome(
    parsed: ParsedQuintVerify,
    *,
    witness: str,
) -> tuple[VerifyOutcome, str | None]:
    """Map a raw Quint verify outcome onto a witness observation outcome (decision 0021)."""
    if parsed.status is QuintVerifyStatus.OBSERVED:
        if witness in parsed.reached:
            return VerifyOutcome.HELD, None
        return (
            VerifyOutcome.TOOL_ERROR,
            f"witness {witness!r} was not listed in reached observations",
        )
    if parsed.status is QuintVerifyStatus.NOT_OBSERVED:
        suffix = f" ({parsed.detail})" if parsed.detail else ""
        return VerifyOutcome.VIOLATED, f"witness {witness!r} was not observed{suffix}"
    if parsed.status is QuintVerifyStatus.DEADLOCK:
        return (
            VerifyOutcome.VIOLATED,
            f"witness {witness!r} reached a deadlock before being observed",
        )
    if parsed.status in {QuintVerifyStatus.OK, QuintVerifyStatus.VIOLATION}:
        return (
            VerifyOutcome.TOOL_ERROR,
            f"unexpected verify status {parsed.status.value!r} for witness {witness!r}",
        )
    return VerifyOutcome.TOOL_ERROR, parsed.detail or f"witness {witness!r} hit a tool error"


@dataclass(frozen=True)
class VerifyCheckSpec:
    """Parameters defining one single-server Apalache check execution."""

    check_id: str
    kind: VerifyCheckKind
    instance: VerifyInstanceConfig
    property_flags: tuple[str, ...]
    classifier: Callable[[ParsedQuintVerify], tuple[VerifyOutcome, str | None]]
    target: str | None = None
    invariants: tuple[str, ...] = ()


def _build_verify_argv(
    *,
    toolchain: VerifyToolchain,
    port: int,
    out_path: Path,
    check: VerifyCheckSpec,
    spec_abs: str,
) -> tuple[str, ...]:
    """Construct the exact `quint verify` command line for one check attempt."""
    return (
        normalize_path(toolchain.quint_binary),
        "verify",
        f"--backend={APALACHE_BACKEND}",
        f"--apalache-version={toolchain.apalache_version}",
        f"--server-endpoint=127.0.0.1:{port}",
        f"--out={normalize_path(out_path)}",
        f"--main={check.instance.main}",
        f"--init={check.instance.init}",
        f"--step={check.instance.step}",
        f"--max-steps={check.instance.max_steps}",
        *check.property_flags,
        spec_abs,
    )


class _WorkspaceSetupError(Exception):
    """Internal error distinguishing temporary scratch-workspace setup OSErrors."""


@dataclass(frozen=True)
class _ScratchWorkspace:
    """Isolated per-attempt scratch workspace directories, env, and `--out` report path."""

    cwd_dir: Path
    out_path: Path
    env: dict[str, str]


@contextlib.contextmanager
def _verify_workspace(toolchain: VerifyToolchain) -> Iterator[_ScratchWorkspace]:
    """Create an isolated per-attempt scratch workspace (`HOME`, `TMPDIR`, `cwd`) and clean up."""
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="smolquint-verify-")
    except OSError as exc:
        raise _WorkspaceSetupError(str(exc)) from exc

    scratch_root = Path(temp_dir.name)
    try:
        try:
            home_dir = scratch_root / "home"
            tmp_dir = scratch_root / "tmp"
            cwd_dir = scratch_root / "cwd"
            home_dir.mkdir()
            tmp_dir.mkdir()
            cwd_dir.mkdir()
            env = build_quint_env(
                home_dir=home_dir,
                tmp_dir=tmp_dir,
                quint_home=toolchain.quint_home,
                extra_path_entries=(toolchain.java_bin_dir,),
            )
            workspace = _ScratchWorkspace(
                cwd_dir=cwd_dir.resolve(),
                out_path=scratch_root / "report.json",
                env=env,
            )
        except OSError as exc:
            raise _WorkspaceSetupError(str(exc)) from exc
        yield workspace
    finally:
        with contextlib.suppress(OSError):
            temp_dir.cleanup()


def _is_bind_conflict(result: ProcessResult) -> bool:
    """Return True if a failed Apalache server exited because the requested port was in use."""
    combined = f"{result.stdout}\n{result.stderr}".lower()
    return any(marker in combined for marker in _BIND_CONFLICT_MARKERS)


def _current_time() -> float:
    """Return the active AnyIO backend's monotonic clock in seconds."""
    return anyio.current_time()


def _reraise_unwrapped_group(exc_group: BaseExceptionGroup[BaseException]) -> NoReturn:
    """Re-raise the sole leaf exception from single-exception groups, or the group itself."""
    current: BaseException = exc_group
    while isinstance(current, BaseExceptionGroup) and len(current.exceptions) == 1:
        current = current.exceptions[0]
    if current is exc_group:
        raise exc_group
    raise current from current.__cause__


@dataclass
class _ReadinessState:
    """Mutable outcome flags shared by the server-readiness supervision tasks."""

    ready: bool = False
    server_exited: bool = False


async def _poll_server_port(
    *,
    server: AsyncManagedProcess,
    port: int,
    deadline: float,
    state: _ReadinessState,
    cancel_scope: anyio.CancelScope,
) -> None:
    """Poll TCP port ownership until ready, server exit, probe error, or deadline expiry."""
    while True:
        remaining = deadline - _current_time()
        if remaining <= 0:
            cancel_scope.cancel()
            return
        owned = await server.owns_tcp_port(port, timeout_seconds=remaining)
        if owned:
            state.ready = True
            cancel_scope.cancel()
            return
        if server.returncode is not None:
            state.server_exited = True
            cancel_scope.cancel()
            return
        sleep_for = min(_SERVER_POLL_INTERVAL_SECONDS, deadline - _current_time())
        if sleep_for <= 0:
            cancel_scope.cancel()
            return
        await anyio.sleep(sleep_for)


async def _wait_for_server_ready(
    *,
    server: AsyncManagedProcess,
    port: int,
    deadline: float,
) -> tuple[bool, ProcessResult | None]:
    """Wait until `server` owns TCP `port`, exits early, or `deadline` expires."""
    initial_remaining = deadline - _current_time()
    if initial_remaining <= 0:
        if server.returncode is not None:
            return False, await server.terminate()
        return False, None

    state = _ReadinessState()
    with anyio.move_on_after(initial_remaining):
        try:
            async with anyio.create_task_group() as tg:

                async def _watch_server_exit() -> None:
                    await server.wait()
                    state.server_exited = True
                    tg.cancel_scope.cancel()

                tg.start_soon(_watch_server_exit)
                tg.start_soon(
                    functools.partial(
                        _poll_server_port,
                        server=server,
                        port=port,
                        deadline=deadline,
                        state=state,
                        cancel_scope=tg.cancel_scope,
                    )
                )
        except BaseExceptionGroup as exc_group:
            _reraise_unwrapped_group(exc_group)

    if state.ready and server.returncode is None:
        return True, None
    if state.server_exited or server.returncode is not None:
        return False, await server.terminate()
    return False, None


@dataclass(frozen=True)
class _InstanceContext:
    """Immutable parameters shared across port-retry attempts for one verify check."""

    toolchain: VerifyToolchain
    check: VerifyCheckSpec
    spec_abs: str
    deadline: float
    runner: AsyncProcessRunnerProtocol


@dataclass(frozen=True)
class _AttemptOutcome:
    """Result of one isolated Apalache-server + `quint verify` attempt."""

    proc: ProcessResult | None = None
    parsed: ParsedQuintVerify | None = None
    bind_conflict: bool = False
    server_timed_out: bool = False
    server_failed: bool = False
    server_died: bool = False
    server_lost_port: bool = False


async def _server_lost_outcome(server: AsyncManagedProcess) -> _AttemptOutcome:
    """Record whether the owned Apalache server exited or lost its listener port."""
    exited = server.returncode is not None
    server_result = await server.terminate()
    if exited:
        return _AttemptOutcome(proc=server_result, server_died=True)
    return _AttemptOutcome(proc=server_result, server_lost_port=True)


async def _timed_out_quint_outcome(quint_proc: AsyncManagedProcess) -> _AttemptOutcome:
    """Terminate Quint on deadline expiry and return a timed-out outcome."""
    quint_result = await quint_proc.terminate()
    return _AttemptOutcome(
        proc=ProcessResult(
            returncode=quint_result.returncode,
            stdout=quint_result.stdout,
            stderr=quint_result.stderr,
            timed_out=True,
        )
    )


def _timed_out_result(quint_result: ProcessResult) -> _AttemptOutcome:
    """Wrap an already-terminated Quint process result as a timed-out outcome."""
    return _AttemptOutcome(
        proc=ProcessResult(
            returncode=quint_result.returncode,
            stdout=quint_result.stdout,
            stderr=quint_result.stderr,
            timed_out=True,
        )
    )


async def _finalize_completed_quint(
    *,
    quint_proc: AsyncManagedProcess,
    server: AsyncManagedProcess,
    port: int,
    deadline: float,
) -> _AttemptOutcome:
    """Collect Quint output only if the owned Apalache server still lives and owns `port`."""
    quint_result = await quint_proc.terminate()
    if server.returncode is not None:
        return _AttemptOutcome(proc=await server.terminate(), server_died=True)
    if quint_result.timed_out or quint_result.returncode < 0:
        return _AttemptOutcome(proc=quint_result)
    remaining = deadline - _current_time()
    if remaining <= 0:
        return _timed_out_result(quint_result)
    if not await server.owns_tcp_port(port, timeout_seconds=remaining):
        return await _server_lost_outcome(server)
    if deadline - _current_time() <= 0:
        return _timed_out_result(quint_result)
    return _AttemptOutcome(proc=quint_result)


@dataclass
class _SupervisionState:
    """Mutable outcome flags and handshakes shared by Quint/server supervision tasks."""

    quint_exited: bool = False
    server_exited: bool = False
    server_lost_port: bool = False
    deadline_expired: bool = False
    stop_probing: anyio.Event = field(default_factory=anyio.Event)
    probing_done: anyio.Event = field(default_factory=anyio.Event)


async def _recheck_server_port(
    *,
    server: AsyncManagedProcess,
    port: int,
    deadline: float,
    state: _SupervisionState,
    cancel_scope: anyio.CancelScope,
) -> None:
    """Periodically re-verify `server` owns `port` without cancelling in-flight probes."""
    try:
        while not state.stop_probing.is_set():
            sleep_for = min(
                _OWNERSHIP_RECHECK_INTERVAL_SECONDS,
                max(0.0, deadline - _current_time()),
            )
            with anyio.move_on_after(sleep_for):
                await state.stop_probing.wait()
            if state.stop_probing.is_set():
                return
            remaining = deadline - _current_time()
            if remaining <= 0:
                state.deadline_expired = True
                cancel_scope.cancel()
                return
            owned = await server.owns_tcp_port(port, timeout_seconds=remaining)
            if not owned:
                state.server_lost_port = True
                cancel_scope.cancel()
                return
            if deadline - _current_time() <= 0:
                state.deadline_expired = True
                cancel_scope.cancel()
                return
    finally:
        state.probing_done.set()


async def _supervise_quint_with_server(
    *,
    quint_proc: AsyncManagedProcess,
    server: AsyncManagedProcess,
    port: int,
    deadline: float,
) -> _AttemptOutcome:
    """Supervise `quint_proc` alongside `server`; stop Quint if `server` dies or loses `port`."""
    if server.returncode is not None:
        await quint_proc.terminate()
        return _AttemptOutcome(proc=await server.terminate(), server_died=True)

    initial_remaining = deadline - _current_time()
    if initial_remaining <= 0:
        return await _timed_out_quint_outcome(quint_proc)

    state = _SupervisionState()
    try:
        async with anyio.create_task_group() as tg:

            async def _wait_quint() -> None:
                with anyio.move_on_after(initial_remaining) as wait_scope:
                    await quint_proc.wait()
                if wait_scope.cancelled_caught:
                    state.deadline_expired = True
                else:
                    state.quint_exited = True
                state.stop_probing.set()
                await state.probing_done.wait()
                tg.cancel_scope.cancel()

            async def _watch_server() -> None:
                await server.wait()
                state.server_exited = True
                tg.cancel_scope.cancel()

            tg.start_soon(_wait_quint)
            tg.start_soon(_watch_server)
            tg.start_soon(
                functools.partial(
                    _recheck_server_port,
                    server=server,
                    port=port,
                    deadline=deadline,
                    state=state,
                    cancel_scope=tg.cancel_scope,
                )
            )
    except BaseExceptionGroup as exc_group:
        _reraise_unwrapped_group(exc_group)

    if state.server_exited or server.returncode is not None:
        await quint_proc.terminate()
        return _AttemptOutcome(proc=await server.terminate(), server_died=True)
    if state.server_lost_port:
        await quint_proc.terminate()
        return await _server_lost_outcome(server)
    if state.deadline_expired:
        return await _timed_out_quint_outcome(quint_proc)
    assert state.quint_exited  # noqa: S101  Task group exits only when a sibling wins or times out.
    return await _finalize_completed_quint(
        quint_proc=quint_proc,
        server=server,
        port=port,
        deadline=deadline,
    )


async def _run_verify_attempt(ctx: _InstanceContext, *, port: int) -> _AttemptOutcome:
    """Start our pinned Apalache server, supervise it while `quint verify` runs, and tear down."""
    with _verify_workspace(ctx.toolchain) as workspace:
        server_request = ProcessRequest(
            argv=(normalize_path(ctx.toolchain.apalache_mc), "server", f"--port={port}"),
            cwd=workspace.cwd_dir,
            env=workspace.env,
        )
        async with ctx.runner.start(server_request) as server:
            ready, early_exit = await _wait_for_server_ready(
                server=server,
                port=port,
                deadline=ctx.deadline,
            )
            if not ready:
                if early_exit is None:
                    return _AttemptOutcome(server_timed_out=True)
                if _is_bind_conflict(early_exit):
                    return _AttemptOutcome(proc=early_exit, bind_conflict=True)
                return _AttemptOutcome(proc=early_exit, server_failed=True)

            remaining = ctx.deadline - _current_time()
            if remaining <= 0:
                return _AttemptOutcome(server_timed_out=True)

            quint_request = ProcessRequest(
                argv=_build_verify_argv(
                    toolchain=ctx.toolchain,
                    port=port,
                    out_path=workspace.out_path,
                    check=ctx.check,
                    spec_abs=ctx.spec_abs,
                ),
                cwd=workspace.cwd_dir,
                env=workspace.env,
                timeout_seconds=remaining,
            )
            async with ctx.runner.start(quint_request) as quint_proc:
                supervised = await _supervise_quint_with_server(
                    quint_proc=quint_proc,
                    server=server,
                    port=port,
                    deadline=ctx.deadline,
                )

        if (
            supervised.server_died
            or supervised.server_lost_port
            or supervised.proc is None
            or supervised.proc.timed_out
            or supervised.proc.returncode < 0
        ):
            return supervised
        parsed = parse_quint_verify_output(supervised.proc.returncode, workspace.out_path)
        return _AttemptOutcome(proc=supervised.proc, parsed=parsed)


@dataclass(frozen=True)
class _AttemptMeta:
    """Per-attempt execution context for constructing a `VerifyCheckResult`."""

    port: int | None
    attempts: int
    proc: ProcessResult | None = None
    has_trace: bool = False
    witness_reached: bool = False


def _make_check_result(
    *,
    check: VerifyCheckSpec,
    outcome: VerifyOutcome,
    raw_status: QuintVerifyStatus,
    detail: str | None,
    meta: _AttemptMeta,
) -> VerifyCheckResult:
    """Build a uniform `VerifyCheckResult` for any verification check run."""
    return VerifyCheckResult(
        check_id=check.check_id,
        kind=check.kind,
        instance=check.instance.name,
        spec=check.instance.spec,
        main=check.instance.main,
        outcome=outcome,
        raw_status=raw_status,
        target=check.target,
        invariants=check.invariants,
        detail=detail,
        returncode=None if meta.proc is None else meta.proc.returncode,
        port=meta.port,
        attempts=meta.attempts,
        stdout="" if meta.proc is None else meta.proc.stdout,
        stderr="" if meta.proc is None else meta.proc.stderr,
        has_trace=meta.has_trace,
        witness_reached=meta.witness_reached if check.kind is VerifyCheckKind.WITNESS else None,
    )


def _interpret_attempt(
    *,
    check: VerifyCheckSpec,
    port: int,
    attempt: int,
    attempt_outcome: _AttemptOutcome,
) -> VerifyCheckResult:
    """Convert a non-retrying `_AttemptOutcome` into a uniform `VerifyCheckResult`."""
    timeout_seconds = check.instance.timeout_seconds
    if attempt_outcome.server_timed_out:
        return _make_check_result(
            check=check,
            outcome=VerifyOutcome.TOOL_ERROR,
            raw_status=QuintVerifyStatus.TOOL_ERROR,
            detail=f"tool error: Apalache server timed out after {timeout_seconds:g}s",
            meta=_AttemptMeta(port=port, attempts=attempt),
        )

    proc = attempt_outcome.proc
    assert proc is not None  # noqa: S101  Non-server-timeout paths always carry a ProcessResult.
    server_detail = _server_failure_detail(attempt_outcome, proc=proc, port=port)
    if server_detail is not None:
        return _make_check_result(
            check=check,
            outcome=VerifyOutcome.TOOL_ERROR,
            raw_status=QuintVerifyStatus.TOOL_ERROR,
            detail=server_detail,
            meta=_AttemptMeta(port=port, attempts=attempt, proc=proc),
        )

    if proc.timed_out:
        return _make_check_result(
            check=check,
            outcome=VerifyOutcome.TOOL_ERROR,
            raw_status=QuintVerifyStatus.TOOL_ERROR,
            detail=f"tool error: quint verify timed out after {timeout_seconds:g}s",
            meta=_AttemptMeta(port=port, attempts=attempt, proc=proc),
        )

    if proc.returncode < 0:
        sig_desc = describe_signal(-proc.returncode)
        return _make_check_result(
            check=check,
            outcome=VerifyOutcome.TOOL_ERROR,
            raw_status=QuintVerifyStatus.TOOL_ERROR,
            detail=f"tool error: quint terminated by {sig_desc}",
            meta=_AttemptMeta(port=port, attempts=attempt, proc=proc),
        )

    parsed = attempt_outcome.parsed
    assert parsed is not None  # noqa: S101  Completed quint run always parses `--out`.
    outcome, detail = check.classifier(parsed)
    witness_reached = (
        check.kind is VerifyCheckKind.WITNESS
        and check.target is not None
        and check.target in parsed.reached
    )
    return _make_check_result(
        check=check,
        outcome=outcome,
        raw_status=parsed.status,
        detail=detail,
        meta=_AttemptMeta(
            port=port,
            attempts=attempt,
            proc=proc,
            has_trace=parsed.has_trace,
            witness_reached=witness_reached,
        ),
    )


def _server_failure_detail(
    attempt_outcome: _AttemptOutcome,
    *,
    proc: ProcessResult,
    port: int,
) -> str | None:
    """Return a diagnostic message when the owned server failed before or during verify."""
    if attempt_outcome.server_failed:
        return (
            f"tool error: Apalache server exited {proc.returncode} before listening on port {port}"
        )
    if attempt_outcome.server_died:
        return (
            f"tool error: Apalache server exited {proc.returncode} "
            f"during verification on port {port}"
        )
    if attempt_outcome.server_lost_port:
        return f"tool error: Apalache server lost ownership of port {port} during verification"
    return None


async def run_verify_check(  # noqa: PLR0913  Explicit injected seams plus optional CommandContext.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    check: VerifyCheckSpec,
    runner: AsyncProcessRunnerProtocol,
    port_allocator: PortAllocator,
    command_ctx: CommandContext | None = None,
) -> VerifyCheckResult:
    """Run Apalache verification for one check spec with owned server, retries, and deadline."""
    ctx_cm = (
        command_ctx.check_context(check.check_id)
        if command_ctx is not None
        else contextlib.nullcontext()
    )
    with ctx_cm:
        result = await _run_verify_check_attempts(
            toolchain=toolchain,
            project_root=project_root,
            check=check,
            runner=runner,
            port_allocator=port_allocator,
        )
        if command_ctx is not None:
            await command_ctx.settle_signals()
        return result


async def _run_verify_check_attempts(
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    check: VerifyCheckSpec,
    runner: AsyncProcessRunnerProtocol,
    port_allocator: PortAllocator,
) -> VerifyCheckResult:
    """Execute bounded port-retry attempts for one check spec within its deadline."""
    timeout_seconds = check.instance.timeout_seconds
    deadline = _current_time() + timeout_seconds
    ctx = _InstanceContext(
        toolchain=toolchain,
        check=check,
        spec_abs=normalize_path(project_root / check.instance.spec),
        deadline=deadline,
        runner=runner,
    )
    max_attempts = max(1, toolchain.max_port_attempts)

    for attempt in range(1, max_attempts + 1):
        try:
            port = port_allocator.allocate()
        except OSError as exc:
            return _make_check_result(
                check=check,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=f"tool error: port allocation failed: {exc}",
                meta=_AttemptMeta(port=None, attempts=attempt),
            )

        try:
            attempt_outcome = await _run_verify_attempt(ctx, port=port)
        except _WorkspaceSetupError as exc:
            return _make_check_result(
                check=check,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=f"tool error: temporary workspace setup failed: {exc}",
                meta=_AttemptMeta(port=port, attempts=attempt),
            )
        except ToolExecutionError as exc:
            return _make_check_result(
                check=check,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=f"tool error: {exc}",
                meta=_AttemptMeta(port=port, attempts=attempt),
            )

        if attempt_outcome.bind_conflict:
            if deadline - _current_time() <= 0:
                return _make_check_result(
                    check=check,
                    outcome=VerifyOutcome.TOOL_ERROR,
                    raw_status=QuintVerifyStatus.TOOL_ERROR,
                    detail=f"tool error: verification timed out after {timeout_seconds:g}s",
                    meta=_AttemptMeta(port=port, attempts=attempt, proc=attempt_outcome.proc),
                )
            if attempt < max_attempts:
                continue
            return _make_check_result(
                check=check,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=(
                    f"tool error: Apalache server failed to bind a port after {attempt} attempt(s)"
                ),
                meta=_AttemptMeta(port=port, attempts=attempt, proc=attempt_outcome.proc),
            )

        return _interpret_attempt(
            check=check,
            port=port,
            attempt=attempt,
            attempt_outcome=attempt_outcome,
        )

    msg = "unreachable: run_verify_check loop exited without returning"  # pragma: no cover
    raise AssertionError(msg)  # pragma: no cover


async def verify_instance(  # noqa: PLR0913  Explicit injected seams plus optional CommandContext.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    runner: AsyncProcessRunnerProtocol,
    port_allocator: PortAllocator,
    command_ctx: CommandContext | None = None,
) -> VerifyCheckResult:
    """Run Apalache verification for one configured instance with owned server and deadline."""
    return await run_verify_check(
        toolchain=toolchain,
        project_root=project_root,
        check=instance_check_spec(instance),
        runner=runner,
        port_allocator=port_allocator,
        command_ctx=command_ctx,
    )


def instance_check_spec(
    instance: VerifyInstanceConfig,
    *,
    check_id: str | None = None,
) -> VerifyCheckSpec:
    """Describe checking `instance`'s invariants, under `check_id` (default `instance:<name>`).

    Callers that run an instance-shaped check under their own id (such as mutants) pass it
    here so cancellation and results name the active check.
    """
    return VerifyCheckSpec(
        check_id=instance_check_id(instance.name) if check_id is None else check_id,
        kind=VerifyCheckKind.INSTANCE,
        instance=instance,
        property_flags=(f"--invariant={','.join(instance.invariants)}",),
        classifier=classify_instance_outcome,
        target=None,
        invariants=instance.invariants,
    )


async def verify_canary(  # noqa: PLR0913  Explicit injected seams plus optional CommandContext.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    runner: AsyncProcessRunnerProtocol,
    port_allocator: PortAllocator,
    command_ctx: CommandContext | None = None,
) -> VerifyCheckResult:
    """Run the single-property canary check for one configured instance."""
    canary = instance.canary
    return await run_verify_check(
        toolchain=toolchain,
        project_root=project_root,
        check=VerifyCheckSpec(
            check_id=canary_check_id(instance.name, canary),
            kind=VerifyCheckKind.CANARY,
            instance=instance,
            property_flags=(f"--invariant={canary}",),
            classifier=lambda parsed: classify_canary_outcome(parsed, canary=canary),
            target=canary,
            invariants=(canary,),
        ),
        runner=runner,
        port_allocator=port_allocator,
        command_ctx=command_ctx,
    )


@dataclass(frozen=True)
class WitnessTarget:
    """Pairs a verify instance with one explicit witness observation name."""

    instance: VerifyInstanceConfig
    witness: str


async def verify_witness(  # noqa: PLR0913  Explicit injected seams plus optional CommandContext.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    target: WitnessTarget,
    runner: AsyncProcessRunnerProtocol,
    port_allocator: PortAllocator,
    command_ctx: CommandContext | None = None,
) -> VerifyCheckResult:
    """Run a single-property witness observation check for one configured instance."""
    witness = target.witness
    return await run_verify_check(
        toolchain=toolchain,
        project_root=project_root,
        check=VerifyCheckSpec(
            check_id=witness_check_id(target.instance.name, witness),
            kind=VerifyCheckKind.WITNESS,
            instance=target.instance,
            property_flags=("--no-invariant", f"--observation={witness}"),
            classifier=lambda parsed: classify_witness_outcome(parsed, witness=witness),
            target=witness,
            invariants=(),
        ),
        runner=runner,
        port_allocator=port_allocator,
        command_ctx=command_ctx,
    )


async def verify_instance_checks(  # noqa: PLR0913  Explicit seams plus optional CommandContext.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    runner: AsyncProcessRunnerProtocol,
    port_allocator: PortAllocator,
    command_ctx: CommandContext | None = None,
) -> tuple[VerifyCheckResult, ...]:
    """Run the instance, canary, and every configured witness check for one instance."""
    results = [
        await verify_instance(
            toolchain=toolchain,
            project_root=project_root,
            instance=instance,
            runner=runner,
            port_allocator=port_allocator,
            command_ctx=command_ctx,
        ),
        await verify_canary(
            toolchain=toolchain,
            project_root=project_root,
            instance=instance,
            runner=runner,
            port_allocator=port_allocator,
            command_ctx=command_ctx,
        ),
    ]
    results.extend(
        [
            await verify_witness(
                toolchain=toolchain,
                project_root=project_root,
                target=WitnessTarget(instance=instance, witness=witness),
                runner=runner,
                port_allocator=port_allocator,
                command_ctx=command_ctx,
            )
            for witness in instance.witnesses
        ]
    )
    return tuple(results)
