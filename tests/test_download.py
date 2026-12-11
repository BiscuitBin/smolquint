# Copyright 2026 Steven Cutting
"""Offline tests for the async `httpx2` downloader seam and async `FakeDownloader`."""

import contextlib
import math
import os
import select
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import httpx2
import pytest
import respx

import smolquint
from smolquint.download import HttpxDownloader, _require_https_request, build_ssl_context
from smolquint.errors import DownloadError
from smolquint.fakes import DownloadCall, FakeDownloader

EXPECTED_REDIRECT_CALLS = 2
SMALL_CHUNK_SIZE = 16


async def _checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


def _dir_names(path: Path) -> list[str]:
    """Return sorted directory entry names synchronously."""
    return sorted(entry.name for entry in path.iterdir())


def _write_bytes(path: Path, data: bytes) -> None:
    """Write small test fixture bytes synchronously."""
    path.write_bytes(data)


def _open_fd_count() -> int:
    """Return the number of currently open file descriptors in this process (Linux/macOS)."""
    for fd_dir in (Path("/proc/self/fd"), Path("/dev/fd")):
        if fd_dir.is_dir():
            return len(list(fd_dir.iterdir()))
    msg = "Neither /proc/self/fd nor /dev/fd exists on this platform"
    raise RuntimeError(msg)


def _wait_fd_byte(fd: int, timeout_seconds: float = 5.0) -> None:
    ready, _, _ = select.select([fd], [], [], timeout_seconds)
    if not ready:
        msg = f"Timed out waiting for readiness byte on fd {fd}"
        raise TimeoutError(msg)
    os.read(fd, 1)


def test_build_ssl_context_enforces_tls_1_2_and_certificate_verification() -> None:
    """The downloader SSL context requires TLS 1.2 or newer and strict certificate checks."""
    ctx = build_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"timeout_seconds": 0}, "timeout_seconds"),
        ({"timeout_seconds": -1.0}, "timeout_seconds"),
        ({"timeout_seconds": math.inf}, "timeout_seconds"),
        ({"timeout_seconds": math.nan}, "timeout_seconds"),
        ({"timeout_seconds": True}, "timeout_seconds"),
        ({"chunk_size": 0}, "chunk_size"),
        ({"chunk_size": -8}, "chunk_size"),
        ({"chunk_size": True}, "chunk_size"),
        ({"thread_limiter_tokens": 0}, "thread_limiter_tokens"),
        ({"thread_limiter_tokens": False}, "thread_limiter_tokens"),
    ],
)
def test_httpx_downloader_rejects_invalid_configuration(
    kwargs: dict[str, object],
    match: str,
) -> None:
    """Invalid timeout, chunk size, or limiter token counts raise ValueError."""
    with pytest.raises(ValueError, match=match):
        HttpxDownloader(**kwargs)  # type: ignore[arg-type]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.invalid/tool",
        "file:///etc/passwd",
        "ftp://example.invalid/tool",
        "/relative/path",
        "",
    ],
)
async def test_httpx_downloader_rejects_non_https_urls(
    tmp_path: Path,
    httpx2_mock: respx.Router,
    bad_url: str,
) -> None:
    """`HttpxDownloader` refuses any URL whose scheme is not `https` without network I/O."""
    dest = tmp_path / "out.bin"
    downloader = HttpxDownloader()

    with pytest.raises(DownloadError, match="HTTPS"):
        await downloader.download(bad_url, dest)

    assert not dest.exists()
    assert _dir_names(tmp_path) == []
    assert len(httpx2_mock.calls) == 0


@pytest.mark.anyio
async def test_require_https_request_hook_rejects_non_https_and_allows_https() -> None:
    """The outbound request event hook refuses non-HTTPS requests as defense in depth."""
    await _require_https_request(httpx2.Request("GET", "https://downloads.example.invalid/ok"))
    with pytest.raises(DownloadError, match="HTTPS"):
        await _require_https_request(httpx2.Request("GET", "http://downloads.example.invalid/bad"))


@pytest.mark.anyio
async def test_httpx_downloader_streams_chunks_and_sets_user_agent(
    tmp_path: Path,
    httpx2_mock: respx.Router,
) -> None:
    """`HttpxDownloader` streams chunks to a temp file, publishes atomically, and sets UA."""
    chunks = [b"chunk-one-0123456789", b"", b"chunk-two-abcdefghij", b"tail"]
    expected = b"".join(chunks)

    async def _body() -> AsyncIterator[bytes]:
        for piece in chunks:
            await _checkpoint()
            yield piece

    route = httpx2_mock.get("https://downloads.example.invalid/tool.bin").respond(
        200,
        content=_body(),
    )

    dest = tmp_path / "tool.bin"
    downloader = HttpxDownloader(chunk_size=SMALL_CHUNK_SIZE)
    await downloader.download("https://downloads.example.invalid/tool.bin", dest)

    assert route.called
    assert len(route.calls) == 1
    sent_ua = route.calls[0].request.headers["user-agent"]
    assert sent_ua == f"smolquint/{smolquint.__version__}"
    assert dest.read_bytes() == expected
    assert _dir_names(tmp_path) == ["tool.bin"]

    # Empty 200 payload publishes an empty regular file cleanly with no leftover temp file.
    httpx2_mock.get("https://downloads.example.invalid/empty.bin").respond(200, content=b"")
    empty_dest = tmp_path / "empty.bin"
    await downloader.download("https://downloads.example.invalid/empty.bin", empty_dest)
    assert empty_dest.read_bytes() == b""
    assert _dir_names(tmp_path) == ["empty.bin", "tool.bin"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("location", "final_url"),
    [
        (
            "https://cdn.example.invalid/assets/tool.bin",
            "https://cdn.example.invalid/assets/tool.bin",
        ),
        ("/assets/tool.bin", "https://downloads.example.invalid/assets/tool.bin"),
        ("//cdn.example.invalid/assets/tool.bin", "https://cdn.example.invalid/assets/tool.bin"),
    ],
)
async def test_httpx_downloader_follows_https_redirects(
    tmp_path: Path,
    httpx2_mock: respx.Router,
    location: str,
    final_url: str,
) -> None:
    """HTTPS-to-HTTPS (absolute, relative, and protocol-relative) redirects are followed."""
    payload = b"redirected-binary-bytes"
    start_route = httpx2_mock.get("https://downloads.example.invalid/start").respond(
        302,
        headers={"Location": location},
    )
    final_route = httpx2_mock.get(final_url).respond(200, content=payload)

    dest = tmp_path / "redirected.bin"
    downloader = HttpxDownloader()
    await downloader.download("https://downloads.example.invalid/start", dest)

    assert start_route.called
    assert final_route.called
    assert len(httpx2_mock.calls) == EXPECTED_REDIRECT_CALLS
    assert dest.read_bytes() == payload


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_location",
    [
        "http://insecure.example.invalid/tool.bin",
        "HTTP://insecure.example.invalid/tool.bin",
        "ftp://files.example.invalid/tool.bin",
        "file:///etc/passwd",
        "http:///no-host-downgrade",
    ],
)
async def test_httpx_downloader_rejects_non_https_redirects_before_connecting(
    tmp_path: Path,
    httpx2_mock: respx.Router,
    bad_location: str,
) -> None:
    """Redirects targeting non-HTTPS URLs raise DownloadError without contacting target."""
    httpx2_mock.get("https://downloads.example.invalid/start").respond(
        302,
        headers={"Location": bad_location},
    )

    dest = tmp_path / "blocked.bin"
    downloader = HttpxDownloader()
    with pytest.raises(DownloadError, match="HTTPS"):
        await downloader.download("https://downloads.example.invalid/start", dest)

    assert len(httpx2_mock.calls) == 1
    assert str(httpx2_mock.calls[0].request.url) == "https://downloads.example.invalid/start"
    assert not dest.exists()
    assert _dir_names(tmp_path) == []


@pytest.mark.anyio
async def test_httpx_downloader_wraps_http_status_network_redirect_and_os_errors(
    tmp_path: Path,
    httpx2_mock: respx.Router,
) -> None:
    """HTTP errors, transport errors, bad locations, and filesystem OSErrors -> DownloadError."""
    downloader = HttpxDownloader()

    # 1. HTTP 404 status error.
    httpx2_mock.get("https://downloads.example.invalid/missing").respond(404, text="not found")
    with pytest.raises(DownloadError, match="404"):
        await downloader.download(
            "https://downloads.example.invalid/missing",
            tmp_path / "missing.bin",
        )

    # 2. Transport connect error.
    httpx2_mock.get("https://downloads.example.invalid/offline").mock(
        side_effect=httpx2.ConnectError("network unreachable")
    )
    with pytest.raises(DownloadError, match="network unreachable"):
        await downloader.download(
            "https://downloads.example.invalid/offline",
            tmp_path / "offline.bin",
        )

    # 3. Invalid redirect Location header.
    httpx2_mock.get("https://downloads.example.invalid/bad-loc").respond(
        302,
        headers={"Location": "https://[::1"},
    )
    with pytest.raises(DownloadError, match="Invalid redirect URL"):
        await downloader.download(
            "https://downloads.example.invalid/bad-loc",
            tmp_path / "badloc.bin",
        )

    # 4. Unwritable destination parent (mkstemp OSError).
    httpx2_mock.get("https://downloads.example.invalid/ok").respond(200, content=b"ok-bytes")
    with pytest.raises(DownloadError, match="Failed to download"):
        await downloader.download(
            "https://downloads.example.invalid/ok",
            tmp_path / "no-such-parent" / "out.bin",
        )

    # 5. Atomic replace failure (destination is an existing directory) cleans up temp file.
    dir_dest = tmp_path / "existing-dir"
    dir_dest.mkdir()
    httpx2_mock.get("https://downloads.example.invalid/dir-collide").respond(200, content=b"data")
    with pytest.raises(DownloadError, match="Failed to download"):
        await downloader.download(
            "https://downloads.example.invalid/dir-collide",
            dir_dest,
        )

    assert _dir_names(tmp_path) == ["existing-dir"]


@pytest.mark.anyio
async def test_httpx_downloader_cancel_mid_download_closes_stream_and_leaves_no_partial_file(
    tmp_path: Path,
    httpx2_mock: respx.Router,
) -> None:
    """Cancelling mid-download closes stream and temp FD and leaves zero files behind."""
    first_chunk_written = anyio.Event()
    stream_closed = False

    async def _slow_stream() -> AsyncIterator[bytes]:
        nonlocal stream_closed
        try:
            yield b"A" * SMALL_CHUNK_SIZE
            first_chunk_written.set()
            await anyio.sleep(60)
            yield b"B" * SMALL_CHUNK_SIZE
        finally:
            stream_closed = True

    httpx2_mock.get("https://downloads.example.invalid/slow.bin").respond(
        200,
        content=_slow_stream(),
    )

    dest = tmp_path / "slow.bin"
    downloader = HttpxDownloader(chunk_size=SMALL_CHUNK_SIZE)
    fds_before = _open_fd_count()
    cancelled = False

    async def _download_task() -> None:
        nonlocal cancelled
        try:
            await downloader.download("https://downloads.example.invalid/slow.bin", dest)
        except anyio.get_cancelled_exc_class():
            cancelled = True
            raise

    async with anyio.create_task_group() as tg:
        with anyio.CancelScope() as dl_scope:

            async def _cancel_after_first_chunk() -> None:
                await first_chunk_written.wait()
                await anyio.sleep(0.01)
                dl_scope.cancel()

            tg.start_soon(_cancel_after_first_chunk)
            await _download_task()

    assert cancelled is True
    assert stream_closed is True
    assert not dest.exists()
    assert _dir_names(tmp_path) == []
    assert downloader.thread_limiter().borrowed_tokens == 0
    assert _open_fd_count() == fds_before


@pytest.mark.anyio
async def test_httpx_downloader_passes_tls_1_2_context_and_hooks_to_async_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.Router,
) -> None:
    """`HttpxDownloader` configures `AsyncClient` with TLS 1.2+ transport, trust_env=False, cap."""
    captured: list[dict[str, object]] = []
    real_async_client = httpx2.AsyncClient

    def _recording_client(*args: object, **kwargs: object) -> httpx2.AsyncClient:
        captured.append(dict(kwargs))
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx2, "AsyncClient", _recording_client)
    httpx2_mock.get("https://downloads.example.invalid/tls-check").respond(200, content=b"tls-ok")

    dest = tmp_path / "tls.bin"
    await HttpxDownloader().download("https://downloads.example.invalid/tls-check", dest)

    assert dest.read_bytes() == b"tls-ok"
    assert len(captured) == 1
    transport = captured[0]["transport"]
    ctx = getattr(transport, "ssl_context", None)
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert captured[0]["follow_redirects"] is True
    assert captured[0]["trust_env"] is False
    expected_max_redirects = 10
    assert captured[0]["max_redirects"] == expected_max_redirects


@pytest.mark.anyio
async def test_fake_downloader_is_async_and_records_calls_errors_and_handlers(
    tmp_path: Path,
) -> None:
    """`FakeDownloader` is async, records calls, supports handlers, and respects cancellation."""
    downloader = FakeDownloader({"https://example.invalid/ok": b"abc"})
    dest = tmp_path / "ok.bin"
    await downloader.download("https://example.invalid/ok", dest)
    assert dest.read_bytes() == b"abc"
    assert downloader.calls == [DownloadCall(url="https://example.invalid/ok", destination=dest)]

    with pytest.raises(DownloadError, match="Unexpected download URL"):
        await downloader.download("https://example.invalid/unknown", tmp_path / "missing.bin")

    seen: list[str] = []

    async def _async_handler(url: str, destination: Path) -> None:
        await _checkpoint()
        seen.append(url)
        _write_bytes(destination, b"from-handler")

    custom = FakeDownloader(handler=_async_handler)
    dest2 = tmp_path / "custom.bin"
    await custom.download("https://example.invalid/custom", dest2)
    assert seen == ["https://example.invalid/custom"]
    assert dest2.read_bytes() == b"from-handler"

    sync_seen: list[str] = []

    def _sync_handler(url: str, destination: Path) -> None:
        sync_seen.append(url)
        _write_bytes(destination, b"from-sync-handler")

    sync_custom = FakeDownloader(handler=_sync_handler)
    dest_sync = tmp_path / "sync-custom.bin"
    await sync_custom.download("https://example.invalid/sync", dest_sync)
    assert sync_seen == ["https://example.invalid/sync"]
    assert dest_sync.read_bytes() == b"from-sync-handler"

    # Pre-cancelled scope never writes or records a call.
    precancelled = FakeDownloader({"https://example.invalid/never": b"nope"})
    dest3 = tmp_path / "never.bin"
    with anyio.CancelScope() as scope:
        scope.cancel()
        await precancelled.download("https://example.invalid/never", dest3)
    assert scope.cancelled_caught is True
    assert precancelled.calls == []
    assert not dest3.exists()


def test_decision_0025_exists_and_is_indexed() -> None:
    """Decision 0025 exists and is listed in docs/decisions/README.md."""
    repo_root = Path(__file__).resolve().parent.parent
    decision = repo_root / "docs" / "decisions" / "0025-httpx2-downloader-and-async-cache.md"
    index = repo_root / "docs" / "decisions" / "README.md"
    assert decision.is_file()
    assert "0025-httpx2-downloader-and-async-cache.md" in index.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_httpx_downloader_respects_custom_thread_limiter_and_never_abandons_write(
    tmp_path: Path,
    httpx2_mock: respx.Router,
) -> None:
    """`HttpxDownloader` uses its `CapacityLimiter` for chunk writes and never abandons them."""
    httpx2_mock.get("https://downloads.example.invalid/limited").respond(200, content=b"12345678")
    limiter = anyio.CapacityLimiter(1)
    downloader = HttpxDownloader(chunk_size=4, thread_limiter=limiter)
    assert downloader.thread_limiter() is limiter

    dest = tmp_path / "limited.bin"
    started = anyio.Event()
    finished = anyio.Event()

    async def _run_dl() -> None:
        started.set()
        await downloader.download("https://downloads.example.invalid/limited", dest)
        finished.set()

    async with anyio.create_task_group() as tg:
        async with limiter:
            tg.start_soon(_run_dl)
            await started.wait()
            await anyio.sleep(0.02)
            assert not finished.is_set()
        await finished.wait()

    assert dest.read_bytes() == b"12345678"
    assert limiter.borrowed_tokens == 0

    # Confirm helper pipe wait utility stays clean on quick readiness check.
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"1")
        _wait_fd_byte(r_fd, timeout_seconds=1.0)
    finally:
        for fd in (r_fd, w_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
