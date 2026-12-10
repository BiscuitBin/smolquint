# Copyright 2026 Steven Cutting
"""In-memory fakes for Downloader, ProcessRunner, and PortAllocator seams (decision 0015)."""

import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from smolquint.capabilities import VirtualizationStatus
from smolquint.errors import DownloadError
from smolquint.process import ManagedProcess, ProcessRequest, ProcessResult


@dataclass(frozen=True)
class DownloadCall:
    """Recorded invocation of `FakeDownloader.download`."""

    url: str
    destination: Path


class FakeDownloader:
    """In-memory Downloader fake backed by URL payloads and optional scripted errors."""

    def __init__(
        self,
        payloads: Mapping[str, bytes] | None = None,
        *,
        errors: Mapping[str, Exception] | None = None,
    ) -> None:
        """Configure canned URL payloads and optional exceptions per URL."""
        self._payloads: dict[str, bytes] = {} if payloads is None else dict(payloads)
        self._errors: dict[str, Exception] = {} if errors is None else dict(errors)
        self.calls: list[DownloadCall] = []

    def download(self, url: str, destination: Path) -> None:
        """Record the call and write the canned payload or raise the configured error."""
        self.calls.append(DownloadCall(url=url, destination=destination))
        if url in self._errors:
            raise self._errors[url]
        if url not in self._payloads:
            msg = f"Unexpected download URL in FakeDownloader: {url}"
            raise DownloadError(msg)
        destination.write_bytes(self._payloads[url])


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

    def probe(self, *, system: str) -> VirtualizationStatus:
        """Record the probed OS name and return the scripted VirtualizationStatus."""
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
