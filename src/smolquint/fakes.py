# Copyright 2026 Steven Cutting
"""In-memory fakes for Downloader and ProcessRunner seams used by offline tests (decision 0015)."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from smolquint.capabilities import VirtualizationStatus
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
