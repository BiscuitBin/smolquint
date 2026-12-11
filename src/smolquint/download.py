# Copyright 2026 Steven Cutting
"""Async HTTPS-only downloader seam on `httpx2` (decisions 0015, 0024, 0025)."""

from __future__ import annotations

import contextlib
import importlib.util
import math
import os
import ssl
import tempfile
from collections.abc import AsyncIterable, AsyncIterator, Generator, Iterable
from pathlib import Path
from typing import IO, Protocol
from urllib.parse import urlparse
from urllib.request import (  # type: ignore[attr-defined]  # noqa: TID251  pure env parsing for parity; no blocking I/O
    getproxies_environment,
    proxy_bypass_environment,
)

import anyio
import httpcore2
import httpx2

import smolquint
from smolquint.async_process import DEFAULT_THREAD_LIMITER_TOKENS
from smolquint.errors import DownloadError

DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 120.0
DEFAULT_CHUNK_SIZE = 65_536
DEFAULT_MAX_REDIRECTS = 10
DEFAULT_CLIENT_CLOSE_TIMEOUT_SECONDS = 5.0

_HTTPCORE_EXC_MAP: tuple[tuple[type[Exception], type[httpx2.HTTPError]], ...] = (
    (httpcore2.ConnectTimeout, httpx2.ConnectTimeout),
    (httpcore2.ReadTimeout, httpx2.ReadTimeout),
    (httpcore2.WriteTimeout, httpx2.WriteTimeout),
    (httpcore2.PoolTimeout, httpx2.PoolTimeout),
    (httpcore2.TimeoutException, httpx2.TimeoutException),
    (httpcore2.ConnectError, httpx2.ConnectError),
    (httpcore2.ReadError, httpx2.ReadError),
    (httpcore2.WriteError, httpx2.WriteError),
    (httpcore2.NetworkError, httpx2.NetworkError),
    (httpcore2.ProxyError, httpx2.ProxyError),
    (httpcore2.UnsupportedProtocol, httpx2.UnsupportedProtocol),
    (httpcore2.RemoteProtocolError, httpx2.RemoteProtocolError),
    (httpcore2.LocalProtocolError, httpx2.LocalProtocolError),
    (httpcore2.ProtocolError, httpx2.ProtocolError),
)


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
        msg = f"Refusing non-HTTPS download URL: {str(target)!r}"
        raise DownloadError(msg)


def build_ssl_context() -> ssl.SSLContext:
    """Build a verified TLS 1.2+ SSL context honoring both `SSL_CERT_FILE` and `SSL_CERT_DIR`."""
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _resolve_proxy_for_url(url: httpx2.URL) -> str | None:
    """Resolve the proxy for `url` using `urllib.request` pure environment parity."""
    proxies = getproxies_environment()
    proxy_url = proxies.get(url.scheme)
    if not proxy_url:
        return None
    host = url.host
    if host:
        if url.port is not None:
            host_with_port = f"[{host}]:{url.port}" if ":" in host else f"{host}:{url.port}"
        else:
            host_with_port = host
        if proxy_bypass_environment(host_with_port, proxies):
            return None
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    return proxy_url


@contextlib.contextmanager
def _map_httpcore_exceptions() -> Generator[None]:
    """Map `httpcore2` transport exceptions to their `httpx2` counterparts."""
    try:
        yield
    except Exception as exc:
        for from_exc, to_exc in _HTTPCORE_EXC_MAP:
            if isinstance(exc, from_exc):
                raise to_exc(str(exc)) from exc
        raise


def _first_non_empty_cause(exc: BaseException) -> str | None:
    """Walk `__cause__` / `__context__` to locate the first non-empty `Exception` message."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, Exception):
            text = str(current).strip()
            if text:
                return text
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return None


_TIMEOUT_MESSAGES: tuple[tuple[type[BaseException], str], ...] = (
    (httpx2.ReadTimeout, "read timed out"),
    (httpx2.ConnectTimeout, "connect timed out"),
    (httpx2.WriteTimeout, "write timed out"),
    (httpx2.PoolTimeout, "connection pool timed out"),
    (httpx2.TimeoutException, "timed out"),
    (TimeoutError, "timed out"),
)


def _format_download_error(exc: Exception) -> str:
    """Format HTTP, timeout, and network errors with base `urllib.request` parity."""
    if isinstance(exc, httpx2.HTTPStatusError):
        code = exc.response.status_code
        reason = exc.response.reason_phrase
        return f"HTTP Error {code}: {reason}" if reason else f"HTTP Error {code}"

    text = str(exc).strip()
    if text:
        return text

    for timeout_cls, message in _TIMEOUT_MESSAGES:
        if isinstance(exc, timeout_cls):
            return message

    detail = _first_non_empty_cause(exc)
    return detail if detail is not None else type(exc).__name__


class _ClosingNetworkStream(httpcore2.AsyncNetworkStream):
    """Wrap an `httpcore2` stream so cancellation during `start_tls` closes the socket."""

    def __init__(
        self,
        inner: httpcore2.AsyncNetworkStream,
        *,
        tracker: set[_ClosingNetworkStream],
        close_timeout: float,
    ) -> None:
        self._inner = inner
        self._tracker = tracker
        self._close_timeout = close_timeout
        self._closed = False
        tracker.add(self)

    async def read(
        self,
        max_bytes: int,
        timeout: float | None = None,  # noqa: ASYNC109  Required by httpcore2 interface.
    ) -> bytes:
        return await self._inner.read(max_bytes, timeout=timeout)

    async def write(
        self,
        buffer: bytes,
        timeout: float | None = None,  # noqa: ASYNC109  Required by httpcore2 interface.
    ) -> None:
        await self._inner.write(buffer, timeout=timeout)

    async def aclose(self) -> None:
        self._tracker.discard(self)
        if self._closed:
            return
        self._closed = True
        with (
            anyio.move_on_after(self._close_timeout, shield=True),
            contextlib.suppress(Exception),
        ):
            await self._inner.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109  Required by httpcore2 interface.
    ) -> httpcore2.AsyncNetworkStream:
        try:
            upgraded = await self._inner.start_tls(
                ssl_context=ssl_context,
                server_hostname=server_hostname,
                timeout=timeout,
            )
        except BaseException:
            await self.aclose()
            raise
        self._tracker.discard(self)
        self._closed = True
        return _ClosingNetworkStream(
            upgraded,
            tracker=self._tracker,
            close_timeout=self._close_timeout,
        )

    def get_extra_info(self, info: str) -> object:
        return self._inner.get_extra_info(info)


class _ClosingNetworkBackend(httpcore2.AsyncNetworkBackend):
    """AnyIO network backend tracking open streams for shielded cleanup on cancel."""

    def __init__(self, *, close_timeout: float) -> None:
        self._inner = httpcore2.AnyIOBackend()
        self._close_timeout = close_timeout
        self._open_streams: set[_ClosingNetworkStream] = set()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  Required by httpcore2 interface.
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        stream = await self._inner.connect_tcp(
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _ClosingNetworkStream(
            stream,
            tracker=self._open_streams,
            close_timeout=self._close_timeout,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109  Required by httpcore2 interface.
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:  # pragma: no cover  HTTPS downloads use TCP only.
        stream = await self._inner.connect_unix_socket(
            path=path,
            timeout=timeout,
            socket_options=socket_options,
        )
        return _ClosingNetworkStream(
            stream,
            tracker=self._open_streams,
            close_timeout=self._close_timeout,
        )

    async def sleep(self, seconds: float) -> None:  # pragma: no cover  No transport retries.
        await self._inner.sleep(seconds)

    async def aclose(self) -> None:
        with anyio.move_on_after(self._close_timeout, shield=True):
            for stream in list(self._open_streams):
                await stream.aclose()


class _RawHttpcoreStream(httpx2.AsyncByteStream):
    """Adapt an `httpcore2` async byte stream to `httpx2.AsyncByteStream` with shielded close."""

    def __init__(self, httpcore_stream: AsyncIterable[bytes], *, close_timeout: float) -> None:
        self._httpcore_stream = httpcore_stream
        self._close_timeout = close_timeout

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _map_httpcore_exceptions():
            async for part in self._httpcore_stream:
                yield part

    async def aclose(self) -> None:
        close_fn = getattr(self._httpcore_stream, "aclose", None)
        if close_fn is not None:
            with anyio.move_on_after(self._close_timeout, shield=True):
                await close_fn()


class _ProxyAwareTransport(httpx2.AsyncBaseTransport):
    """Transport resolving per-request proxies with urllib parity and shielded stream cleanup."""

    def __init__(self, *, ssl_context: ssl.SSLContext, close_timeout: float) -> None:
        self._ssl_context = ssl_context
        self._close_timeout = close_timeout
        self._backend = _ClosingNetworkBackend(close_timeout=close_timeout)
        self._pools: dict[str | None, httpcore2.AsyncConnectionPool] = {}

    @property
    def ssl_context(self) -> ssl.SSLContext:
        """Return the TLS 1.2+ SSL context configured on this transport."""
        return self._ssl_context

    def _pool_for_proxy(self, proxy_url: str | None) -> httpcore2.AsyncConnectionPool:
        if proxy_url in self._pools:
            return self._pools[proxy_url]

        pool: httpcore2.AsyncConnectionPool
        if proxy_url is None:
            pool = httpcore2.AsyncConnectionPool(
                ssl_context=self._ssl_context,
                network_backend=self._backend,
            )
        else:
            parsed_proxy = httpx2.Proxy(url=proxy_url)
            scheme = parsed_proxy.url.scheme
            if scheme in {"http", "https"}:
                pool = httpcore2.AsyncHTTPProxy(
                    proxy_url=httpcore2.URL(
                        scheme=parsed_proxy.url.raw_scheme,
                        host=parsed_proxy.url.raw_host,
                        port=parsed_proxy.url.port,
                        target=parsed_proxy.url.raw_path,
                    ),
                    proxy_auth=parsed_proxy.raw_auth,
                    proxy_headers=parsed_proxy.headers.raw,
                    proxy_ssl_context=self._ssl_context if scheme == "https" else None,
                    ssl_context=self._ssl_context,
                    network_backend=self._backend,
                )
            elif scheme in {"socks5", "socks5h"}:
                if importlib.util.find_spec("socksio") is None:
                    msg = (
                        "Using SOCKS proxy, but the 'socksio' package is not installed. "
                        f"Cannot route download through {proxy_url!r}."
                    )
                    raise ImportError(msg)
                pool = httpcore2.AsyncSOCKSProxy(  # pragma: no cover  Optional socksio dep.
                    proxy_url=httpcore2.URL(
                        scheme=parsed_proxy.url.raw_scheme,
                        host=parsed_proxy.url.raw_host,
                        port=parsed_proxy.url.port,
                        target=parsed_proxy.url.raw_path,
                    ),
                    proxy_auth=parsed_proxy.raw_auth,
                    ssl_context=self._ssl_context,
                    network_backend=self._backend,
                )
            else:
                msg = (
                    "Proxy protocol must be 'http', 'https', 'socks5', or 'socks5h', "
                    f"got {scheme!r}."
                )
                raise ValueError(msg)

        self._pools[proxy_url] = pool
        return pool

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        assert isinstance(request.stream, httpx2.AsyncByteStream)  # noqa: S101  httpx2 contract.
        proxy_url = _resolve_proxy_for_url(request.url)
        pool = self._pool_for_proxy(proxy_url)
        core_req = httpcore2.Request(
            method=request.method,
            url=httpcore2.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_httpcore_exceptions():
            core_resp = await pool.handle_async_request(core_req)
        assert isinstance(core_resp.stream, AsyncIterable)  # noqa: S101  httpcore2 contract.
        return httpx2.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_RawHttpcoreStream(core_resp.stream, close_timeout=self._close_timeout),
            extensions=core_resp.extensions,
        )

    async def aclose(self) -> None:
        with anyio.move_on_after(self._close_timeout, shield=True):
            for pool in list(self._pools.values()):
                with contextlib.suppress(Exception):
                    await pool.aclose()
            self._pools.clear()
            await self._backend.aclose()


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
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
    ) -> None:
        """Configure timeout, streaming chunk size, redirect limit, and write limiter."""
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
        if isinstance(max_redirects, bool) or max_redirects < 0:
            msg = f"max_redirects must be a non-negative integer, got {max_redirects!r}"
            raise ValueError(msg)
        self._timeout_seconds = float(timeout_seconds)
        self._chunk_size = chunk_size
        self._thread_limiter = thread_limiter
        self._thread_limiter_tokens = thread_limiter_tokens
        self._max_redirects = max_redirects
        self._close_timeout_seconds = DEFAULT_CLIENT_CLOSE_TIMEOUT_SECONDS

    def thread_limiter(self) -> anyio.CapacityLimiter:
        """Return this downloader's lazily created CapacityLimiter inside the active loop."""
        if self._thread_limiter is None:
            self._thread_limiter = anyio.CapacityLimiter(self._thread_limiter_tokens)
        return self._thread_limiter

    def _create_client(self) -> httpx2.AsyncClient:
        """Create a fresh HTTPS-only, TLS 1.2+ `httpx2.AsyncClient` for one download."""
        transport = _ProxyAwareTransport(
            ssl_context=build_ssl_context(),
            close_timeout=self._close_timeout_seconds,
        )
        return httpx2.AsyncClient(
            transport=transport,
            follow_redirects=True,
            max_redirects=self._max_redirects,
            timeout=httpx2.Timeout(self._timeout_seconds),
            headers={
                "User-Agent": f"smolquint/{smolquint.__version__}",
                "Accept-Encoding": "identity",
            },
            event_hooks={
                "request": [_require_https_request],
                "response": [_require_https_redirect],
            },
            trust_env=False,
        )

    async def download(self, url: str, destination: Path) -> None:
        """Stream raw bytes from `url` over HTTPS to a temp file and atomically replace target."""
        _require_https(url)
        await _cancel_checkpoint()

        limiter = self.thread_limiter()
        tmp_path: Path | None = None
        client: httpx2.AsyncClient | None = None
        try:
            client = self._create_client()
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                out_fh, tmp_path = _open_temp_file(destination)
                try:
                    async for chunk in response.aiter_raw(chunk_size=self._chunk_size):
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
        except (
            httpx2.HTTPError,
            httpx2.InvalidURL,
            ImportError,
            ValueError,
            OSError,
            TimeoutError,
        ) as exc:
            detail = _format_download_error(exc)
            msg = f"Failed to download {url}: {detail}"
            raise DownloadError(msg) from exc
        finally:
            if client is not None:
                with (
                    anyio.move_on_after(self._close_timeout_seconds, shield=True),
                    contextlib.suppress(Exception),
                ):
                    await client.aclose()
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
