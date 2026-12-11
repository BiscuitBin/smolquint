# Copyright 2026 Steven Cutting
"""In-memory fakes for Downloader, ProcessRunner, and PortAllocator seams (decision 0015)."""

import inspect
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import anyio

from smolquint.async_process import (
    DEFAULT_THREAD_LIMITER_TOKENS,
    AsyncManagedProcess,
)
from smolquint.capabilities import VirtualizationStatus
from smolquint.errors import DownloadError, ToolExecutionError
from smolquint.process import ManagedProcess, ProcessRequest, ProcessResult, StdioMode

_FAKE_SCOPE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class DownloadCall:
    """Recorded invocation of `FakeDownloader.download`."""

    url: str
    destination: Path


class FakeDownloader:
    """In-memory async Downloader fake backed by URL payloads and optional scripted errors."""

    def __init__(
        self,
        payloads: Mapping[str, bytes] | None = None,
        *,
        errors: Mapping[str, Exception] | None = None,
        handler: Callable[[str, Path], Awaitable[None] | None] | None = None,
    ) -> None:
        """Configure canned URL payloads, optional errors per URL, or an async/sync handler."""
        self._payloads: dict[str, bytes] = {} if payloads is None else dict(payloads)
        self._errors: dict[str, Exception] = {} if errors is None else dict(errors)
        self._handler = handler
        self.calls: list[DownloadCall] = []

    async def download(self, url: str, destination: Path) -> None:
        """Record the call and write the canned payload or raise the configured error."""
        await _fake_checkpoint()
        self.calls.append(DownloadCall(url=url, destination=destination))
        if self._handler is not None:
            result = self._handler(url, destination)
            if inspect.isawaitable(result):
                await result
            return
        if url in self._errors:
            raise self._errors[url]
        if url not in self._payloads:
            msg = f"Unexpected download URL in FakeDownloader: {url}"
            raise DownloadError(msg)
        destination.write_bytes(self._payloads[url])  # noqa: ASYNC240  In-memory test fake bytes.


class FakeManagedProcess:
    """In-memory ManagedProcess fake simulating owned TCP ports and teardown."""

    def __init__(
        self,
        *,
        owned_ports: set[int] | None = None,
        exit_result: ProcessResult | None = None,
        pid: int = 10_000,
    ) -> None:
        """Configure owned listener ports, optional immediate exit result, and synthetic PID."""
        self._owned_ports: set[int] = set() if owned_ports is None else set(owned_ports)
        self._exit_result = exit_result
        self._pid = pid
        self.terminated = False

    @property
    def pid(self) -> int:
        """Return the synthetic PID for this fake managed process."""
        return self._pid

    def poll(self) -> int | None:
        """Return the exit code once exited or terminated, otherwise None."""
        if self._exit_result is not None:
            return self._exit_result.returncode
        if self.terminated:
            return -signal.SIGTERM
        return None

    def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
        """Return True iff this live fake process owns `port`."""
        del timeout_seconds
        if self.terminated or self._exit_result is not None:
            return False
        return port in self._owned_ports

    def terminate(self) -> ProcessResult:
        """Mark the fake process terminated and return its exit result."""
        self.terminated = True
        if self._exit_result is not None:
            return self._exit_result
        return ProcessResult(returncode=-signal.SIGTERM, stdout="", stderr="")


def _extract_port_flag(argv: tuple[str, ...]) -> set[int]:
    """Extract `--port=<N>` from a fake server command line when present."""
    for arg in argv:
        if arg.startswith("--port="):
            raw = arg.removeprefix("--port=")
            if raw.isdigit():
                return {int(raw)}
    return set()


class FakeProcessRunner:
    """In-memory ProcessRunner fake that records requests and delegates to handlers."""

    def __init__(
        self,
        handler: Callable[[ProcessRequest], ProcessResult] | None = None,
        *,
        start_handler: Callable[[ProcessRequest], ManagedProcess] | None = None,
    ) -> None:
        """Configure optional run/start handlers; defaults succeed and own `--port=<N>`."""
        self._handler = handler
        self._start_handler = start_handler
        self.calls: list[ProcessRequest] = []
        self.started_calls: list[ProcessRequest] = []

    def run(self, request: ProcessRequest) -> ProcessResult:
        """Record `request` and return the handler's ProcessResult."""
        self.calls.append(request)
        if self._handler is None:
            return ProcessResult(returncode=0, stdout="", stderr="")
        return self._handler(request)

    def start(self, request: ProcessRequest) -> ManagedProcess:
        """Record `request` and return a ManagedProcess handle."""
        self.started_calls.append(request)
        if self._start_handler is not None:
            return self._start_handler(request)
        return FakeManagedProcess(owned_ports=_extract_port_flag(request.argv))


async def _fake_checkpoint() -> None:
    """Yield a cancellation checkpoint without using forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


class FakeAsyncManagedProcess:
    """In-memory AsyncManagedProcess fake simulating owned ports, signals, wait, and teardown."""

    def __init__(
        self,
        *,
        owned_ports: set[int] | None = None,
        exit_result: ProcessResult | None = None,
        pid: int = 10_000,
        stdio: StdioMode = StdioMode.CAPTURE,
        wait_handler: (
            Callable[["FakeAsyncManagedProcess"], Awaitable[ProcessResult]] | None
        ) = None,
    ) -> None:
        """Configure owned listener ports, optional exit result/wait hook, and synthetic PID."""
        self._owned_ports: set[int] = set() if owned_ports is None else set(owned_ports)
        self._exit_result = exit_result
        self._pid = pid
        self._stdio = stdio
        self._wait_handler = wait_handler
        self._wait_started = False
        self.terminated = False
        self.signals: list[int] = []
        self._result: ProcessResult | None = None
        self._exit_event: anyio.Event | None = None

    def set_stdio_mode(self, stdio: StdioMode) -> None:
        """Record the stdio mode requested when starting this fake process."""
        self._stdio = stdio

    @property
    def pid(self) -> int:
        """Return the synthetic PID for this fake managed process."""
        return self._pid

    @property
    def returncode(self) -> int | None:
        """Return the exit code once exited or terminated, otherwise None."""
        if self._result is not None:
            return self._result.returncode
        if self._exit_result is not None:
            return self._exit_result.returncode
        if self.terminated:  # pragma: no cover  terminate() always sets _result.
            return -signal.SIGTERM
        return None

    @property
    def result(self) -> ProcessResult | None:
        """Return the cached ProcessResult once terminated, else None."""
        return self._result

    def finish(self, result: ProcessResult) -> None:
        """Transition this live fake process to exited with `result` and wake any waiter."""
        self._exit_result = result
        if self._exit_event is not None:
            self._exit_event.set()

    async def wait(self) -> int:
        """Wait until this fake process finishes or is terminated and return its exit code."""
        await _fake_checkpoint()
        existing = self.returncode
        if existing is not None:
            return existing
        if self._exit_event is None:
            self._exit_event = anyio.Event()
        if self._wait_handler is not None and not self._wait_started:
            self._wait_started = True
            try:
                res = await self._wait_handler(self)
            except BaseException:
                if self.returncode is None:
                    self._wait_started = False
                raise
            if self._exit_result is None and self._result is None:
                self._exit_result = res
            self._exit_event.set()
            final = self.returncode
            return final if final is not None else res.returncode
        await self._exit_event.wait()
        final_code = self.returncode
        return final_code if final_code is not None else -signal.SIGTERM

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Record `sig` if this fake process is still active."""
        if self.terminated or self._exit_result is not None:
            return
        self.signals.append(int(sig))

    def process_group_alive(self) -> bool:
        """Return True iff this fake process has not exited or been terminated."""
        return not self.terminated and self._exit_result is None

    async def owns_tcp_port(
        self,
        port: int,
        *,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Return True iff this live fake process owns `port` within `timeout_seconds`."""
        await _fake_checkpoint()
        if timeout_seconds is not None and timeout_seconds <= 0:
            return False
        if self.terminated or self._exit_result is not None:
            return False
        return port in self._owned_ports

    def _finalize_result(self) -> ProcessResult:
        """Mark terminated and build the cached ProcessResult obeying `self._stdio`."""
        self.terminated = True
        if self._result is None:
            base = (
                self._exit_result
                if self._exit_result is not None
                else ProcessResult(returncode=-signal.SIGTERM, stdout="", stderr="")
            )
            if self._stdio is StdioMode.INHERIT:
                self._result = ProcessResult(
                    returncode=base.returncode,
                    stdout="",
                    stderr="",
                    timed_out=base.timed_out,
                )
            else:
                self._result = base
        if self._exit_event is not None:
            self._exit_event.set()
        return self._result

    async def terminate(self) -> ProcessResult:
        """Mark the fake process terminated and return its exit result."""
        await _fake_checkpoint()
        result = self._finalize_result()
        await _fake_checkpoint()
        return result


class _FakeManagedProcessContext(AbstractAsyncContextManager[AsyncManagedProcess]):
    """Single-use async context manager enforcing scope teardown for `FakeAsyncProcessRunner`."""

    def __init__(
        self,
        runner: "FakeAsyncProcessRunner",
        request: ProcessRequest,
    ) -> None:
        self._runner = runner
        self._request = request
        self._entered = False
        self._proc: AsyncManagedProcess | None = None

    async def __aenter__(self) -> AsyncManagedProcess:
        if self._entered:
            msg = (
                "FakeAsyncProcessRunner.start() context managers cannot be entered more than once"
            )
            raise RuntimeError(msg)
        self._entered = True

        if not self._request.argv:
            msg = "Cannot start a process with an empty command"
            raise ToolExecutionError(msg)

        await _fake_checkpoint()
        self._runner.started_calls.append(self._request)
        proc: AsyncManagedProcess | None = None
        with anyio.move_on_after(_FAKE_SCOPE_TIMEOUT_SECONDS, shield=True):
            proc = await self._runner.create_managed_process(self._request)
        assert proc is not None  # noqa: S101  In-memory fake creation always completes in budget.
        self._runner.started_processes.append(proc)
        try:
            await _fake_checkpoint()
        except BaseException:
            with anyio.move_on_after(_FAKE_SCOPE_TIMEOUT_SECONDS, shield=True):
                await proc.terminate()
            raise
        self._proc = proc
        return proc

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_val, exc_tb
        if self._proc is not None:
            with anyio.move_on_after(_FAKE_SCOPE_TIMEOUT_SECONDS, shield=True):
                await self._proc.terminate()
            if exc_type is None:
                await _fake_checkpoint()


class FakeAsyncProcessRunner:
    """In-memory AsyncProcessRunnerProtocol fake recording calls and enforcing scope teardown."""

    def __init__(
        self,
        handler: (
            Callable[[ProcessRequest], ProcessResult | Awaitable[ProcessResult]] | None
        ) = None,
        *,
        start_handler: (
            Callable[[ProcessRequest], AsyncManagedProcess | Awaitable[AsyncManagedProcess]] | None
        ) = None,
        thread_limiter_tokens: int = DEFAULT_THREAD_LIMITER_TOKENS,
    ) -> None:
        """Configure optional sync/async run and start handlers and worker-thread limiter."""
        if isinstance(thread_limiter_tokens, bool) or thread_limiter_tokens < 1:
            msg = (
                f"thread_limiter_tokens must be a positive integer, got {thread_limiter_tokens!r}"
            )
            raise ValueError(msg)
        self._handler = handler
        self._start_handler = start_handler
        self._thread_limiter_tokens = thread_limiter_tokens
        self._thread_limiter: anyio.CapacityLimiter | None = None
        self.calls: list[ProcessRequest] = []
        self.started_calls: list[ProcessRequest] = []
        self.started_processes: list[AsyncManagedProcess] = []

    def thread_limiter(self) -> anyio.CapacityLimiter:
        """Return this fake runner's lazily created CapacityLimiter inside the active loop."""
        if self._thread_limiter is None:
            self._thread_limiter = anyio.CapacityLimiter(self._thread_limiter_tokens)
        return self._thread_limiter

    async def create_managed_process(self, request: ProcessRequest) -> AsyncManagedProcess:
        """Create the fake managed process handle for `request`."""
        if self._start_handler is not None:
            created = self._start_handler(request)
            proc = await created if inspect.isawaitable(created) else created
            if isinstance(proc, FakeAsyncManagedProcess) and request.stdio is StdioMode.INHERIT:
                proc.set_stdio_mode(StdioMode.INHERIT)
            return proc
        return FakeAsyncManagedProcess(
            owned_ports=_extract_port_flag(request.argv),
            stdio=request.stdio,
        )

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Record `request` and return the handler's ProcessResult, honouring timeout and stdio."""
        if not request.argv:
            msg = "Cannot run a process with an empty command"
            raise ToolExecutionError(msg)

        await _fake_checkpoint()
        self.calls.append(request)
        if self._handler is None:
            return ProcessResult(returncode=0, stdout="", stderr="")
        raw = self._handler(request)
        if not inspect.isawaitable(raw):
            res = raw
        elif request.timeout_seconds is not None:
            timed_result: ProcessResult | None = None
            with anyio.move_on_after(request.timeout_seconds) as scope:
                timed_result = await raw
            if scope.cancelled_caught or timed_result is None:
                return ProcessResult(
                    returncode=-signal.SIGTERM,
                    stdout="",
                    stderr="",
                    timed_out=True,
                )
            res = timed_result
        else:
            res = await raw

        if request.stdio is StdioMode.INHERIT:
            return ProcessResult(
                returncode=res.returncode,
                stdout="",
                stderr="",
                timed_out=res.timed_out,
            )
        return res

    def start(
        self,
        request: ProcessRequest,
    ) -> AbstractAsyncContextManager[AsyncManagedProcess]:
        """Return an async context manager yielding a scope-owned fake managed process."""
        return _FakeManagedProcessContext(self, request)


class FakePortAllocator:
    """Deterministic PortAllocator fake returning scripted or sequential port numbers."""

    def __init__(
        self,
        ports: Sequence[int] | None = None,
        *,
        start: int = 41_000,
    ) -> None:
        """Configure optional scripted ports and the sequential fallback starting port."""
        self._queue: list[int] = [] if ports is None else list(ports)
        self._next = start
        self.allocated: list[int] = []

    def allocate(self) -> int:
        """Return the next scripted port, or increment sequentially once scripted ports drain."""
        if self._queue:
            port = self._queue.pop(0)
        else:
            port = self._next
            self._next += 1
        self.allocated.append(port)
        return port


class FakeVirtualizationProbe:
    """In-memory VirtualizationProbe fake returning a scripted availability result."""

    def __init__(
        self,
        *,
        available: bool,
        detail: str | None = None,
    ) -> None:
        """Configure the scripted availability flag and optional diagnostic detail."""
        self._available = available
        self._detail = (
            detail
            if detail is not None
            else (
                "fake virtualization available" if available else "fake virtualization unavailable"
            )
        )
        self.calls: list[str] = []

    async def probe(self, *, system: str) -> VirtualizationStatus:
        """Record the probed OS name and return the scripted VirtualizationStatus."""
        await _fake_checkpoint()
        self.calls.append(system)
        return VirtualizationStatus(available=self._available, detail=self._detail)


@dataclass(frozen=True)
class PatchCall:
    """Recorded invocation of `FakePatchApplier.apply`."""

    patch_text: str
    target_root: Path
    patch_path: Path
    allowed_targets: frozenset[Path] | None = None


class FakePatchApplier:
    """In-memory PatchApplier fake that records calls and runs an optional handler or error."""

    def __init__(
        self,
        *,
        handler: Callable[..., None] | None = None,
        error: Exception | None = None,
    ) -> None:
        """Configure an optional callback or exception for `apply`."""
        self._handler = handler
        self._error = error
        self.calls: list[PatchCall] = []

    def apply(
        self,
        *,
        patch_text: str,
        target_root: Path,
        patch_path: Path,
        allowed_targets: frozenset[Path] | None = None,
    ) -> None:
        """Record the call and raise the configured error or invoke the optional handler."""
        self.calls.append(
            PatchCall(
                patch_text=patch_text,
                target_root=target_root,
                patch_path=patch_path,
                allowed_targets=allowed_targets,
            )
        )
        if self._error is not None:
            raise self._error
        if self._handler is not None:
            self._handler(patch_text=patch_text, target_root=target_root, patch_path=patch_path)
