# Copyright 2026 Steven Cutting
"""Apalache verification runner, `--out` parser, and result model (decisions 0011, 0019, 0020)."""

import contextlib
import json
import signal
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import FrameType

from smolquint.config import VerifyInstanceConfig
from smolquint.errors import ToolExecutionError
from smolquint.process import PortAllocator, ProcessRequest, ProcessResult, ProcessRunner
from smolquint.quint import build_quint_env, describe_signal, normalize_path

VERIFY_EXIT_OK = 0
VERIFY_EXIT_VIOLATION = 1
VERIFY_EXIT_TOOL_ERROR = 3

DEFAULT_MAX_PORT_ATTEMPTS = 3
APALACHE_BACKEND = "apalache"
_QUINT_HOME_RO_MODE = 0o555
_QUINT_HOME_RW_MODE = 0o755


class VerifyCheckKind(StrEnum):
    """Kind of verification check executed by `smolquint verify`.

    Follow-up tickets add `CANARY`, `WITNESS`, and `MUTANT` without reshaping
    `VerifyCheckResult` or `VerifyReport`.
    """

    INSTANCE = "instance"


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


class VerifyInterruptedError(BaseException):
    """Internal signal-triggered interruption allowing clean process-group teardown."""

    def __init__(self, signal_name: str) -> None:
        """Record the interrupting signal name."""
        self.signal_name = signal_name
        super().__init__(f"Verification interrupted by {signal_name}.")


@contextlib.contextmanager
def handle_sigterm_as_interrupt() -> Iterator[None]:
    """Convert SIGTERM on the main thread into VerifyInterruptedError so cleanup unwinds."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigterm(_signum: int, _frame: FrameType | None) -> None:
        sig_name = "SIGTERM"
        raise VerifyInterruptedError(sig_name)

    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@dataclass(frozen=True)
class VerifyToolchain:
    """Resolved, verified Quint, Temurin JRE, and Apalache locations for verification runs."""

    quint_binary: Path
    java_bin_dir: Path
    apalache_tree: Path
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
            return ParsedQuintVerify(
                status=QuintVerifyStatus.VIOLATION,
                detail=message,
                has_trace=has_trace,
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

    has_trace = raw.get("trace") is not None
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


def _build_verify_argv(
    *,
    toolchain: VerifyToolchain,
    port: int,
    out_path: Path,
    instance: VerifyInstanceConfig,
    spec_abs: str,
) -> tuple[str, ...]:
    """Construct the exact `quint verify` command line for one instance attempt."""
    return (
        normalize_path(toolchain.quint_binary),
        "verify",
        f"--backend={APALACHE_BACKEND}",
        f"--apalache-version={toolchain.apalache_version}",
        f"--server-endpoint=127.0.0.1:{port}",
        f"--out={normalize_path(out_path)}",
        f"--main={instance.main}",
        f"--init={instance.init}",
        f"--step={instance.step}",
        f"--max-steps={instance.max_steps}",
        f"--invariant={','.join(instance.invariants)}",
        spec_abs,
    )


def _run_verify_attempt(
    *,
    toolchain: VerifyToolchain,
    port: int,
    instance: VerifyInstanceConfig,
    spec_abs: str,
    runner: ProcessRunner,
) -> tuple[ProcessResult, ParsedQuintVerify | None]:
    """Run one isolated `quint verify` attempt and parse its `--out` file before cleanup."""
    with tempfile.TemporaryDirectory(prefix="smolquint-verify-") as scratch:
        scratch_root = Path(scratch)
        home_dir = scratch_root / "home"
        tmp_dir = scratch_root / "tmp"
        cwd_dir = scratch_root / "cwd"
        quint_home = scratch_root / "quint_home"
        home_dir.mkdir()
        tmp_dir.mkdir()
        cwd_dir.mkdir()
        quint_home.mkdir()
        (quint_home / f"apalache-dist-{toolchain.apalache_version}").symlink_to(
            toolchain.apalache_tree.resolve()
        )
        quint_home.chmod(_QUINT_HOME_RO_MODE)

        out_path = scratch_root / "report.json"
        env = build_quint_env(
            home_dir=home_dir,
            tmp_dir=tmp_dir,
            quint_home=quint_home,
            extra_path_entries=(toolchain.java_bin_dir,),
        )
        request = ProcessRequest(
            argv=_build_verify_argv(
                toolchain=toolchain,
                port=port,
                out_path=out_path,
                instance=instance,
                spec_abs=spec_abs,
            ),
            cwd=cwd_dir.resolve(),
            env=env,
            timeout_seconds=instance.timeout_seconds,
        )
        try:
            proc_result = runner.run(request)
            if proc_result.timed_out or proc_result.returncode < 0:
                return proc_result, None
            return proc_result, parse_quint_verify_output(proc_result.returncode, out_path)
        finally:
            with contextlib.suppress(OSError):
                quint_home.chmod(_QUINT_HOME_RW_MODE)


@dataclass(frozen=True)
class _AttemptMeta:
    """Per-attempt execution context for constructing a `VerifyCheckResult`."""

    port: int
    attempts: int
    proc: ProcessResult | None = None
    has_trace: bool = False


def _make_check_result(
    *,
    instance: VerifyInstanceConfig,
    outcome: VerifyOutcome,
    raw_status: QuintVerifyStatus,
    detail: str | None,
    meta: _AttemptMeta,
) -> VerifyCheckResult:
    """Build a uniform `VerifyCheckResult` for an instance verification run."""
    return VerifyCheckResult(
        check_id=instance_check_id(instance.name),
        kind=VerifyCheckKind.INSTANCE,
        instance=instance.name,
        spec=instance.spec,
        main=instance.main,
        outcome=outcome,
        raw_status=raw_status,
        target=None,
        invariants=instance.invariants,
        detail=detail,
        returncode=None if meta.proc is None else meta.proc.returncode,
        port=meta.port,
        attempts=meta.attempts,
        stdout="" if meta.proc is None else meta.proc.stdout,
        stderr="" if meta.proc is None else meta.proc.stderr,
        has_trace=meta.has_trace,
    )


def verify_instance(
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    runner: ProcessRunner,
    port_allocator: PortAllocator,
) -> VerifyCheckResult:
    """Run Apalache verification for one configured instance with fresh ports and retries."""
    spec_abs = normalize_path(project_root / instance.spec)
    max_attempts = max(1, toolchain.max_port_attempts)

    for attempt in range(1, max_attempts + 1):
        port = port_allocator.allocate()
        try:
            proc, parsed = _run_verify_attempt(
                toolchain=toolchain,
                port=port,
                instance=instance,
                spec_abs=spec_abs,
                runner=runner,
            )
        except ToolExecutionError as exc:
            return _make_check_result(
                instance=instance,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=f"tool error: {exc}",
                meta=_AttemptMeta(port=port, attempts=attempt),
            )

        if proc.timed_out:
            return _make_check_result(
                instance=instance,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=f"tool error: quint verify timed out after {instance.timeout_seconds:g}s",
                meta=_AttemptMeta(port=port, attempts=attempt, proc=proc),
            )

        if proc.returncode < 0:
            sig_desc = describe_signal(-proc.returncode)
            return _make_check_result(
                instance=instance,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=f"tool error: quint terminated by {sig_desc}",
                meta=_AttemptMeta(port=port, attempts=attempt, proc=proc),
            )

        assert parsed is not None  # noqa: S101  Non-timeout non-signal path always parses `--out`.
        if parsed.out_file_missing and proc.returncode > 0:
            if attempt < max_attempts:
                continue
            exhausted_detail = (
                f"tool error: Apalache failed to start or bind port after {attempt} attempt(s) "
                f"(quint exited {proc.returncode} without writing a JSON report)"
            )
            return _make_check_result(
                instance=instance,
                outcome=VerifyOutcome.TOOL_ERROR,
                raw_status=QuintVerifyStatus.TOOL_ERROR,
                detail=exhausted_detail,
                meta=_AttemptMeta(port=port, attempts=attempt, proc=proc),
            )

        outcome, detail = classify_instance_outcome(parsed)
        return _make_check_result(
            instance=instance,
            outcome=outcome,
            raw_status=parsed.status,
            detail=detail,
            meta=_AttemptMeta(port=port, attempts=attempt, proc=proc, has_trace=parsed.has_trace),
        )

    msg = "unreachable: verify_instance loop exited without returning"  # pragma: no cover
    raise AssertionError(msg)  # pragma: no cover
