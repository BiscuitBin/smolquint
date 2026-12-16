# Copyright 2026 Steven Cutting
"""In-memory fakes for Downloader, ProcessRunner, and PortAllocator seams (decision 0015)."""

import contextlib
import inspect
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import anyio
import anyio.lowlevel

from smolquint.capabilities import VirtualizationStatus
from smolquint.errors import DownloadError
from smolquint.process import (
    ManagedProcess,
    ProcessRequest,
    ProcessResult,
)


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
        await anyio.lowlevel.checkpoint()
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


def _extract_port_flag(argv: tuple[str, ...]) -> set[int]:
    """Extract `--port=<N>` from a fake server command line when present."""
    for arg in argv:
        if arg.startswith("--port="):
            raw = arg.removeprefix("--port=")
            if raw.isdigit():
                return {int(raw)}
    return set()


class FakeManagedProcess:
    """In-memory ManagedProcess fake with owned ports and a scripted or awaited exit."""

    def __init__(
        self,
        *,
        owned_ports: set[int] | None = None,
        exit_result: ProcessResult | None = None,
        pid: int = 10_000,
        wait_handler: Callable[["FakeManagedProcess"], Awaitable[ProcessResult]] | None = None,
    ) -> None:
        """Configure owned listener ports, an optional exit result or wait hook, and the PID."""
        self._owned_ports: set[int] = set() if owned_ports is None else set(owned_ports)
        self._exit_result = exit_result
        self._pid = pid
        self._wait_handler = wait_handler
        self._exited = anyio.Event()
        self.terminated = False
        self.signals: list[int] = []

    @property
    def pid(self) -> int:
        """Return the synthetic PID for this fake managed process."""
        return self._pid

    @property
    def returncode(self) -> int | None:
        """Return the exit code once exited or terminated, otherwise None."""
        return None if self._exit_result is None else self._exit_result.returncode

    def finish(self, result: ProcessResult) -> None:
        """Exit with `result`, unless this fake process has already exited."""
        if self._exit_result is None:
            self._exit_result = result
        self._exited.set()

    async def wait(self) -> int:
        """Wait until this fake process exits and return its exit code."""
        await anyio.lowlevel.checkpoint()
        if self._exit_result is None and self._wait_handler is not None:
            self.finish(await self._wait_handler(self))
        if self._exit_result is None:
            await self._exited.wait()
        assert self._exit_result is not None  # noqa: S101  `finish` sets it before the event.
        return self._exit_result.returncode

    def send_signal(self, sig: signal.Signals | int) -> None:
        """Record `sig` if this fake process is still running."""
        if self._exit_result is None:
            self.signals.append(int(sig))

    async def owns_tcp_port(self, port: int) -> bool:
        """Return True iff this fake process is running and owns `port`."""
        await anyio.lowlevel.checkpoint()
        return self._exit_result is None and port in self._owned_ports

    async def terminate(self) -> ProcessResult:
        """Stop the fake process if it is still running and return its exit result."""
        await anyio.lowlevel.checkpoint()
        self.terminated = True
        self.finish(ProcessResult(returncode=-signal.SIGTERM, stdout="", stderr=""))
        assert self._exit_result is not None  # noqa: S101  Set by `finish`.
        return self._exit_result


class FakeProcessRunner:
    """In-memory ProcessRunner fake recording calls and terminating processes on scope exit."""

    def __init__(
        self,
        handler: (
            Callable[[ProcessRequest], ProcessResult | Awaitable[ProcessResult]] | None
        ) = None,
        *,
        start_handler: Callable[[ProcessRequest], ManagedProcess] | None = None,
    ) -> None:
        """Configure optional handlers producing `run` results and `start` processes."""
        self._handler = handler
        self._start_handler = start_handler
        self.calls: list[ProcessRequest] = []
        self.started_calls: list[ProcessRequest] = []
        self.started_processes: list[ManagedProcess] = []

    async def run(self, request: ProcessRequest) -> ProcessResult:
        """Record `request` and return the handler's result, timing out an async handler."""
        await anyio.lowlevel.checkpoint()
        self.calls.append(request)
        if self._handler is None:
            return ProcessResult(returncode=0, stdout="", stderr="")
        outcome = self._handler(request)
        if not inspect.isawaitable(outcome):
            return outcome
        with anyio.move_on_after(request.timeout_seconds):
            return await outcome
        return ProcessResult(returncode=-signal.SIGTERM, stdout="", stderr="", timed_out=True)

    @contextlib.asynccontextmanager
    async def start(self, request: ProcessRequest) -> AsyncIterator[ManagedProcess]:
        """Record `request` and yield a fake process that is terminated on scope exit."""
        await anyio.lowlevel.checkpoint()
        self.started_calls.append(request)
        proc: ManagedProcess = (
            FakeManagedProcess(owned_ports=_extract_port_flag(request.argv))
            if self._start_handler is None
            else self._start_handler(request)
        )
        self.started_processes.append(proc)
        try:
            yield proc
        finally:
            with anyio.CancelScope(shield=True):
                await proc.terminate()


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
        await anyio.lowlevel.checkpoint()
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
