# Copyright 2026 Steven Cutting
"""Process-runner seam with scope-owned process groups on AnyIO (decisions 0015, 0024, 0026)."""

import contextlib
import functools
import math
import os
import signal
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Protocol

import anyio
import anyio.abc

from smolquint.errors import ToolExecutionError

DEFAULT_TERMINATE_GRACE_SECONDS = 2.0
DEFAULT_DRAIN_TIMEOUT_SECONDS = 2.0
DEFAULT_SPAWN_TIMEOUT_SECONDS = 10.0
DEFAULT_THREAD_LIMITER_TOKENS = 4
_POLL_INTERVAL_SECONDS = 0.02
_KILL_WAIT_FLOOR_SECONDS = 1.0
_CLOSE_TIMEOUT_SECONDS = 1.0
_LSOF_BIN = "/usr/sbin/lsof"
_LSOF_TIMEOUT_SECONDS = 2.0
_LSOF_TERMINATE_GRACE_SECONDS = 0.2
_LSOF_DRAIN_TIMEOUT_SECONDS = 0.2
_PROC_ROOT = Path("/proc")
_PROC_NET_FILES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
_PROC_NET_LISTEN_STATE = "0A"
_PROC_NET_MIN_FIELDS = 10

_PortChecker = Callable[..., Coroutine[Any, Any, bool]]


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
    drain_completed: bool = True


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


class _SpawnTimeoutError(ToolExecutionError):
    """Internal subclass distinguishing registration-shield timeout from OS launch failure."""


def _validate_positive_finite(name: str, value: float) -> float:
    """Validate that a timeout configuration value is finite and strictly positive."""
    if not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a positive finite number, got {value!r}"
        raise ValueError(msg)
    return value


def _validate_limiter_tokens(tokens: int) -> int:
    """Validate that the worker-thread capacity limiter token count is a positive integer."""
    if isinstance(tokens, bool) or tokens < 1:
        msg = f"thread_limiter_tokens must be a positive integer, got {tokens!r}"
        raise ValueError(msg)
    return tokens


async def _cancel_checkpoint() -> None:
    """Yield a cancellation checkpoint without touching forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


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


def _teardown_budget(grace_seconds: float) -> float:
    """Return the finite shield budget covering SIGTERM grace, SIGKILL wait, and closure."""
    kill_wait = max(grace_seconds, _KILL_WAIT_FLOOR_SECONDS)
    budget = grace_seconds + kill_wait + _CLOSE_TIMEOUT_SECONDS
    if not math.isfinite(budget):
        msg = f"terminate_grace_seconds produces a non-finite teardown budget: {grace_seconds!r}"
        raise ValueError(msg)
    return budget


def _remaining_budget(deadline: float) -> float:
    """Return remaining non-negative seconds until `deadline` on AnyIO's monotonic clock."""
    return max(0.0, deadline - anyio.current_time())


def _decode_captured_text(data: bytes | bytearray) -> str:
    """Decode UTF-8 bytes with universal-newline translation matching `Popen(..., text=True)`."""
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _open_devnull() -> IO[bytes]:
    """Open `os.devnull` for read-only child stdin without importing banned `subprocess`."""
    return Path(os.devnull).open("rb")


def _open_capture_files() -> tuple[IO[bytes], IO[bytes]]:
    """Open binary temp capture files for stdout and stderr, closing the first on OSError."""
    stdout_file: IO[bytes] | None = None
    try:
        stdout_file = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115  Owned by process handle.
        stderr_file = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115  Owned by process handle.
    except OSError:
        if stdout_file is not None:
            with contextlib.suppress(OSError):
                stdout_file.close()
        raise
    return stdout_file, stderr_file


def _close_quietly(stream: IO[bytes] | None) -> None:
    """Close an open binary file handle if present, suppressing close errors."""
    if stream is not None:
        with contextlib.suppress(OSError):
            stream.close()


def _read_temp_output(stream: IO[bytes] | None) -> str:
    """Read UTF-8 text from an optional temporary capture file without closing it."""
    if stream is None:
        return ""
    stream.seek(0)
    return stream.read().decode("utf-8", errors="replace")


def _read_capture_pair(
    stdout_file: IO[bytes] | None,
    stderr_file: IO[bytes] | None,
) -> tuple[str, str]:
    """Read full UTF-8 text from both optional capture files (seeking to 0) without closing."""
    return _read_temp_output(stdout_file), _read_temp_output(stderr_file)


async def _close_process_streams(proc: anyio.abc.Process, *, deadline: float) -> None:
    """Close any piped stdin/stdout/stderr streams on `proc` within remaining `deadline`."""
    with anyio.move_on_after(min(_CLOSE_TIMEOUT_SECONDS, _remaining_budget(deadline))):
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(
                    OSError,
                    anyio.ClosedResourceError,
                    anyio.BrokenResourceError,
                ):
                    await stream.aclose()


async def _close_process_bounded(proc: anyio.abc.Process, *, deadline: float) -> None:
    """Close streams boundedly and call `proc.aclose()` only after leader reap is confirmed.

    Both AnyIO backends await `self.wait()` inside an un-timed internal shield when `aclose()` is
    cancelled on an un-reaped child, so calling `aclose()` only once `returncode is not None`
    prevents exceeding the teardown budget when a reap notification is delayed.
    """
    await _close_process_streams(proc, deadline=deadline)
    if proc.returncode is not None:
        with anyio.move_on_after(min(_CLOSE_TIMEOUT_SECONDS, _remaining_budget(deadline))):
            await proc.aclose()


async def _terminate_process_group_async(
    proc: anyio.abc.Process,
    *,
    grace_seconds: float,
    deadline: float | None = None,
) -> None:
    """Stop `proc`'s entire process group (SIGTERM -> grace -> SIGKILL) under a bounded shield.

    AnyIO's own `Process.terminate`, `kill`, and `aclose` signal only the leader PID, so
    teardown signals the process group directly via `os.killpg`.
    """
    pgid = proc.pid
    kill_wait = max(grace_seconds, _KILL_WAIT_FLOOR_SECONDS)
    effective_deadline = (
        anyio.current_time() + _teardown_budget(grace_seconds) if deadline is None else deadline
    )
    with anyio.move_on_after(_remaining_budget(effective_deadline), shield=True):
        _signal_process_group(pgid, signal.SIGTERM)
        with anyio.move_on_after(min(grace_seconds, _remaining_budget(effective_deadline))):
            await proc.wait()
            while _process_group_alive(pgid):  # noqa: ASYNC110  POSIX killpg has no event wait.
                await anyio.sleep(_POLL_INTERVAL_SECONDS)

        if proc.returncode is not None and not _process_group_alive(pgid):
            return

        _signal_process_group(pgid, signal.SIGKILL)
        with anyio.move_on_after(min(kill_wait, _remaining_budget(effective_deadline))):
            await proc.wait()
            while _process_group_alive(pgid):  # noqa: ASYNC110  POSIX killpg has no event wait.
                await anyio.sleep(_POLL_INTERVAL_SECONDS)


async def _teardown_and_close_process(
    proc: anyio.abc.Process,
    *,
    grace_seconds: float,
    already_torn_down: bool = False,
    deadline: float | None = None,
) -> None:
    """Tear down `proc`'s process group at most once and close streams under one shared budget."""
    effective_deadline = (
        anyio.current_time() + _teardown_budget(grace_seconds) if deadline is None else deadline
    )
    with anyio.move_on_after(_remaining_budget(effective_deadline), shield=True):
        if not already_torn_down and (proc.returncode is None or _process_group_alive(proc.pid)):
            await _terminate_process_group_async(
                proc,
                grace_seconds=grace_seconds,
                deadline=effective_deadline,
            )
        await _close_process_bounded(proc, deadline=effective_deadline)


async def _drain_stream(
    stream: anyio.abc.ByteReceiveStream | None,
    buffer: bytearray,
    done: anyio.Event,
) -> None:
    """Drain all bytes from `stream` until EOF or closure, then mark `done`."""
    try:
        if stream is None:
            return
        try:
            async for chunk in stream:
                buffer.extend(chunk)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            return
    finally:
        done.set()


async def _spawn_in_session(  # noqa: PLR0913  Explicit spawn options avoid kwargs indirection.
    request: ProcessRequest,
    *,
    stdin_devnull: bool,
    stdout_target: IO[bytes] | None,
    stderr_target: IO[bytes] | None,
    pipe_stdio: bool,
    spawn_timeout_seconds: float,
) -> anyio.abc.Process:
    """Spawn `request` in a new session under a bounded registration shield."""
    await _cancel_checkpoint()
    env = None if request.env is None else dict(request.env)
    devnull: IO[bytes] | None = None
    proc: anyio.abc.Process | None = None
    spawn_error: OSError | None = None
    try:
        if stdin_devnull:
            try:
                devnull = _open_devnull()
            except OSError as exc:
                msg = f"Failed to start {request.argv[0]}: {exc}"
                raise ToolExecutionError(msg) from exc

        # Shield spawn registration with a finite bound so mid-spawn cancellation returns
        # `proc` for full `os.killpg` group teardown instead of leader-only transport close.
        with anyio.move_on_after(spawn_timeout_seconds, shield=True):
            try:
                if pipe_stdio:
                    proc = await anyio.open_process(
                        list(request.argv),
                        stdin=devnull,
                        cwd=request.cwd,
                        env=env,
                        start_new_session=True,
                    )
                else:
                    proc = await anyio.open_process(
                        list(request.argv),
                        stdin=devnull,
                        stdout=stdout_target,
                        stderr=stderr_target,
                        cwd=request.cwd,
                        env=env,
                        start_new_session=True,
                    )
            except OSError as exc:
                spawn_error = exc
    finally:
        _close_quietly(devnull)

    if proc is None:
        # Never mask pending caller cancellation with a spawn error or timeout.
        await _cancel_checkpoint()
        if spawn_error is not None:
            msg = f"Failed to start {request.argv[0]}: {spawn_error}"
            raise ToolExecutionError(msg) from spawn_error
        msg = f"Timed out starting {request.argv[0]}"
        raise _SpawnTimeoutError(msg)
    return proc


def _deadline_expired(deadline: float | None) -> bool:
    """Return True when a monotonic deadline is set and has elapsed."""
    return deadline is not None and time.monotonic() >= deadline


def _linux_listening_socket_inodes(
    port: int,
    *,
    proc_net_files: tuple[Path, ...],
    deadline: float | None = None,
) -> set[str]:
    """Collect socket inodes listening on TCP `port` from `/proc/net/tcp` and `tcp6`."""
    port_hex = f"{port:04X}"
    inodes: set[str] = set()
    for table_path in proc_net_files:
        if _deadline_expired(deadline):
            return set()
        try:
            lines = table_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            fields = line.split()
            if len(fields) < _PROC_NET_MIN_FIELDS or fields[3] != _PROC_NET_LISTEN_STATE:
                continue
            local_addr = fields[1]
            if ":" in local_addr and local_addr.rsplit(":", 1)[1].upper() == port_hex:
                inode = fields[9]
                if inode != "0":
                    inodes.add(inode)
    return inodes


def _proc_entry_owns_socket(
    proc_entry: Path,
    pgid: int,
    target_sockets: set[str],
    *,
    getpgid_fn: Callable[[int], int],
    deadline: float | None = None,
) -> bool:
    """Return True iff `/proc/<pid>` belongs to `pgid` and holds one of `target_sockets`."""
    if _deadline_expired(deadline):
        return False
    try:
        pid = int(proc_entry.name)
        if getpgid_fn(pid) != pgid or _deadline_expired(deadline):
            return False
        fd_entries = list((proc_entry / "fd").iterdir())
    except OSError:
        return False
    for fd_path in fd_entries:
        if _deadline_expired(deadline):
            break
        try:
            if str(fd_path.readlink()) in target_sockets:
                return True
        except OSError:
            continue
    return False


def _try_linux_pgid_owns_tcp_port(  # noqa: PLR0913  Explicit injectable seams and deadline.
    pgid: int,
    port: int,
    *,
    proc_root: Path,
    proc_net_files: tuple[Path, ...] | None,
    getpgid_fn: Callable[[int], int],
    deadline: float | None = None,
) -> bool | None:
    """Inspect Linux `/proc` for a TCP listener owned by `pgid`, or return None if absent."""
    net_files = (
        proc_net_files
        if proc_net_files is not None
        else (
            _PROC_NET_FILES
            if proc_root == _PROC_ROOT
            else (proc_root / "net" / "tcp", proc_root / "net" / "tcp6")
        )
    )
    if not net_files[0].is_file():
        return None
    inodes = (
        set()
        if _deadline_expired(deadline)
        else _linux_listening_socket_inodes(port, proc_net_files=net_files, deadline=deadline)
    )
    if not inodes or _deadline_expired(deadline):
        return False
    target_sockets = {f"socket:[{inode}]" for inode in inodes}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return False
    for entry in entries:
        if _deadline_expired(deadline):
            break
        if entry.name.isdigit() and _proc_entry_owns_socket(
            entry,
            pgid,
            target_sockets,
            getpgid_fn=getpgid_fn,
            deadline=deadline,
        ):
            return True
    return False


class ManagedProcess(Protocol):
    """Handle for a scope-owned long-running child process group."""

    @property
    def pid(self) -> int:
        """Return the child leader process and process-group identifier."""

    @property
    def returncode(self) -> int | None:
        """Return the exit code if exited or terminated, or None while still running."""

    @property
    def result(self) -> ProcessResult | None:
        """Return the captured ProcessResult once torn down and read, or None otherwise."""

    async def wait(self) -> int:
        """Wait until the child leader exits and return its exit code."""

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Deliver `sig` to the child's process group if still active."""

    def process_group_alive(self) -> bool:
        """Return True iff the child leader or any process in its group is still active."""

    async def owns_tcp_port(
        self,
        port: int,
        *,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Return True iff this live process group owns a TCP LISTEN socket on `port`."""

    async def terminate(self) -> ProcessResult:
        """Tear down this process group (SIGTERM -> SIGKILL) and return captured stdio."""


class ProcessRunner(Protocol):
    """Seam for executing one-shot and scope-owned external processes."""

    def thread_limiter(self) -> anyio.CapacityLimiter:
        """Return this runner's lazily created CapacityLimiter inside the active event loop."""

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Execute `request` and return its exit code and (when captured) output."""

    def start(
        self,
        request: ProcessRequest,
    ) -> AbstractAsyncContextManager[ManagedProcess]:
        """Return an async context manager yielding a scope-owned ManagedProcess."""


async def _lsof_pgid_owns_tcp_port(  # noqa: PLR0913  Injectable seams for offline tests.
    pgid: int,
    port: int,
    *,
    timeout_seconds: float | None = None,
    runner: ProcessRunner | None = None,
    lsof_bin: str = _LSOF_BIN,
    getpgid_fn: Callable[[int], int] = os.getpgid,
) -> bool:
    """Run `/usr/sbin/lsof` via AnyIO with full capped wait timeout and short teardown grace."""
    probe_timeout = (
        _LSOF_TIMEOUT_SECONDS
        if timeout_seconds is None
        else min(_LSOF_TIMEOUT_SECONDS, timeout_seconds)
    )
    spawn_timeout = (
        runner.spawn_timeout_seconds
        if isinstance(runner, AnyioProcessRunner)
        else DEFAULT_SPAWN_TIMEOUT_SECONDS
    )

    effective_runner: ProcessRunner = (
        AnyioProcessRunner(
            terminate_grace_seconds=_LSOF_TERMINATE_GRACE_SECONDS,
            drain_timeout_seconds=_LSOF_DRAIN_TIMEOUT_SECONDS,
            spawn_timeout_seconds=spawn_timeout,
        )
        if runner is None or isinstance(runner, AnyioProcessRunner)
        else runner
    )
    request = ProcessRequest(
        argv=(lsof_bin, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"),
        timeout_seconds=probe_timeout,
    )
    try:
        result = await effective_runner.run(request)
    except _SpawnTimeoutError:
        return False
    except ToolExecutionError as exc:
        detail = str(exc.__cause__) if isinstance(exc.__cause__, OSError) else str(exc)
        msg = f"Failed to start {lsof_bin} to inspect port {port}: {detail}"
        raise ToolExecutionError(msg) from exc

    if result.timed_out:
        return False

    for line in result.stdout.splitlines():
        if line.startswith("p"):
            raw_pid = line[1:]
            if raw_pid.isdigit():
                with contextlib.suppress(OSError):
                    if getpgid_fn(int(raw_pid)) == pgid:
                        return True
    return False


async def owns_tcp_port(  # noqa: PLR0913  Injectable seams for Linux /proc and macOS lsof tests.
    pgid: int,
    port: int,
    *,
    timeout_seconds: float | None = None,
    proc_root: Path = _PROC_ROOT,
    proc_net_files: tuple[Path, ...] | None = None,
    runner: ProcessRunner | None = None,
    lsof_bin: str = _LSOF_BIN,
    getpgid_fn: Callable[[int], int] = os.getpgid,
    limiter: anyio.CapacityLimiter | None = None,
) -> bool:
    """Return True iff a process in `pgid` owns a TCP LISTEN socket on `port`.

    Reads `/proc` in a limited worker thread under a monotonic deadline on Linux, and runs
    `/usr/sbin/lsof` with the full capped wait timeout, normal spawn backstop, and short teardown
    grace elsewhere (macOS).
    """
    if timeout_seconds is not None and timeout_seconds <= 0:
        await _cancel_checkpoint()
        return False

    if limiter is not None:
        effective_limiter = limiter
    elif isinstance(runner, AnyioProcessRunner):
        effective_limiter = runner.thread_limiter()
    else:
        effective_limiter = anyio.CapacityLimiter(DEFAULT_THREAD_LIMITER_TOKENS)

    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    linux_result = await anyio.to_thread.run_sync(
        functools.partial(
            _try_linux_pgid_owns_tcp_port,
            pgid,
            port,
            proc_root=proc_root,
            proc_net_files=proc_net_files,
            getpgid_fn=getpgid_fn,
            deadline=deadline,
        ),
        limiter=effective_limiter,
    )
    # Never return a stale result when caller cancellation arrived during the worker scan.
    await _cancel_checkpoint()
    if linux_result is not None:
        return linux_result

    return await _lsof_pgid_owns_tcp_port(
        pgid,
        port,
        timeout_seconds=timeout_seconds,
        runner=runner,
        lsof_bin=lsof_bin,
        getpgid_fn=getpgid_fn,
    )


class _AnyioManagedProcess:
    """Scope-owned long-running child process group backed by AnyIO."""

    def __init__(  # noqa: PLR0913  Internal handle constructed only by _ManagedProcessContext.
        self,
        *,
        proc: anyio.abc.Process,
        stdout_file: IO[bytes] | None,
        stderr_file: IO[bytes] | None,
        terminate_grace_seconds: float,
        port_checker: _PortChecker,
        thread_limiter_fn: Callable[[], anyio.CapacityLimiter],
    ) -> None:
        self._proc = proc
        self._stdout_file = stdout_file
        self._stderr_file = stderr_file
        self._has_capture_files = stdout_file is not None or stderr_file is not None
        self._terminate_grace_seconds = terminate_grace_seconds
        self._port_checker = port_checker
        self._thread_limiter_fn = thread_limiter_fn
        self._teardown_lock = anyio.Lock()
        self._capture_lock = anyio.Lock()
        self._process_torn_down = False
        self._scope_exited = False
        self._result: ProcessResult | None = None
        self._terminal_error: OSError | None = None

    @property
    def pid(self) -> int:
        """Return the child leader PID (also its session/process-group ID)."""
        return self._proc.pid

    @property
    def returncode(self) -> int | None:
        """Return the child exit code if exited or terminated, or None while running."""
        if self._result is not None:
            return self._result.returncode
        return self._proc.returncode

    @property
    def result(self) -> ProcessResult | None:
        """Return the cached ProcessResult once torn down and read, or None otherwise."""
        return self._result

    async def wait(self) -> int:
        """Wait for the child leader to exit and return its exit code."""
        if self._result is not None:
            await _cancel_checkpoint()
            return self._result.returncode
        if self._process_torn_down:
            await _cancel_checkpoint()
            return self._proc.returncode if self._proc.returncode is not None else -1
        return await self._proc.wait()

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Send `sig` to the child's process group if the group is still active."""
        if self._process_torn_down or self._result is not None or self._terminal_error is not None:
            return
        if self._proc.returncode is not None and not _process_group_alive(self._proc.pid):
            return
        _signal_process_group(self._proc.pid, int(sig))

    def process_group_alive(self) -> bool:
        """Return True iff the child leader or any process in its group is still active."""
        if self._process_torn_down or self._result is not None or self._terminal_error is not None:
            return False
        return self._proc.returncode is None or _process_group_alive(self._proc.pid)

    async def owns_tcp_port(
        self,
        port: int,
        *,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Return True iff this live process group holds a TCP LISTEN socket on `port`."""
        if (
            self._process_torn_down
            or self._result is not None
            or self._terminal_error is not None
            or self._proc.returncode is not None
        ):
            await _cancel_checkpoint()
            return False
        if self._port_checker is owns_tcp_port:
            return await owns_tcp_port(
                self._proc.pid,
                port,
                timeout_seconds=timeout_seconds,
                limiter=self._thread_limiter_fn(),
            )
        return await self._port_checker(
            self._proc.pid,
            port,
            timeout_seconds=timeout_seconds,
        )

    def _close_capture_files(self) -> None:
        """Close and clear both capture handles (called only on publish, EIO, or `__aexit__`)."""
        _close_quietly(self._stdout_file)
        _close_quietly(self._stderr_file)
        self._stdout_file = None
        self._stderr_file = None

    async def _teardown_process_shielded(self) -> bool:
        """Tear down the process group once under one shared shielded finite deadline."""
        if self._process_torn_down:
            return True
        deadline = anyio.current_time() + _teardown_budget(self._terminate_grace_seconds)
        with anyio.move_on_after(_remaining_budget(deadline), shield=True):
            async with self._teardown_lock:
                if not self._process_torn_down:
                    await _teardown_and_close_process(
                        self._proc,
                        grace_seconds=self._terminate_grace_seconds,
                        deadline=deadline,
                    )
                    self._process_torn_down = True
        return self._process_torn_down

    async def _read_captures_locked(self) -> ProcessResult:
        """Read and publish capture output while holding `self._capture_lock`.

        A cancelled read publishes nothing and destroys nothing: capture files stay open
        (each read seeks to 0) until the single successful publish, a terminal `OSError`,
        or `__aexit__` closes them.
        """
        existing = self.result
        if existing is not None:
            return existing
        if self._terminal_error is not None:  # pragma: no cover  Waiter sees error.
            raise self._terminal_error

        stdout_file = self._stdout_file
        stderr_file = self._stderr_file
        if self._has_capture_files and stdout_file is None and stderr_file is None:
            return ProcessResult(
                returncode=self._proc.returncode if self._proc.returncode is not None else -1,
                stdout="",
                stderr="",
                timed_out=False,
            )

        try:
            if stdout_file is not None or stderr_file is not None:
                stdout, stderr = await anyio.to_thread.run_sync(
                    functools.partial(_read_capture_pair, stdout_file, stderr_file),
                    limiter=self._thread_limiter_fn(),
                )
                await _cancel_checkpoint()
            else:
                stdout, stderr = "", ""
        except OSError as exc:
            self._close_capture_files()
            self._terminal_error = exc
            raise
        except BaseException:
            if self._scope_exited:  # pragma: no cover  Stray task cancelled after __aexit__.
                self._close_capture_files()
            raise

        self._close_capture_files()
        published = ProcessResult(
            returncode=self._proc.returncode if self._proc.returncode is not None else -1,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
        )
        self._result = published
        return published

    async def _read_captures_unshielded(self) -> ProcessResult:
        """Read capture files off-loop under `_capture_lock`; cancellation destroys nothing."""
        async with self._capture_lock:
            return await self._read_captures_locked()

    async def terminate_on_scope_exit(self, *, exc_type: type[BaseException] | None) -> None:
        """Tear down on `async with` exit, always closing capture files in `finally`."""
        preserve_exc = exc_type is not None
        try:
            torn_down = await self._teardown_process_shielded()
            if not torn_down:
                if not preserve_exc:
                    await _cancel_checkpoint()
                return

            if preserve_exc:
                if exc_type is not None and issubclass(exc_type, anyio.get_cancelled_exc_class()):
                    return
                try:
                    await self._read_captures_unshielded()
                except (OSError, anyio.get_cancelled_exc_class()):
                    return
                return

            await _cancel_checkpoint()
            await self._read_captures_unshielded()
        finally:
            self._scope_exited = True
            if not self._capture_lock.locked():
                self._close_capture_files()

    async def terminate(self) -> ProcessResult:
        """Tear down this process group (shielded) then read captured stdio (unshielded)."""
        existing = self.result
        if existing is not None:
            await _cancel_checkpoint()
            return existing
        if self._terminal_error is not None:
            await _cancel_checkpoint()
            raise self._terminal_error

        torn_down = await self._teardown_process_shielded()
        if not torn_down:
            await _cancel_checkpoint()
            return ProcessResult(returncode=-1, stdout="", stderr="", timed_out=True)

        await _cancel_checkpoint()
        return await self._read_captures_unshielded()


class _ManagedProcessContext(AbstractAsyncContextManager[ManagedProcess]):
    """Single-use async context manager guaranteeing process-group teardown and FD cleanup."""

    def __init__(
        self,
        *,
        request: ProcessRequest,
        terminate_grace_seconds: float,
        spawn_timeout_seconds: float,
        port_checker: _PortChecker,
        thread_limiter_fn: Callable[[], anyio.CapacityLimiter],
    ) -> None:
        self._request = request
        self._terminate_grace_seconds = terminate_grace_seconds
        self._spawn_timeout_seconds = spawn_timeout_seconds
        self._port_checker = port_checker
        self._thread_limiter_fn = thread_limiter_fn
        self._entered = False
        self._handle: _AnyioManagedProcess | None = None

    async def __aenter__(self) -> ManagedProcess:
        if self._entered:
            msg = "AnyioProcessRunner.start() context managers cannot be entered more than once"
            raise RuntimeError(msg)
        self._entered = True

        if not self._request.argv:
            msg = "Cannot start a process with an empty command"
            raise ToolExecutionError(msg)

        await _cancel_checkpoint()
        inherit = self._request.stdio is StdioMode.INHERIT
        stdout_file: IO[bytes] | None = None
        stderr_file: IO[bytes] | None = None
        proc: anyio.abc.Process | None = None

        try:
            if inherit:
                sys.stdout.flush()
                sys.stderr.flush()
            else:
                try:
                    stdout_file, stderr_file = _open_capture_files()
                except OSError as exc:
                    msg = f"Failed to start {self._request.argv[0]}: {exc}"
                    raise ToolExecutionError(msg) from exc

            proc = await _spawn_in_session(
                self._request,
                stdin_devnull=not inherit,
                stdout_target=stdout_file,
                stderr_target=stderr_file,
                pipe_stdio=False,
                spawn_timeout_seconds=self._spawn_timeout_seconds,
            )
            handle = _AnyioManagedProcess(
                proc=proc,
                stdout_file=stdout_file,
                stderr_file=stderr_file,
                terminate_grace_seconds=self._terminate_grace_seconds,
                port_checker=self._port_checker,
                thread_limiter_fn=self._thread_limiter_fn,
            )
            await _cancel_checkpoint()
        except BaseException:
            if proc is not None:
                await _teardown_and_close_process(
                    proc,
                    grace_seconds=self._terminate_grace_seconds,
                )
            _close_quietly(stdout_file)
            _close_quietly(stderr_file)
            raise

        self._handle = handle
        return handle

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_val, exc_tb
        if self._handle is not None:
            await self._handle.terminate_on_scope_exit(exc_type=exc_type)


class AnyioProcessRunner:
    """Production process runner on AnyIO with scope-owned process-group teardown."""

    def __init__(
        self,
        *,
        terminate_grace_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
        drain_timeout_seconds: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
        spawn_timeout_seconds: float = DEFAULT_SPAWN_TIMEOUT_SECONDS,
        thread_limiter_tokens: int = DEFAULT_THREAD_LIMITER_TOKENS,
        port_checker: _PortChecker = owns_tcp_port,
    ) -> None:
        """Configure teardown grace, drain, spawn shield, thread limiter, and port probe seam."""
        self._terminate_grace_seconds = _validate_positive_finite(
            "terminate_grace_seconds", terminate_grace_seconds
        )
        _teardown_budget(self._terminate_grace_seconds)
        self._drain_timeout_seconds = _validate_positive_finite(
            "drain_timeout_seconds", drain_timeout_seconds
        )
        self._spawn_timeout_seconds = _validate_positive_finite(
            "spawn_timeout_seconds", spawn_timeout_seconds
        )
        self._thread_limiter_tokens = _validate_limiter_tokens(thread_limiter_tokens)
        self._thread_limiter: anyio.CapacityLimiter | None = None
        self._port_checker = port_checker

    @property
    def spawn_timeout_seconds(self) -> float:
        """Return the configured spawn registration backstop in seconds."""
        return self._spawn_timeout_seconds

    def thread_limiter(self) -> anyio.CapacityLimiter:
        """Return this runner's lazily created CapacityLimiter inside the active event loop."""
        if self._thread_limiter is None:
            self._thread_limiter = anyio.CapacityLimiter(self._thread_limiter_tokens)
        return self._thread_limiter

    async def _run_captured(self, request: ProcessRequest) -> ProcessResult:
        """Run `request` waiting for exit and pipe EOF with `communicate(timeout)` parity."""
        proc = await _spawn_in_session(
            request,
            stdin_devnull=True,
            stdout_target=None,
            stderr_target=None,
            pipe_stdio=True,
            spawn_timeout_seconds=self._spawn_timeout_seconds,
        )
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        stdout_done = anyio.Event()
        stderr_done = anyio.Event()
        timed_out = False
        drain_completed = True
        teardown_done = False

        try:
            await _cancel_checkpoint()
            async with anyio.create_task_group() as drain_tg:
                drain_tg.start_soon(_drain_stream, proc.stdout, stdout_buf, stdout_done)
                drain_tg.start_soon(_drain_stream, proc.stderr, stderr_buf, stderr_done)

                if request.timeout_seconds is not None:
                    with anyio.move_on_after(request.timeout_seconds) as run_scope:
                        await proc.wait()
                        await stdout_done.wait()
                        await stderr_done.wait()
                    timed_out = run_scope.cancelled_caught
                else:
                    await proc.wait()
                    await stdout_done.wait()
                    await stderr_done.wait()

                if timed_out:
                    teardown_done = True
                    if proc.returncode is None or _process_group_alive(proc.pid):
                        await _terminate_process_group_async(
                            proc,
                            grace_seconds=self._terminate_grace_seconds,
                        )
                    with anyio.move_on_after(self._drain_timeout_seconds) as drain_scope:
                        await stdout_done.wait()
                        await stderr_done.wait()
                    drain_completed = not drain_scope.cancelled_caught
                    drain_tg.cancel_scope.cancel()
        finally:
            await _teardown_and_close_process(
                proc,
                grace_seconds=self._terminate_grace_seconds,
                already_torn_down=teardown_done,
            )

        # Checkpoint outside the shield so caller cancellation during teardown is never swallowed.
        await _cancel_checkpoint()

        stdout = _decode_captured_text(stdout_buf)
        stderr = _decode_captured_text(stderr_buf)
        returncode = proc.returncode if proc.returncode is not None else -1
        return ProcessResult(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            drain_completed=drain_completed,
        )

    async def _run_inherited(self, request: ProcessRequest) -> ProcessResult:
        """Run `request` passing stdin/stdout/stderr through byte for byte."""
        sys.stdout.flush()
        sys.stderr.flush()
        proc = await _spawn_in_session(
            request,
            stdin_devnull=False,
            stdout_target=None,
            stderr_target=None,
            pipe_stdio=False,
            spawn_timeout_seconds=self._spawn_timeout_seconds,
        )
        timed_out = False
        try:
            await _cancel_checkpoint()
            if request.timeout_seconds is not None:
                with anyio.move_on_after(request.timeout_seconds) as run_scope:
                    await proc.wait()
                timed_out = run_scope.cancelled_caught
            else:
                await proc.wait()
        finally:
            await _teardown_and_close_process(
                proc,
                grace_seconds=self._terminate_grace_seconds,
            )

        # Checkpoint outside the shield so caller cancellation during teardown is never swallowed.
        await _cancel_checkpoint()

        returncode = proc.returncode if proc.returncode is not None else -1
        return ProcessResult(
            returncode=returncode,
            stdout="",
            stderr="",
            timed_out=timed_out,
        )

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Execute `request` without a shell, isolating its session and tearing down its group."""
        if not request.argv:
            msg = "Cannot run a process with an empty command"
            raise ToolExecutionError(msg)

        if request.stdio is StdioMode.INHERIT:
            return await self._run_inherited(request)
        return await self._run_captured(request)

    def start(
        self,
        request: ProcessRequest,
    ) -> AbstractAsyncContextManager[ManagedProcess]:
        """Start `request` as a scope-owned process group that always tears down on exit."""
        return _ManagedProcessContext(
            request=request,
            terminate_grace_seconds=self._terminate_grace_seconds,
            spawn_timeout_seconds=self._spawn_timeout_seconds,
            port_checker=self._port_checker,
            thread_limiter_fn=self.thread_limiter,
        )
