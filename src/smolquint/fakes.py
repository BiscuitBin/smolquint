# Copyright 2026 Steven Cutting
"""In-memory fakes for Downloader, ProcessRunner, and PortAllocator seams (decision 0015)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from smolquint.errors import DownloadError
from smolquint.process import ProcessRequest, ProcessResult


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


class FakeProcessRunner:
    """In-memory ProcessRunner fake that records requests and delegates to a handler."""

    def __init__(
        self,
        handler: Callable[[ProcessRequest], ProcessResult] | None = None,
    ) -> None:
        """Configure an optional request handler; defaults to exit 0 with empty stdio."""
        self._handler = handler
        self.calls: list[ProcessRequest] = []

    def run(self, request: ProcessRequest) -> ProcessResult:
        """Record `request` and return the handler's ProcessResult."""
        self.calls.append(request)
        if self._handler is None:
            return ProcessResult(returncode=0, stdout="", stderr="")
        return self._handler(request)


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
