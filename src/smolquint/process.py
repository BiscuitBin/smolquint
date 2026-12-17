# Copyright 2026 Steven Cutting
"""Process-runner seam with scope-owned process groups on AnyIO (decisions 0015, 0024)."""

import contextlib
import os
import signal
import socket
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import IO, Protocol

import anyio
import anyio.abc
import anyio.lowlevel
import anyio.to_thread

from smolquint.errors import ToolExecutionError

DEFAULT_TERMINATE_GRACE_SECONDS = 2.0
_KILL_WAIT_SECONDS = 3.0
_LSOF_BIN = "/usr/sbin/lsof"
_LSOF_TIMEOUT_SECONDS = 2.0
_LSOF_TERMINATE_GRACE_SECONDS = 0.2
_PROC_ROOT = Path("/proc")
_PROC_NET_LISTEN_STATE = "0A"
_PROC_NET_MIN_FIELDS = 10


class StdioMode(StrEnum):
    """How a child process's standard streams are connected."""

    CAPTURE = "capture"
    INHERIT = "inherit"


@dataclass(frozen=True)
class ProcessRequest:
    """Specification of a single child process invocation.

    `timeout_seconds` applies to `ProcessRunner.run`; callers of `start` own their deadlines.
    """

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


class PortAllocator(Protocol):
    """Seam for allocating an ephemeral loopback TCP port for an Apalache server."""

    def allocate(self) -> int:
        """Return a currently unbound TCP port on 127.0.0.1."""


class LoopbackPortAllocator:
    """Production port allocator using an OS-assigned TCP bind on 127.0.0.1."""

    def allocate(self) -> int:
        """Bind an ephemeral TCP socket on 127.0.0.1 and return its assigned port."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port: int = sock.getsockname()[1]
            return port


class ManagedProcess(Protocol):
    """Handle for a child process group owned by a `ProcessRunner.start` scope."""

    @property
    def pid(self) -> int:
        """Return the child's PID, which is also its process-group ID."""

    @property
    def returncode(self) -> int | None:
        """Return the exit code once the child has exited, or None while it is running."""

    async def wait(self) -> int:
        """Wait until the child exits and return its exit code."""

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Deliver `sig` to the child's whole process group."""

    async def owns_tcp_port(self, port: int) -> bool:
        """Return True iff the running child's group owns a TCP LISTEN socket on `port`."""

    async def terminate(self) -> ProcessResult:
        """Stop the process group and return its captured output; repeat calls are no-ops."""


class ProcessRunner(Protocol):
    """Seam for executing one-shot and scope-owned external processes."""

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Execute `request` and return its exit code and (when captured) output."""

    def start(self, request: ProcessRequest) -> AbstractAsyncContextManager[ManagedProcess]:
        """Start `request` and stop its whole process group when the scope exits."""


def _signal_process_group(pgid: int, sig: int) -> None:
    """Send `sig` to process group `pgid`, ignoring processes that have already exited.

    macOS reports EPERM rather than ESRCH when the group holds only zombies, so both mean gone.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _linux_listening_sockets(port: int, proc_root: Path) -> set[str]:
    """Return `socket:[inode]` names listening on TCP `port` from `/proc/net/tcp{,6}`."""
    port_hex = f"{port:04X}"
    sockets: set[str] = set()
    for table in ("tcp", "tcp6"):
        try:
            lines = (proc_root / "net" / table).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            fields = line.split()
            if len(fields) < _PROC_NET_MIN_FIELDS or fields[3] != _PROC_NET_LISTEN_STATE:
                continue
            if fields[1].rpartition(":")[2].upper() == port_hex and fields[9] != "0":
                sockets.add(f"socket:[{fields[9]}]")
    return sockets


def _proc_entry_holds_socket(proc_entry: Path, pgid: int, sockets: set[str]) -> bool:
    """Return True iff `/proc/<pid>` belongs to `pgid` and holds one of `sockets`."""
    try:
        if os.getpgid(int(proc_entry.name)) != pgid:
            return False
        fd_entries = list((proc_entry / "fd").iterdir())
    except OSError:
        return False
    for fd_path in fd_entries:
        with contextlib.suppress(OSError):
            if str(fd_path.readlink()) in sockets:
                return True
    return False


def _linux_group_owns_tcp_port(pgid: int, port: int, proc_root: Path) -> bool:
    """Check `/proc` for a TCP listener on `port` held by a process in group `pgid`."""
    sockets = _linux_listening_sockets(port, proc_root)
    if not sockets:
        return False
    return any(
        entry.name.isdigit() and _proc_entry_holds_socket(entry, pgid, sockets)
        for entry in proc_root.iterdir()
    )


async def _lsof_group_owns_tcp_port(pgid: int, port: int, runner: ProcessRunner) -> bool:
    """Ask `lsof` (macOS has no `/proc`) whether a process in `pgid` listens on `port`."""
    result = await runner.run(
        ProcessRequest(
            argv=(_LSOF_BIN, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"),
            timeout_seconds=_LSOF_TIMEOUT_SECONDS,
        )
    )
    for line in result.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            with contextlib.suppress(OSError):
                if os.getpgid(int(line[1:])) == pgid:
                    return True
    return False


async def group_owns_tcp_port(
    pgid: int,
    port: int,
    *,
    runner: ProcessRunner | None = None,
    proc_root: Path = _PROC_ROOT,
) -> bool:
    """Return True iff a process in group `pgid` owns a TCP LISTEN socket on `port`."""
    if (proc_root / "net" / "tcp").is_file():
        return await anyio.to_thread.run_sync(_linux_group_owns_tcp_port, pgid, port, proc_root)
    if runner is None:
        runner = AnyioProcessRunner(terminate_grace_seconds=_LSOF_TERMINATE_GRACE_SECONDS)
    return await _lsof_group_owns_tcp_port(pgid, port, runner)


def _read_output(stream: IO[str] | None) -> str:
    """Return everything a stopped child wrote to its capture file."""
    if stream is None:
        return ""
    stream.seek(0)
    return stream.read()


class _AnyioManagedProcess:
    """Child process group yielded by `AnyioProcessRunner.start`."""

    def __init__(
        self,
        proc: anyio.abc.Process,
        *,
        stdout: IO[str] | None,
        stderr: IO[str] | None,
        grace_seconds: float,
    ) -> None:
        self._proc = proc
        self._stdout = stdout
        self._stderr = stderr
        self._grace_seconds = grace_seconds
        self._result: ProcessResult | None = None

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    async def wait(self) -> int:
        return await self._proc.wait()

    def send_signal(self, sig: signal.Signals | int) -> None:
        if self._result is None:
            _signal_process_group(self.pid, sig)

    async def owns_tcp_port(self, port: int) -> bool:
        return self.returncode is None and await group_owns_tcp_port(self.pid, port)

    async def terminate(self) -> ProcessResult:
        """Stop the group: SIGTERM, up to the grace period for the child, then SIGKILL.

        AnyIO signals only the process it started, and Quint runs its evaluator as a separate
        process, so this signals the whole group. Cancelling the caller does not interrupt it.
        """
        if self._result is not None:
            return self._result
        with anyio.move_on_after(self._grace_seconds + _KILL_WAIT_SECONDS, shield=True):
            if self.returncode is None:
                _signal_process_group(self.pid, signal.SIGTERM)
                with anyio.move_on_after(self._grace_seconds):
                    await self._proc.wait()
            _signal_process_group(self.pid, signal.SIGKILL)
            await self._proc.wait()
        self._result = ProcessResult(
            returncode=-1 if self.returncode is None else self.returncode,
            stdout=_read_output(self._stdout),
            stderr=_read_output(self._stderr),
        )
        return self._result


class AnyioProcessRunner:
    """Production process runner that owns each child's whole process group."""

    def __init__(
        self,
        *,
        terminate_grace_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
    ) -> None:
        """Configure how long a child may take to exit after SIGTERM before SIGKILL."""
        self._terminate_grace_seconds = terminate_grace_seconds

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Run `request` to completion or its timeout, then stop anything left in its group."""
        async with self.start(request) as proc:
            with anyio.move_on_after(request.timeout_seconds) as scope:
                await proc.wait()
            result = await proc.terminate()
        return replace(result, timed_out=scope.cancelled_caught)

    @contextlib.asynccontextmanager
    async def start(self, request: ProcessRequest) -> AsyncIterator[ManagedProcess]:
        """Start `request` in its own session and stop its whole group when the scope exits."""
        if not request.argv:
            msg = "Cannot start a process with an empty command"
            raise ToolExecutionError(msg)

        await anyio.lowlevel.checkpoint()
        stdin: IO[bytes] | None = None
        stdout: IO[str] | None = None
        stderr: IO[str] | None = None
        with contextlib.ExitStack() as files:
            try:
                if request.stdio is StdioMode.INHERIT:
                    sys.stdout.flush()
                    sys.stderr.flush()
                else:
                    stdin = files.enter_context(Path(os.devnull).open("rb"))  # noqa: ASYNC230
                    stdout, stderr = (
                        files.enter_context(
                            tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
                        )
                        for _ in range(2)
                    )
                # Shielded so a cancellation mid-spawn cannot lose track of a started child.
                with anyio.CancelScope(shield=True):
                    proc = await anyio.open_process(
                        list(request.argv),
                        stdin=stdin,
                        stdout=stdout,
                        stderr=stderr,
                        cwd=request.cwd,
                        env=request.env,
                        start_new_session=True,
                    )
            except OSError as exc:
                msg = f"Failed to start {request.argv[0]}: {exc}"
                raise ToolExecutionError(msg) from exc

            handle = _AnyioManagedProcess(
                proc,
                stdout=stdout,
                stderr=stderr,
                grace_seconds=self._terminate_grace_seconds,
            )
            try:
                yield handle
            finally:
                await handle.terminate()
