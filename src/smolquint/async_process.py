# Copyright 2026 Steven Cutting
"""Async process-runner core with scope-owned process groups on AnyIO (decisions 0024, 0026)."""

import contextlib
import functools
import math
import os
import signal
import sys
import tempfile
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Protocol

import anyio
import anyio.abc

from smolquint.errors import ToolExecutionError
from smolquint.process import (
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    DEFAULT_TERMINATE_GRACE_SECONDS,
    ProcessRequest,
    ProcessResult,
    StdioMode,
)

DEFAULT_SPAWN_TIMEOUT_SECONDS = 10.0
_POLL_INTERVAL_SECONDS = 0.02
_KILL_WAIT_FLOOR_SECONDS = 1.0
_CLOSE_TIMEOUT_SECONDS = 1.0
_LSOF_BIN = "/usr/sbin/lsof"
_LSOF_TIMEOUT_SECONDS = 2.0
_PROC_ROOT = Path("/proc")
_PROC_NET_FILES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
_PROC_NET_LISTEN_STATE = "0A"
_PROC_NET_MIN_FIELDS = 10
_PROC_INSPECT_CONCURRENCY = 4

_PortChecker = Callable[..., Coroutine[Any, Any, bool]]


def _validate_positive_finite(name: str, value: float) -> float:
    """Validate that a timeout configuration value is finite and strictly positive."""
    if not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a positive finite number, got {value!r}"
        raise ValueError(msg)
    return value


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
    return grace_seconds + kill_wait + _CLOSE_TIMEOUT_SECONDS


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


def _read_and_close_temp_output(stream: IO[bytes] | None) -> str:
    """Read UTF-8 text from an optional temporary capture file and close it."""
    if stream is None:
        return ""
    try:
        stream.seek(0)
        return stream.read().decode("utf-8", errors="replace")
    finally:
        stream.close()


async def _terminate_process_group_async(
    proc: anyio.abc.Process,
    *,
    grace_seconds: float,
) -> None:
    """Stop `proc`'s entire process group (SIGTERM -> grace -> SIGKILL) under a bounded shield.

    AnyIO's own `Process.terminate`, `kill`, and `aclose` signal only the leader PID, so
    teardown signals the process group directly via `os.killpg`.
    """
    pgid = proc.pid
    kill_wait = max(grace_seconds, _KILL_WAIT_FLOOR_SECONDS)
    total_budget = _teardown_budget(grace_seconds)
    with anyio.move_on_after(total_budget, shield=True):
        _signal_process_group(pgid, signal.SIGTERM)
        with anyio.move_on_after(grace_seconds):
            await proc.wait()
            while _process_group_alive(pgid):  # noqa: ASYNC110  POSIX killpg has no event wait.
                await anyio.sleep(_POLL_INTERVAL_SECONDS)

        if proc.returncode is not None and not _process_group_alive(pgid):
            return

        _signal_process_group(pgid, signal.SIGKILL)
        with anyio.move_on_after(kill_wait):
            await proc.wait()
            while _process_group_alive(pgid):  # noqa: ASYNC110  POSIX killpg has no event wait.
                await anyio.sleep(_POLL_INTERVAL_SECONDS)


async def _teardown_and_close_process(
    proc: anyio.abc.Process,
    *,
    grace_seconds: float,
) -> None:
    """Ensure `proc`'s process group is dead and close all streams/transports under a shield."""
    total_budget = _teardown_budget(grace_seconds)
    with anyio.move_on_after(total_budget, shield=True):
        if proc.returncode is None or _process_group_alive(proc.pid):
            await _terminate_process_group_async(proc, grace_seconds=grace_seconds)
        with anyio.move_on_after(_CLOSE_TIMEOUT_SECONDS):
            await proc.aclose()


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
                msg = f"Failed to start {request.argv[0]}: {exc}"
                raise ToolExecutionError(msg) from exc
    finally:
        _close_quietly(devnull)

    if proc is None:
        msg = f"Timed out starting {request.argv[0]}"
        raise ToolExecutionError(msg)
    return proc


def _linux_listening_socket_inodes(
    port: int,
    *,
    proc_net_files: tuple[Path, ...],
) -> set[str]:
    """Collect socket inodes listening on TCP `port` from `/proc/net/tcp` and `tcp6`."""
    port_hex = f"{port:04X}"
    inodes: set[str] = set()
    for table_path in proc_net_files:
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
) -> bool:
    """Return True iff `/proc/<pid>` belongs to `pgid` and holds one of `target_sockets`."""
    try:
        pid = int(proc_entry.name)
        if getpgid_fn(pid) != pgid:
            return False
        fd_entries = list((proc_entry / "fd").iterdir())
    except OSError:
        return False
    for fd_path in fd_entries:
        try:
            if str(fd_path.readlink()) in target_sockets:
                return True
        except OSError:
            continue
    return False


def _try_linux_pgid_owns_tcp_port(
    pgid: int,
    port: int,
    *,
    proc_root: Path,
    proc_net_files: tuple[Path, ...] | None,
    getpgid_fn: Callable[[int], int],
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
    inodes = _linux_listening_socket_inodes(port, proc_net_files=net_files)
    if not inodes:
        return False
    target_sockets = {f"socket:[{inode}]" for inode in inodes}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return False
    return any(
        entry.name.isdigit()
        and _proc_entry_owns_socket(entry, pgid, target_sockets, getpgid_fn=getpgid_fn)
        for entry in entries
    )


class AsyncManagedProcess(Protocol):
    """Handle for a scope-owned long-running child process group."""

    @property
    def pid(self) -> int:
        """Return the child leader process and process-group identifier."""

    @property
    def returncode(self) -> int | None:
        """Return the exit code if exited or terminated, or None while still running."""

    @property
    def result(self) -> ProcessResult | None:
        """Return the captured ProcessResult once torn down, or None while active."""

    async def wait(self) -> int:
        """Wait until the child leader exits and return its exit code."""

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Deliver `sig` to the child's process group if still active."""

    async def owns_tcp_port(
        self,
        port: int,
        *,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Return True iff this live process group owns a TCP LISTEN socket on `port`."""

    async def terminate(self) -> ProcessResult:
        """Tear down this process group (SIGTERM -> SIGKILL) and return captured stdio."""


class AsyncProcessRunnerProtocol(Protocol):
    """Async seam for executing one-shot and scope-owned external processes."""

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Execute `request` and return its exit code and (when captured) output."""

    def start(
        self,
        request: ProcessRequest,
    ) -> AbstractAsyncContextManager[AsyncManagedProcess]:
        """Return an async context manager yielding a scope-owned AsyncManagedProcess."""


async def _lsof_pgid_owns_tcp_port(  # noqa: PLR0913  Injectable seams for offline tests.
    pgid: int,
    port: int,
    *,
    timeout_seconds: float | None = None,
    runner: AsyncProcessRunnerProtocol | None = None,
    lsof_bin: str = _LSOF_BIN,
    getpgid_fn: Callable[[int], int] = os.getpgid,
) -> bool:
    """Run `/usr/sbin/lsof` via AnyIO with a time limit to verify `pgid` listens on `port`."""
    probe_timeout = (
        _LSOF_TIMEOUT_SECONDS
        if timeout_seconds is None
        else min(_LSOF_TIMEOUT_SECONDS, timeout_seconds)
    )

    effective_runner: AsyncProcessRunnerProtocol = (
        AsyncProcessRunner() if runner is None else runner
    )
    request = ProcessRequest(
        argv=(lsof_bin, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"),
        timeout_seconds=probe_timeout,
    )
    try:
        result = await effective_runner.run(request)
    except ToolExecutionError as exc:
        msg = f"Failed to start {lsof_bin} to inspect port {port}: {exc}"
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
    runner: AsyncProcessRunnerProtocol | None = None,
    lsof_bin: str = _LSOF_BIN,
    getpgid_fn: Callable[[int], int] = os.getpgid,
    limiter: anyio.CapacityLimiter | None = None,
) -> bool:
    """Return True iff a process in `pgid` owns a TCP LISTEN socket on `port`.

    Reads `/proc` in a limited worker thread on Linux and runs `/usr/sbin/lsof` through AnyIO
    with a bounded cancel-scope timeout elsewhere (macOS).
    """
    if timeout_seconds is not None and timeout_seconds <= 0:
        await _cancel_checkpoint()
        return False

    effective_limiter = (
        anyio.CapacityLimiter(_PROC_INSPECT_CONCURRENCY) if limiter is None else limiter
    )
    linux_result = await anyio.to_thread.run_sync(
        functools.partial(
            _try_linux_pgid_owns_tcp_port,
            pgid,
            port,
            proc_root=proc_root,
            proc_net_files=proc_net_files,
            getpgid_fn=getpgid_fn,
        ),
        limiter=effective_limiter,
    )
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

    def __init__(
        self,
        *,
        proc: anyio.abc.Process,
        stdout_file: IO[bytes] | None,
        stderr_file: IO[bytes] | None,
        terminate_grace_seconds: float,
        port_checker: _PortChecker,
    ) -> None:
        self._proc = proc
        self._stdout_file = stdout_file
        self._stderr_file = stderr_file
        self._terminate_grace_seconds = terminate_grace_seconds
        self._port_checker = port_checker
        self._terminate_lock = anyio.Lock()
        self._result: ProcessResult | None = None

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
        """Return the cached ProcessResult once terminated, or None while active."""
        return self._result

    async def wait(self) -> int:
        """Wait for the child leader to exit and return its exit code."""
        if self._result is not None:
            await _cancel_checkpoint()
            return self._result.returncode
        return await self._proc.wait()

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Send `sig` to the child's process group if the group is still active."""
        if self._result is not None:
            return
        if self._proc.returncode is not None and not _process_group_alive(self._proc.pid):
            return
        _signal_process_group(self._proc.pid, int(sig))

    async def owns_tcp_port(
        self,
        port: int,
        *,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Return True iff this live process group holds a TCP LISTEN socket on `port`."""
        if self._result is not None or self._proc.returncode is not None:
            await _cancel_checkpoint()
            return False
        return await self._port_checker(
            self._proc.pid,
            port,
            timeout_seconds=timeout_seconds,
        )

    async def _terminate_locked(self) -> None:
        """Tear down and collect stdio while holding `self._terminate_lock`."""
        if self._result is not None:  # pragma: no cover  Concurrent waiter saw completed teardown.
            return
        await _teardown_and_close_process(
            self._proc,
            grace_seconds=self._terminate_grace_seconds,
        )
        stdout = _read_and_close_temp_output(self._stdout_file)
        stderr = _read_and_close_temp_output(self._stderr_file)
        self._stdout_file = None
        self._stderr_file = None
        self._result = ProcessResult(
            returncode=self._proc.returncode if self._proc.returncode is not None else -1,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
        )

    async def terminate(self) -> ProcessResult:
        """Tear down this process group under a shielded bounded scope and read captured stdio."""
        if self._result is not None:
            return self._result

        total_budget = _teardown_budget(self._terminate_grace_seconds)
        with anyio.move_on_after(total_budget, shield=True):
            async with self._terminate_lock:
                await self._terminate_locked()

        if self._result is None:  # pragma: no cover  Defensive fallback if shield budget elapsed.
            _close_quietly(self._stdout_file)
            _close_quietly(self._stderr_file)
            self._stdout_file = None
            self._stderr_file = None
            self._result = ProcessResult(returncode=-1, stdout="", stderr="", timed_out=False)
        return self._result


class _ManagedProcessContext(AbstractAsyncContextManager[AsyncManagedProcess]):
    """Async context manager guaranteeing process-group teardown and FD cleanup on exit."""

    def __init__(
        self,
        *,
        request: ProcessRequest,
        terminate_grace_seconds: float,
        spawn_timeout_seconds: float,
        port_checker: _PortChecker,
    ) -> None:
        self._request = request
        self._terminate_grace_seconds = terminate_grace_seconds
        self._spawn_timeout_seconds = spawn_timeout_seconds
        self._port_checker = port_checker
        self._handle: _AnyioManagedProcess | None = None

    async def __aenter__(self) -> AsyncManagedProcess:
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
        del exc_type, exc_val, exc_tb
        if self._handle is not None:
            await self._handle.terminate()


class AsyncProcessRunner:
    """Production async process runner on AnyIO with scope-owned process-group teardown."""

    def __init__(
        self,
        *,
        terminate_grace_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
        drain_timeout_seconds: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
        spawn_timeout_seconds: float = DEFAULT_SPAWN_TIMEOUT_SECONDS,
        port_checker: _PortChecker = owns_tcp_port,
    ) -> None:
        """Configure teardown grace, post-exit pipe drain, spawn shield, and port probe seam."""
        self._terminate_grace_seconds = _validate_positive_finite(
            "terminate_grace_seconds", terminate_grace_seconds
        )
        self._drain_timeout_seconds = _validate_positive_finite(
            "drain_timeout_seconds", drain_timeout_seconds
        )
        self._spawn_timeout_seconds = _validate_positive_finite(
            "spawn_timeout_seconds", spawn_timeout_seconds
        )
        self._port_checker = port_checker

    async def _run_captured(self, request: ProcessRequest) -> ProcessResult:
        """Run `request` draining stdout and stderr concurrently with bounded post-exit drain."""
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

        try:
            await _cancel_checkpoint()
            async with anyio.create_task_group() as drain_tg:
                drain_tg.start_soon(_drain_stream, proc.stdout, stdout_buf, stdout_done)
                drain_tg.start_soon(_drain_stream, proc.stderr, stderr_buf, stderr_done)

                if request.timeout_seconds is not None:
                    with anyio.move_on_after(request.timeout_seconds) as run_scope:
                        await proc.wait()
                    timed_out = run_scope.cancelled_caught
                else:
                    await proc.wait()

                if proc.returncode is None or _process_group_alive(proc.pid):
                    await _terminate_process_group_async(
                        proc,
                        grace_seconds=self._terminate_grace_seconds,
                    )

                with anyio.move_on_after(self._drain_timeout_seconds):
                    await stdout_done.wait()
                    await stderr_done.wait()

                drain_tg.cancel_scope.cancel()
        finally:
            await _teardown_and_close_process(
                proc,
                grace_seconds=self._terminate_grace_seconds,
            )

        stdout = stdout_buf.decode("utf-8", errors="replace")
        stderr = stderr_buf.decode("utf-8", errors="replace")
        returncode = proc.returncode if proc.returncode is not None else -1
        return ProcessResult(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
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
    ) -> AbstractAsyncContextManager[AsyncManagedProcess]:
        """Start `request` as a scope-owned process group that always tears down on exit."""
        return _ManagedProcessContext(
            request=request,
            terminate_grace_seconds=self._terminate_grace_seconds,
            spawn_timeout_seconds=self._spawn_timeout_seconds,
            port_checker=self._port_checker,
        )
