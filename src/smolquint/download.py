# Copyright 2026 Steven Cutting
"""HTTPS-only downloader seam on `httpx2` (decisions 0015, 0025)."""

import ssl
from pathlib import Path
from typing import Protocol

import httpx2

import smolquint
from smolquint.errors import DownloadError

DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 120.0
MAX_REDIRECTS = 10


class Downloader(Protocol):
    """Seam for downloading a pinned tool artifact to a local staging path."""

    async def download(self, url: str, destination: Path) -> None:
        """Download `url` and write its raw bytes to `destination`."""


async def _require_https(request: httpx2.Request) -> None:
    """Refuse to send a request over anything but HTTPS; httpx2 calls this for every redirect."""
    if request.url.scheme != "https":
        msg = f"Refusing non-HTTPS download URL: {str(request.url)!r}"
        raise DownloadError(msg)


def _describe_error(exc: Exception) -> str:
    """Return a one-line description; timeouts carry no message, so fall back to the type."""
    if isinstance(exc, httpx2.HTTPStatusError):
        return f"HTTP {exc.response.status_code} {exc.response.reason_phrase}".rstrip()
    return str(exc) or type(exc).__name__


class HttpxDownloader:
    """Production downloader: certificate-checked HTTPS, honouring the system's proxy settings."""

    def __init__(self, *, timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS) -> None:
        """Configure how long any single connect, read, or write may stall."""
        self._timeout_seconds = timeout_seconds

    async def download(self, url: str, destination: Path) -> None:
        """Stream `url` into `destination`, which callers must treat as partial on failure."""
        try:
            async with (
                httpx2.AsyncClient(
                    verify=ssl.create_default_context(),
                    timeout=self._timeout_seconds,
                    follow_redirects=True,
                    max_redirects=MAX_REDIRECTS,
                    event_hooks={"request": [_require_https]},
                    headers={
                        "User-Agent": f"smolquint/{smolquint.__version__}",
                        # Checksums cover the published bytes, so never ask for an encoding.
                        "Accept-Encoding": "identity",
                    },
                ) as client,
                client.stream("GET", url) as response,
            ):
                response.raise_for_status()
                with destination.open("wb") as file:
                    async for chunk in response.aiter_raw():
                        file.write(chunk)
        # httpx2 raises ImportError for a SOCKS proxy and ValueError for an unknown proxy scheme.
        except (httpx2.HTTPError, httpx2.InvalidURL, ImportError, ValueError, OSError) as exc:
            msg = f"Failed to download {url}: {_describe_error(exc)}"
            raise DownloadError(msg) from exc
