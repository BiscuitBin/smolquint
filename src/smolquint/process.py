# Copyright 2026 Steven Cutting
"""Process-runner seam with session isolation and process-group teardown (decisions 0011, 0015)."""

import contextlib
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import IO, Protocol

from smolquint.errors import ToolExecutionError

DEFAULT_TERMINATE_GRACE_SECONDS = 2.0
DEFAULT_DRAIN_TIMEOUT_SECONDS = 2.0
_POLL_INTERVAL_SECONDS = 0.02
_KILL_WAIT_FLOOR_SECONDS = 1.0
_LSOF_BIN = "/usr/sbin/lsof"
_LSOF_TIMEOUT_SECONDS = 2.0
_PROC_ROOT = Path("/proc")
_PROC_NET_FILES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
_PROC_NET_LISTEN_STATE = "0A"
_PROC_NET_MIN_FIELDS = 10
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


class CancellationError(BaseException):
    """Signal-triggered cancellation allowing deferred registration and teardown to finish."""

    def __init__(self, signal_name: str, *, check_id: str | None = None) -> None:
        """Record the cancelling signal name and optional active check identifier."""
        self.signal_name = signal_name
        self.check_id = check_id
        if check_id is not None:
            message = f"Verification interrupted by {signal_name} during {check_id}."
        else:
            message = f"Verification interrupted by {signal_name}."
        super().__init__(message)


@dataclass
class _CancellationState:
    """Main-thread state coordinating nested cancellation scopes and deferred teardown."""

    scope_depth: int = 0
    defer_depth: int = 0
    pending_signal: str | None = None
    active_check_id: str | None = None
    pending_check_id: str | None = None


_CANCELLATION = _CancellationState()


@contextlib.contextmanager
def cancellation_scope() -> Iterator[None]:
    """Install deferred SIGINT/SIGTERM/SIGHUP cancellation handling on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    if _CANCELLATION.scope_depth > 0:
        _CANCELLATION.scope_depth += 1
        try:
            yield
        finally:
            _CANCELLATION.scope_depth -= 1
        return

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        sig_name = signal.Signals(signum).name
        if _CANCELLATION.defer_depth > 0:
            if _CANCELLATION.pending_signal is None:
                _CANCELLATION.pending_signal = sig_name
                _CANCELLATION.pending_check_id = _CANCELLATION.active_check_id
            return
        raise CancellationError(sig_name, check_id=_CANCELLATION.active_check_id)

    previous: list[tuple[signal.Signals, _SignalHandler]] = []
    _CANCELLATION.scope_depth = 1
    _CANCELLATION.pending_signal = None
    _CANCELLATION.active_check_id = None
    _CANCELLATION.pending_check_id = None
    try:
        previous.extend((sig, signal.signal(sig, _on_signal)) for sig in _FORWARDED_SIGNALS)
        yield
    finally:
        for sig, handler in reversed(previous):
            signal.signal(sig, handler)
        _CANCELLATION.scope_depth = 0
        _CANCELLATION.pending_signal = None
        _CANCELLATION.active_check_id = None
        _CANCELLATION.pending_check_id = None


@contextlib.contextmanager
def cancellation_check_context(check_id: str) -> Iterator[None]:
    """Attach `check_id` to any signal-triggered CancellationError while this check runs."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous = _CANCELLATION.active_check_id
    _CANCELLATION.active_check_id = check_id
    try:
        yield
    finally:
        _CANCELLATION.active_check_id = previous


@contextlib.contextmanager
def defer_cancellation() -> Iterator[None]:
    """Defer signal-triggered CancellationError until registration or teardown completes."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    _CANCELLATION.defer_depth += 1
    try:
        yield
    finally:
        _CANCELLATION.defer_depth -= 1
        if _CANCELLATION.defer_depth == 0 and _CANCELLATION.pending_signal is not None:
            sig_name = _CANCELLATION.pending_signal
            check_id = _CANCELLATION.pending_check_id
            _CANCELLATION.pending_signal = None
            _CANCELLATION.pending_check_id = None
            raise CancellationError(sig_name, check_id=check_id)


def is_cancellation_pending() -> bool:
    """Return True if a deferred cancellation signal is waiting on the main thread."""
    return (
        threading.current_thread() is threading.main_thread()
        and _CANCELLATION.pending_signal is not None
    )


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


class ManagedProcess(Protocol):
    """Handle for a managed long-running child process group (for example Apalache server)."""

    @property
    def pid(self) -> int:
        """Return the child leader process and process-group identifier."""

    def poll(self) -> int | None:
        """Return the process exit code if exited, or None while still running."""

    def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
        """Return True iff this process group owns a TCP LISTEN socket on `port`."""

    def terminate(self) -> ProcessResult:
        """Tear down this process group (SIGTERM -> SIGKILL) and return captured stdio."""


class ProcessRunner(Protocol):
    """Seam for executing external tool processes."""

    def run(self, request: ProcessRequest) -> ProcessResult:
        """Execute `request` and return its exit code and (when captured) output."""

    def start(self, request: ProcessRequest) -> ManagedProcess:
        """Start a managed long-running child process group and return its handle."""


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


def _read_and_close_temp_output(stream: IO[bytes]) -> str:
    """Read UTF-8 text from a temporary output capture file and close it."""
    try:
        stream.seek(0)
        return stream.read().decode("utf-8", errors="replace")
    finally:
        stream.close()


def _linux_listening_socket_inodes(
    port: int,
    *,
    proc_net_files: tuple[Path, ...] = _PROC_NET_FILES,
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
    getpgid_fn: Callable[[int], int] = os.getpgid,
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


def _linux_pgid_owns_tcp_port(
    pgid: int,
    port: int,
    *,
    proc_root: Path = _PROC_ROOT,
    proc_net_files: tuple[Path, ...] | None = None,
    getpgid_fn: Callable[[int], int] = os.getpgid,
) -> bool:
    """Check Linux `/proc` to verify that a process in `pgid` owns a TCP listener on `port`."""
    net_files = (
        proc_net_files
        if proc_net_files is not None
        else (
            _PROC_NET_FILES
            if proc_root == _PROC_ROOT
            else (proc_root / "net" / "tcp", proc_root / "net" / "tcp6")
        )
    )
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


def _lsof_pgid_owns_tcp_port(
    pgid: int,
    port: int,
    *,
    timeout_seconds: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    getpgid_fn: Callable[[int], int] = os.getpgid,
) -> bool:
    """Check `/usr/sbin/lsof` (used on macOS) to verify a process in `pgid` listens on `port`."""
    if timeout_seconds is not None:
        if timeout_seconds <= 0:
            return False
        probe_timeout = min(_LSOF_TIMEOUT_SECONDS, timeout_seconds)
    else:
        probe_timeout = _LSOF_TIMEOUT_SECONDS

    runner = subprocess.run if run_fn is None else run_fn
    try:
        completed = runner(
            [_LSOF_BIN, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=probe_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False
    except OSError as exc:
        msg = f"Failed to start {_LSOF_BIN} to inspect port {port}: {exc}"
        raise ToolExecutionError(msg) from exc
    except subprocess.SubprocessError as exc:
        msg = f"{_LSOF_BIN} failed while inspecting port {port}: {exc}"
        raise ToolExecutionError(msg) from exc

    for line in completed.stdout.splitlines():
        if line.startswith("p"):
            raw_pid = line[1:]
            if raw_pid.isdigit():
                with contextlib.suppress(OSError):
                    if getpgid_fn(int(raw_pid)) == pgid:
                        return True
    return False


def _pgid_owns_tcp_port(  # noqa: PLR0913  Injectable test seams for Linux /proc and macOS lsof.
    pgid: int,
    port: int,
    *,
    timeout_seconds: float | None = None,
    proc_root: Path = _PROC_ROOT,
    proc_net_files: tuple[Path, ...] | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    getpgid_fn: Callable[[int], int] = os.getpgid,
) -> bool:
    """Return True iff a process in process group `pgid` holds a TCP LISTEN socket on `port`."""
    net_files = (
        proc_net_files
        if proc_net_files is not None
        else (
            _PROC_NET_FILES
            if proc_root == _PROC_ROOT
            else (proc_root / "net" / "tcp", proc_root / "net" / "tcp6")
        )
    )
    if net_files[0].is_file():
        return _linux_pgid_owns_tcp_port(
            pgid,
            port,
            proc_root=proc_root,
            proc_net_files=net_files,
            getpgid_fn=getpgid_fn,
        )
    return _lsof_pgid_owns_tcp_port(
        pgid,
        port,
        timeout_seconds=timeout_seconds,
        run_fn=run_fn,
        getpgid_fn=getpgid_fn,
    )


class _SubprocessHandle:
    """Managed long-running child process group backed by temporary stdio capture files."""

    def __init__(
        self,
        *,
        proc: subprocess.Popen[bytes],
        stdout_file: IO[bytes],
        stderr_file: IO[bytes],
        terminate_grace_seconds: float,
    ) -> None:
        self._proc = proc
        self._stdout_file = stdout_file
        self._stderr_file = stderr_file
        self._terminate_grace_seconds = terminate_grace_seconds
        self._terminated_result: ProcessResult | None = None

    @property
    def pid(self) -> int:
        """Return the child leader PID (also its session/process-group ID)."""
        return self._proc.pid

    def poll(self) -> int | None:
        """Return the child exit code if exited, or None while running."""
        if self._terminated_result is not None:
            return self._terminated_result.returncode
        return self._proc.poll()

    def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
        """Return True iff this live process group holds a TCP LISTEN socket on `port`."""
        if self._terminated_result is not None or self._proc.poll() is not None:
            return False
        return _pgid_owns_tcp_port(self._proc.pid, port, timeout_seconds=timeout_seconds)

    def terminate(self) -> ProcessResult:
        """Tear down this process group with deferred cancellation and return captured stdio."""
        if self._terminated_result is not None:
            return self._terminated_result
        with defer_cancellation():
            if self._proc.poll() is None or _process_group_alive(self._proc.pid):
                _terminate_process_group(self._proc, self._terminate_grace_seconds)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=_KILL_WAIT_FLOOR_SECONDS)
            stdout = _read_and_close_temp_output(self._stdout_file)
            stderr = _read_and_close_temp_output(self._stderr_file)
            self._terminated_result = ProcessResult(
                returncode=self._proc.returncode if self._proc.returncode is not None else -1,
                stdout=stdout,
                stderr=stderr,
                timed_out=False,
            )
        return self._terminated_result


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
        proc: subprocess.Popen[str] | None = None
        try:
            with defer_cancellation():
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
        except BaseException:
            if proc is not None:
                with proc, defer_cancellation():
                    _terminate_process_group(proc, self._terminate_grace_seconds)
            raise

        with proc:
            try:
                stdout, stderr = proc.communicate(timeout=request.timeout_seconds)
            except subprocess.TimeoutExpired:
                with defer_cancellation():
                    _terminate_process_group(proc, self._terminate_grace_seconds)
                    stdout, stderr = _drain_pipes_bounded(proc, self._drain_timeout_seconds)
                return ProcessResult(
                    returncode=proc.returncode if proc.returncode is not None else -1,
                    stdout=stdout,
                    stderr=stderr,
                    timed_out=True,
                )
            except BaseException:
                with defer_cancellation():
                    _terminate_process_group(proc, self._terminate_grace_seconds)
                raise
            finally:
                if _process_group_alive(proc.pid):
                    with defer_cancellation():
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
                with defer_cancellation():
                    _terminate_process_group(proc, self._terminate_grace_seconds)
                return ProcessResult(
                    returncode=proc.returncode if proc.returncode is not None else -1,
                    stdout="",
                    stderr="",
                    timed_out=True,
                )
            except BaseException:
                with defer_cancellation():
                    _terminate_process_group(proc, self._terminate_grace_seconds)
                raise
            finally:
                if _process_group_alive(proc.pid):
                    with defer_cancellation():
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

    def start(self, request: ProcessRequest) -> ManagedProcess:
        """Start `request` in a dedicated session with temp-file stdio and return its handle."""
        if not request.argv:
            msg = "Cannot start a process with an empty command"
            raise ToolExecutionError(msg)

        env = None if request.env is None else dict(request.env)
        stdout_file: IO[bytes] | None = None
        stderr_file: IO[bytes] | None = None
        proc: subprocess.Popen[bytes] | None = None
        try:
            with defer_cancellation():
                try:
                    stdout_file = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115  Owned by handle.
                    stderr_file = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115  Owned by handle.
                    proc = subprocess.Popen(  # noqa: S603  Runs explicit argv without a shell.
                        list(request.argv),
                        cwd=request.cwd,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        start_new_session=True,
                    )
                except OSError as exc:
                    msg = f"Failed to start {request.argv[0]}: {exc}"
                    raise ToolExecutionError(msg) from exc
                handle = _SubprocessHandle(
                    proc=proc,
                    stdout_file=stdout_file,
                    stderr_file=stderr_file,
                    terminate_grace_seconds=self._terminate_grace_seconds,
                )
        except BaseException:
            if proc is not None:
                with defer_cancellation():
                    _terminate_process_group(proc, self._terminate_grace_seconds)
            if stdout_file is not None:
                with contextlib.suppress(OSError):
                    stdout_file.close()
            if stderr_file is not None:
                with contextlib.suppress(OSError):
                    stderr_file.close()
            raise
        return handle
