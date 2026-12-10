# Copyright 2026 Steven Cutting
"""Process-runner seam with session isolation and process-group teardown (decisions 0011, 0015)."""

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import Protocol

from smolquint.errors import ToolExecutionError

DEFAULT_TERMINATE_GRACE_SECONDS = 2.0
DEFAULT_DRAIN_TIMEOUT_SECONDS = 2.0
_POLL_INTERVAL_SECONDS = 0.02
_KILL_WAIT_FLOOR_SECONDS = 1.0
_FORWARDED_SIGNALS: tuple[signal.Signals, ...] = (
    signal.SIGINT,
    signal.SIGTERM,
    signal.SIGHUP,
)
_SignalHandler = Callable[[int, FrameType | None], object] | int | None


class StdioMode(StrEnum):
    """How a child process's standard streams are connected."""

    CAPTURE = "capture"
    INHERIT = "inherit"


@dataclass(frozen=True)
class ProcessRequest:
    """Specification of a single child process invocation."""

    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    timeout_seconds: float | None = None
    stdio: StdioMode = StdioMode.CAPTURE


@dataclass(frozen=True)
class ProcessResult:
    """Captured outcome of a completed or timed-out child process."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class ProcessRunner(Protocol):
    """Seam for executing external tool processes."""

    def run(self, request: ProcessRequest) -> ProcessResult:
        """Execute `request` and return its exit code and (when captured) output."""


def _signal_process_group(pgid: int, sig: int) -> None:
    """Send `sig` to process group `pgid`, ignoring processes that have already exited.

    macOS reports EPERM rather than ESRCH when the group holds only zombies, so both mean gone.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _process_group_alive(pgid: int) -> bool:
    """Return True if at least one process still belongs to process group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _terminate_process_group(
    proc: subprocess.Popen[str] | subprocess.Popen[bytes],
    grace_seconds: float,
) -> None:
    """Stop an entire process group with SIGTERM and escalate to SIGKILL after `grace_seconds`."""
    pgid = proc.pid
    _signal_process_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    while True:
        proc.poll()
        if proc.returncode is not None and not _process_group_alive(pgid):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))

    _signal_process_group(pgid, signal.SIGKILL)
    kill_wait = max(grace_seconds, _KILL_WAIT_FLOOR_SECONDS)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=kill_wait)
    kill_deadline = time.monotonic() + kill_wait
    while _process_group_alive(pgid) and time.monotonic() < kill_deadline:
        time.sleep(_POLL_INTERVAL_SECONDS)


def _drain_pipes_bounded(proc: subprocess.Popen[str], drain_timeout: float) -> tuple[str, str]:
    """Drain remaining pipe output within `drain_timeout`, closing pipes if still held open."""
    try:
        return proc.communicate(timeout=drain_timeout)
    except subprocess.TimeoutExpired:
        _signal_process_group(proc.pid, signal.SIGKILL)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        return "", ""


@contextlib.contextmanager
def _forward_signals_to_group(pgid: int) -> Iterator[None]:
    """Forward SIGINT/SIGTERM/SIGHUP to `pgid` while waiting on an inherited-stdio child."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _forward(signum: int, _frame: FrameType | None) -> None:
        _signal_process_group(pgid, signum)

    previous: list[tuple[signal.Signals, _SignalHandler]] = []
    try:
        previous.extend((sig, signal.signal(sig, _forward)) for sig in _FORWARDED_SIGNALS)
        yield
    finally:
        for sig, handler in reversed(previous):
            signal.signal(sig, handler)


class SubprocessRunner:
    """Production process runner using `subprocess.Popen` in a dedicated session."""

    def __init__(
        self,
        *,
        terminate_grace_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
        drain_timeout_seconds: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
    ) -> None:
        """Configure the SIGTERM-to-SIGKILL grace window and final pipe drain timeout."""
        self._terminate_grace_seconds = terminate_grace_seconds
        self._drain_timeout_seconds = drain_timeout_seconds

    def _run_captured(
        self,
        request: ProcessRequest,
        env: dict[str, str] | None,
    ) -> ProcessResult:
        """Run `request` capturing UTF-8-decoded stdout/stderr with DEVNULL stdin."""
        try:
            proc = subprocess.Popen(  # noqa: S603  Runs explicit argv without a shell.
                list(request.argv),
                cwd=request.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            msg = f"Failed to start {request.argv[0]}: {exc}"
            raise ToolExecutionError(msg) from exc

        with proc:
            try:
                stdout, stderr = proc.communicate(timeout=request.timeout_seconds)
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc, self._terminate_grace_seconds)
                stdout, stderr = _drain_pipes_bounded(proc, self._drain_timeout_seconds)
                return ProcessResult(
                    returncode=proc.returncode if proc.returncode is not None else -1,
                    stdout=stdout,
                    stderr=stderr,
                    timed_out=True,
                )
            except BaseException:
                _terminate_process_group(proc, self._terminate_grace_seconds)
                raise
            finally:
                if _process_group_alive(proc.pid):
                    _terminate_process_group(proc, self._terminate_grace_seconds)

        return ProcessResult(
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
        )

    def _run_inherited(
        self,
        request: ProcessRequest,
        env: dict[str, str] | None,
    ) -> ProcessResult:
        """Run `request` passing stdin/stdout/stderr directly through byte for byte."""
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            proc = subprocess.Popen(  # noqa: S603  Runs explicit argv without a shell.
                list(request.argv),
                cwd=request.cwd,
                env=env,
                stdin=None,
                stdout=None,
                stderr=None,
                start_new_session=True,
            )
        except OSError as exc:
            msg = f"Failed to start {request.argv[0]}: {exc}"
            raise ToolExecutionError(msg) from exc

        with proc:
            try:
                with _forward_signals_to_group(proc.pid):
                    returncode = proc.wait(timeout=request.timeout_seconds)
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc, self._terminate_grace_seconds)
                return ProcessResult(
                    returncode=proc.returncode if proc.returncode is not None else -1,
                    stdout="",
                    stderr="",
                    timed_out=True,
                )
            except BaseException:
                _terminate_process_group(proc, self._terminate_grace_seconds)
                raise
            finally:
                if _process_group_alive(proc.pid):
                    _terminate_process_group(proc, self._terminate_grace_seconds)

        return ProcessResult(
            returncode=returncode,
            stdout="",
            stderr="",
            timed_out=False,
        )

    def run(self, request: ProcessRequest) -> ProcessResult:
        """Run `request` without a shell, isolating its session and tearing down its group."""
        if not request.argv:
            msg = "Cannot run a process with an empty command"
            raise ToolExecutionError(msg)

        env = None if request.env is None else dict(request.env)
        if request.stdio is StdioMode.INHERIT:
            return self._run_inherited(request, env)
        return self._run_captured(request, env)
