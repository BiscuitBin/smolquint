# Copyright 2026 Steven Cutting
"""Async HTTPS-only downloader seam on `httpx2` (decisions 0015, 0024, 0025)."""

import contextlib
import math
import os
import ssl
import tempfile
from pathlib import Path
from typing import IO, Protocol
from urllib.parse import urlparse

import anyio
import httpx2

import smolquint
from smolquint.async_process import DEFAULT_THREAD_LIMITER_TOKENS
from smolquint.errors import DownloadError

DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 120.0
DEFAULT_CHUNK_SIZE = 65_536


class Downloader(Protocol):
    """Async seam for downloading a pinned tool artifact to a local staging path."""

    async def download(self, url: str, destination: Path) -> None:
        """Download `url` and stream its raw bytes to `destination`."""


async def _cancel_checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


def _require_https(url: str) -> None:
    """Reject any URL whose scheme is not `https`."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        msg = f"Refusing non-HTTPS download URL: {url!r}"
        raise DownloadError(msg)


async def _require_https_request(request: httpx2.Request) -> None:
    """Event hook rejecting any outbound request whose URL scheme is not `https`."""
    if request.url.scheme != "https":
        msg = f"Refusing non-HTTPS download URL: {str(request.url)!r}"
        raise DownloadError(msg)


async def _require_https_redirect(response: httpx2.Response) -> None:
    """Event hook rejecting redirects to non-HTTPS targets before reading the body."""
    if not response.has_redirect_location:
        return
    location = response.headers.get("location", "")
    try:
        target = httpx2.URL(location)
        if target.is_relative_url:
            target = response.request.url.join(target)
    except httpx2.InvalidURL as exc:
        msg = f"Invalid redirect URL {location!r} from {response.request.url}: {exc}"
        raise DownloadError(msg) from exc
    if target.scheme != "https":
        msg = f"Refusing non-HTTPS redirect URL: {str(target)!r}"
        raise DownloadError(msg)


def build_ssl_context() -> ssl.SSLContext:
    """Build a verified TLS 1.2+ SSL context matching `httpx2`'s platform trust store."""
    context = httpx2.create_ssl_context(verify=True, trust_env=True)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _open_temp_file(destination: Path) -> tuple[IO[bytes], Path]:
    """Create and open a private temporary sibling file for atomic download streaming."""
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    try:
        fh = os.fdopen(fd, "wb")
    except BaseException:  # pragma: no cover  os.fdopen on a valid mkstemp fd rarely fails.
        os.close(fd)
        with contextlib.suppress(OSError):
            Path(raw_tmp).unlink(missing_ok=True)
        raise
    return fh, Path(raw_tmp)


class HttpxDownloader:
    """Production async downloader using `httpx2.AsyncClient` with HTTPS and TLS 1.2+."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        thread_limiter: anyio.CapacityLimiter | None = None,
        thread_limiter_tokens: int = DEFAULT_THREAD_LIMITER_TOKENS,
    ) -> None:
        """Configure timeout, streaming chunk size, and worker-thread write limiter."""
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            msg = f"timeout_seconds must be a finite positive number, got {timeout_seconds!r}"
            raise ValueError(msg)
        if isinstance(chunk_size, bool) or chunk_size <= 0:
            msg = f"chunk_size must be a positive integer, got {chunk_size!r}"
            raise ValueError(msg)
        if isinstance(thread_limiter_tokens, bool) or thread_limiter_tokens < 1:
            msg = (
                f"thread_limiter_tokens must be a positive integer, got {thread_limiter_tokens!r}"
            )
            raise ValueError(msg)
        self._timeout_seconds = float(timeout_seconds)
        self._chunk_size = chunk_size
        self._thread_limiter = thread_limiter
        self._thread_limiter_tokens = thread_limiter_tokens

    def thread_limiter(self) -> anyio.CapacityLimiter:
        """Return this downloader's lazily created CapacityLimiter inside the active loop."""
        if self._thread_limiter is None:
            self._thread_limiter = anyio.CapacityLimiter(self._thread_limiter_tokens)
        return self._thread_limiter

    def _create_client(self) -> httpx2.AsyncClient:
        """Create a fresh HTTPS-only, TLS 1.2+ `httpx2.AsyncClient` for one download."""
        return httpx2.AsyncClient(
            verify=build_ssl_context(),
            follow_redirects=True,
            timeout=httpx2.Timeout(self._timeout_seconds),
            headers={"User-Agent": f"smolquint/{smolquint.__version__}"},
            event_hooks={
                "request": [_require_https_request],
                "response": [_require_https_redirect],
            },
            trust_env=True,
        )

    async def download(self, url: str, destination: Path) -> None:
        """Stream `url` over HTTPS into a temp file and atomically replace `destination`."""
        _require_https(url)
        await _cancel_checkpoint()

        limiter = self.thread_limiter()
        tmp_path: Path | None = None
        try:
            async with (
                self._create_client() as client,
                client.stream("GET", url) as response,
            ):
                response.raise_for_status()
                out_fh, tmp_path = _open_temp_file(destination)
                try:
                    async for chunk in response.aiter_bytes(chunk_size=self._chunk_size):
                        await anyio.to_thread.run_sync(
                            out_fh.write,
                            chunk,
                            limiter=limiter,
                        )
                finally:
                    out_fh.close()
            await _cancel_checkpoint()
            assert tmp_path is not None  # noqa: S101  Assigned whenever stream entered.
            tmp_path.replace(destination)
            tmp_path = None
        except DownloadError:
            raise
        except (httpx2.HTTPError, httpx2.InvalidURL, OSError, TimeoutError) as exc:
            msg = f"Failed to download {url}: {exc}"
            raise DownloadError(msg) from exc
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
