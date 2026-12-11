# Copyright 2026 Steven Cutting
"""HTTPS-only downloader seam (decision 0015)."""

import ssl
import urllib.error
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Protocol
from urllib.parse import urlparse

import smolquint
from smolquint.errors import DownloadError

DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 120.0
DEFAULT_CHUNK_SIZE = 65_536


class Downloader(Protocol):
    """Seam for downloading a pinned tool artifact to a local staging path."""

    def download(self, url: str, destination: Path) -> None:
        """Download `url` and write its raw bytes to `destination`."""


def _require_https(url: str) -> None:
    """Reject any URL whose scheme is not `https`."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        msg = f"Refusing non-HTTPS download URL: {url!r}"
        raise DownloadError(msg)


class HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that rejects downgrades to non-HTTPS URLs."""

    def redirect_request(  # noqa: PLR0913, PLR0917  Overrides stdlib HTTPRedirectHandler.redirect_request.
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Ensure redirect targets remain HTTPS before delegating to stdlib."""
        _require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_default_opener() -> urllib.request.OpenerDirector:
    """Build an HTTPS-only urllib opener enforcing TLS 1.2 or newer."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        HttpsOnlyRedirectHandler(),
    )


class UrllibDownloader:
    """Production downloader using Python stdlib HTTPS streaming with TLS 1.2+."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        """Configure download timeout, streaming chunk size, and optional opener."""
        self._timeout_seconds = timeout_seconds
        self._chunk_size = chunk_size
        self._opener = _build_default_opener() if opener is None else opener

    def download(self, url: str, destination: Path) -> None:
        """Stream `url` over HTTPS into `destination`, wrapping failures in DownloadError."""
        _require_https(url)
        request = urllib.request.Request(  # noqa: S310  Scheme validated as https immediately above.
            url,
            headers={"User-Agent": f"smolquint/{smolquint.__version__}"},
        )
        try:
            with (
                self._opener.open(request, timeout=self._timeout_seconds) as response,
                destination.open("wb") as out_fh,
            ):
                while chunk := response.read(self._chunk_size):
                    out_fh.write(chunk)
        except DownloadError:
            raise
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            msg = f"Failed to download {url}: {exc}"
            raise DownloadError(msg) from exc
