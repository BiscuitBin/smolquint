# Copyright 2026 Steven Cutting
"""Process-runner seam with session isolation and process-group teardown (decisions 0011, 0015)."""

import contextlib
import os
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from smolquint.errors import ToolExecutionError

DEFAULT_TERMINATE_GRACE_SECONDS = 2.0


@dataclass(frozen=True)
class ProcessRequest:
    """Specification of a single child process invocation."""

    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    timeout_seconds: float | None = None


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
        """Execute `request` and return its captured exit code and output."""


def _signal_process_group(pgid: int, sig: int) -> None:
    """Send `sig` to process group `pgid`, ignoring processes that have already exited."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, sig)


def _terminate_process_group(proc: subprocess.Popen[str], grace_seconds: float) -> None:
    """Stop a process group with SIGTERM and escalate to SIGKILL after `grace_seconds`."""
    _signal_process_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        _signal_process_group(proc.pid, signal.SIGKILL)
        proc.wait()


class SubprocessRunner:
    """Production process runner using `subprocess.Popen` in a dedicated session."""

    def __init__(
        self,
        *,
        terminate_grace_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
    ) -> None:
        """Configure the SIGTERM-to-SIGKILL grace window for timed-out process groups."""
        self._terminate_grace_seconds = terminate_grace_seconds

    def run(self, request: ProcessRequest) -> ProcessResult:
        """Run `request` without a shell, isolating its session and tearing down its group."""
        if not request.argv:
            msg = "Cannot run a process with an empty command"
            raise ToolExecutionError(msg)

        env = None if request.env is None else dict(request.env)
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
                stdout, stderr = proc.communicate()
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
                _signal_process_group(proc.pid, signal.SIGTERM)

        return ProcessResult(
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
        )
