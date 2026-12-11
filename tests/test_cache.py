# Copyright 2026 Steven Cutting
"""Tests for per-user tool cache, checksums, recovery, cancellable locks, and cancellation."""

import contextlib
import fcntl
import gzip
import hashlib
import io
import math
import os
import select
import shutil
import stat
import sys
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
import respx

from smolquint.async_process import AsyncProcessRunner
from smolquint.cache import (
    ARCHIVE_MANIFEST_NAME,
    CacheInspection,
    CacheState,
    ToolCache,
    resolve_cache_dir,
    sha256_file,
)
from smolquint.download import HttpxDownloader
from smolquint.errors import (
    ArchiveError,
    CacheError,
    CacheLocationError,
    ChecksumMismatchError,
    DownloadError,
)
from smolquint.fakes import FakeDownloader
from smolquint.pins import ArtifactKind, ArtifactPin, Platform
from smolquint.process import ProcessRequest

EXPECTED_TWO_DOWNLOADS = 2
NON_EXEC_FILE_MODE = 0o644
FAST_LOCK_INITIAL_BACKOFF = 0.005
FAST_LOCK_MAX_BACKOFF = 0.02
SMALL_STREAM_CHUNK = 16


def _open_fd_count() -> int:
    """Return the number of currently open file descriptors in this process (Linux/macOS)."""
    for fd_dir in (Path("/proc/self/fd"), Path("/dev/fd")):
        if fd_dir.is_dir():
            return len(list(fd_dir.iterdir()))
    msg = "Neither /proc/self/fd nor /dev/fd exists on this platform"
    raise RuntimeError(msg)


def _wait_fd_byte(fd: int, timeout_seconds: float = 5.0) -> None:
    """Block in a worker thread until one byte is readable from `fd`, or raise TimeoutError."""
    ready, _, _ = select.select([fd], [], [], timeout_seconds)
    if not ready:
        msg = f"Timed out waiting for readiness byte on fd {fd}"
        raise TimeoutError(msg)
    os.read(fd, 1)


def _write_byte_quietly(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.write(fd, b"1")


def _close_fds(fds: tuple[int, ...]) -> None:
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


def _file_ready(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


async def _wait_for_file(path: Path, *, timeout_seconds: float = 5.0) -> None:
    """Wait asynchronously until `path` exists and is non-empty."""
    with anyio.fail_after(timeout_seconds):
        while not _file_ready(path):  # noqa: ASYNC110  Polls child readiness file.
            await anyio.sleep(0.01)


def _sample_pin(payload: bytes) -> ArtifactPin:
    digest = hashlib.sha256(payload).hexdigest()
    return ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/quint-linux-amd64",
        sha256=digest,
        filename="quint-linux-amd64",
    )


def test_resolve_cache_dir_prefers_explicit_env_override(tmp_path: Path) -> None:
    """`SMOLQUINT_CACHE_DIR` overrides platform defaults and normalizes duplicate slashes."""
    raw = f"{tmp_path}//custom-cache/"
    resolved = resolve_cache_dir(
        env={"SMOLQUINT_CACHE_DIR": raw, "XDG_CACHE_HOME": str(tmp_path / "xdg")},
        system="Linux",
    )

    assert resolved == (tmp_path / "custom-cache").resolve()
    assert "//" not in str(resolved)


def test_resolve_cache_dir_linux_xdg_and_default(tmp_path: Path) -> None:
    """Linux uses absolute `XDG_CACHE_HOME/smolquint` and falls back to `~/.cache/smolquint`."""
    home = tmp_path / "home"
    xdg = tmp_path / "xdg-cache"

    with_xdg = resolve_cache_dir(
        env={"HOME": str(home), "XDG_CACHE_HOME": str(xdg)},
        system="Linux",
    )
    assert with_xdg == (xdg / "smolquint").resolve()

    with_relative_xdg = resolve_cache_dir(
        env={"HOME": str(home), "XDG_CACHE_HOME": "relative/cache"},
        system="Linux",
    )
    assert with_relative_xdg == (home / ".cache" / "smolquint").resolve()

    default_linux = resolve_cache_dir(env={"HOME": str(home)}, system="Linux")
    assert default_linux == (home / ".cache" / "smolquint").resolve()


def test_resolve_cache_dir_macos_default(tmp_path: Path) -> None:
    """On macOS, the cache defaults to `~/Library/Caches/smolquint`."""
    home = tmp_path / "mac-home"
    resolved = resolve_cache_dir(env={"HOME": str(home)}, system="Darwin")
    assert resolved == (home / "Library" / "Caches" / "smolquint").resolve()


def test_resolve_cache_dir_and_tool_cache_refuse_cache_inside_project(tmp_path: Path) -> None:
    """A cache directory resolving inside the project root is refused; siblings are allowed."""
    project = tmp_path / "project"
    project.mkdir()
    symlink_into_project = tmp_path / "cache-link"
    symlink_into_project.symlink_to(project / ".cache")

    for bad_cache in (project, project / ".cache", project / "a" / "b", symlink_into_project):
        with pytest.raises(CacheLocationError, match="inside project"):
            resolve_cache_dir(
                env={"SMOLQUINT_CACHE_DIR": str(bad_cache)},
                system="Linux",
                project_root=project,
            )
        with pytest.raises(CacheLocationError, match="inside project"):
            ToolCache(
                cache_dir=bad_cache,
                downloader=FakeDownloader(),
                project_root=project,
            )

    sibling = tmp_path / "project-cache"
    resolved = resolve_cache_dir(
        env={"SMOLQUINT_CACHE_DIR": str(sibling)},
        system="Linux",
        project_root=project,
    )
    assert resolved == sibling.resolve()
    cache = ToolCache(cache_dir=sibling, downloader=FakeDownloader(), project_root=project)
    assert cache.cache_dir == sibling.resolve()


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"thread_limiter_tokens": 0}, "thread_limiter_tokens"),
        ({"thread_limiter_tokens": True}, "thread_limiter_tokens"),
        ({"lock_initial_backoff_seconds": 0}, "lock_initial_backoff_seconds"),
        ({"lock_initial_backoff_seconds": math.inf}, "lock_initial_backoff_seconds"),
        ({"lock_initial_backoff_seconds": True}, "lock_initial_backoff_seconds"),
        ({"lock_max_backoff_seconds": -0.1}, "lock_max_backoff_seconds"),
        ({"lock_max_backoff_seconds": math.nan}, "lock_max_backoff_seconds"),
        (
            {"lock_initial_backoff_seconds": 0.1, "lock_max_backoff_seconds": 0.05},
            "lock_max_backoff_seconds",
        ),
    ],
)
def test_tool_cache_rejects_invalid_tuning_parameters(
    tmp_path: Path,
    kwargs: dict[str, object],
    match: str,
) -> None:
    """Invalid limiter token counts or lock back-off bounds raise ValueError."""
    with pytest.raises(ValueError, match=match):
        ToolCache(cache_dir=tmp_path / "cache", downloader=FakeDownloader(), **kwargs)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_ensure_binary_downloads_verifies_and_reuses_cache(tmp_path: Path) -> None:
    """First run downloads and checksum-verifies into the cache; second run reuses it."""
    payload = b"#!/bin/sh\necho fake-quint\n"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    assert cache.cache_dir == (tmp_path / "cache").resolve()
    assert await cache.inspect_binary(pin) is CacheState.MISSING

    first_path = await cache.ensure_binary(pin)

    assert first_path == cache.binary_path(pin)
    assert first_path.is_file()
    assert os.access(first_path, os.X_OK)
    assert sha256_file(first_path) == pin.sha256
    assert pin.version in first_path.parts
    assert pin.sha256 in first_path.parts
    assert len(downloader.calls) == 1
    assert downloader.calls[0].url == pin.url
    assert await cache.inspect_binary(pin) is CacheState.VALID
    staging_dir = tmp_path / "cache" / "staging"
    assert list(staging_dir.iterdir()) == []

    second_path = await cache.ensure_binary(pin)

    assert second_path == first_path
    assert len(downloader.calls) == 1


@pytest.mark.anyio
async def test_ensure_binary_supports_platform_independent_pin(tmp_path: Path) -> None:
    """Pins with `platform=None` key under `any` in the cache layout."""
    payload = b"platform-independent-artifact"
    pin = ArtifactPin(
        name="apalache",
        version="0.62.4",
        platform=None,
        url="https://example.invalid/apalache.tgz",
        sha256=hashlib.sha256(payload).hexdigest(),
        filename="apalache.tgz",
    )
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=FakeDownloader({pin.url: payload}))

    installed = await cache.ensure_binary(pin)
    assert "any" in installed.parts


@pytest.mark.anyio
async def test_checksum_mismatch_fails_without_leaving_usable_or_staged_file(
    tmp_path: Path,
) -> None:
    """A tampered download raises ChecksumMismatchError and leaves no usable or partial file."""
    expected_payload = b"expected-binary-bytes"
    tampered_payload = b"tampered-binary-bytes"
    pin = _sample_pin(expected_payload)
    downloader = FakeDownloader({pin.url: tampered_payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    with pytest.raises(ChecksumMismatchError) as exc_info:
        await cache.ensure_binary(pin)

    assert exc_info.value.expected_sha256 == pin.sha256
    assert exc_info.value.actual_sha256 == hashlib.sha256(tampered_payload).hexdigest()
    assert not cache.binary_path(pin).exists()
    assert await cache.inspect_binary(pin) is CacheState.MISSING
    staging_dir = tmp_path / "cache" / "staging"
    assert list(staging_dir.iterdir()) == []


@pytest.mark.anyio
async def test_download_error_cleans_up_staging_file(tmp_path: Path) -> None:
    """A download failure propagates DownloadError and leaves no partial file in staging."""
    pin = _sample_pin(b"valid")
    downloader = FakeDownloader(errors={pin.url: DownloadError("network down")})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    with pytest.raises(DownloadError, match="network down"):
        await cache.ensure_binary(pin)

    assert not cache.binary_path(pin).exists()
    staging_dir = tmp_path / "cache" / "staging"
    assert list(staging_dir.iterdir()) == []


@pytest.mark.anyio
async def test_corrupted_cached_binary_recovers_by_removing_and_redownloading(
    tmp_path: Path,
) -> None:
    """A corrupt cached binary is treated as a miss, removed, and re-downloaded with SHA check."""
    payload = b"original-binary"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    installed = await cache.ensure_binary(pin)
    installed.write_bytes(b"corrupted-after-install")

    assert await cache.inspect_binary(pin) is CacheState.CORRUPT

    recovered = await cache.ensure_binary(pin)

    assert recovered == installed
    assert sha256_file(recovered) == pin.sha256
    assert os.access(recovered, os.X_OK)
    assert await cache.inspect_binary(pin) is CacheState.VALID
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS


@pytest.mark.anyio
async def test_symlink_and_directory_at_cache_target_are_corrupt_and_never_chmodded(
    tmp_path: Path,
) -> None:
    """Symlinks and directories at the managed path are corrupt and replaced without chmodding."""
    payload = b"#!/bin/sh\necho real\n"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)
    target = cache.binary_path(pin)

    # Symlink pointing to an outside file whose bytes match the expected digest.
    outside = tmp_path / "outside-target"
    outside.write_bytes(payload)
    outside.chmod(NON_EXEC_FILE_MODE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(outside)

    assert await cache.inspect_binary(pin) is CacheState.CORRUPT
    installed = await cache.ensure_binary(pin)
    assert installed == target
    assert not target.is_symlink()
    assert target.is_file()
    assert sha256_file(target) == pin.sha256
    assert stat.S_IMODE(outside.stat().st_mode) == NON_EXEC_FILE_MODE
    assert len(downloader.calls) == 1

    # Non-empty directory occupying the managed path.
    target.unlink()
    target.mkdir()
    (target / "stray").write_text("junk\n", encoding="utf-8")

    assert await cache.inspect_binary(pin) is CacheState.CORRUPT
    reinstalled = await cache.ensure_binary(pin)
    assert reinstalled == target
    assert target.is_file()
    assert not target.is_symlink()
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS


@pytest.mark.anyio
async def test_download_failure_returns_concurrently_published_valid_binary(
    tmp_path: Path,
) -> None:
    """If download fails after a peer published a valid binary, reuse that valid binary."""
    payload = b"#!/bin/sh\necho peer-published\n"
    pin = _sample_pin(payload)
    cache_dir = tmp_path / "cache"

    class _ConcurrentPeerDownloader:
        def __init__(self, target: Path, peer_bytes: bytes) -> None:
            self._target = target
            self._peer_bytes = peer_bytes
            self.calls = 0

        async def download(self, url: str, destination: Path) -> None:
            del url, destination
            await anyio.sleep(0)  # noqa: ASYNC115  Checkpoint matching async Downloader contract.
            self.calls += 1
            self._target.parent.mkdir(parents=True, exist_ok=True)
            self._target.write_bytes(self._peer_bytes)
            self._target.chmod(0o755)
            msg = "transient network failure"
            raise DownloadError(msg)

    probe_cache = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    target = probe_cache.binary_path(pin)

    # Peer publishes valid matching binary before download fails -> recovered cleanly.
    valid_peer = _ConcurrentPeerDownloader(target, payload)
    cache = ToolCache(cache_dir=cache_dir, downloader=valid_peer)
    recovered = await cache.ensure_binary(pin)
    assert recovered == target
    assert valid_peer.calls == 1
    assert sha256_file(recovered) == pin.sha256
    assert list((cache_dir / "staging").iterdir()) == []

    # Peer publishes corrupt binary before download fails -> DownloadError still raised.
    target.unlink()
    corrupt_peer = _ConcurrentPeerDownloader(target, b"not-the-right-bytes")
    cache_corrupt = ToolCache(cache_dir=cache_dir, downloader=corrupt_peer)
    with pytest.raises(DownloadError, match="transient network failure"):
        await cache_corrupt.ensure_binary(pin)
    assert list((cache_dir / "staging").iterdir()) == []


@pytest.mark.anyio
async def test_cached_binary_without_exec_bit_reports_corrupt_and_restores_mode(
    tmp_path: Path,
) -> None:
    """A valid-checksum regular cached binary missing `+x` reports CORRUPT until restored."""
    payload = b"#!/bin/sh\nexit 0\n"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    installed = await cache.ensure_binary(pin)
    installed.chmod(NON_EXEC_FILE_MODE)
    assert await cache.inspect_binary(pin) is CacheState.CORRUPT
    inspection = await cache.inspect(pin)
    assert inspection.state is CacheState.CORRUPT
    assert inspection.reason is not None
    assert "executable" in inspection.reason
    assert cache.artifact_path(pin) == cache.binary_path(pin)

    restored = await cache.ensure_binary(pin)
    assert restored == installed
    assert os.access(restored, os.X_OK)
    assert await cache.inspect_binary(pin) is CacheState.VALID
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)
    assert len(downloader.calls) == 1


def _build_tar_gz(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    """Create an in-memory gzipped tar archive from explicit TarInfo entries."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for info, data in entries:
            if data is None:
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _evaluator_tar_bytes(binary_bytes: bytes = b"#!/bin/sh\nexit 0\n", mode: int = 0o755) -> bytes:
    info = tarfile.TarInfo(name="quint_evaluator")
    info.type = tarfile.REGTYPE
    info.mode = mode
    return _build_tar_gz([(info, binary_bytes)])


def _sample_archive_pin(
    archive_bytes: bytes,
    *,
    version: str = "v0.8.0",
    required_executables: tuple[Path, ...] = (Path("quint_evaluator"),),
) -> ArtifactPin:
    return ArtifactPin(
        name="rust-evaluator",
        version=version,
        platform=Platform.LINUX_X86_64,
        url=f"https://example.invalid/{version}/quint_evaluator.tar.gz",
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        filename="quint_evaluator.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=required_executables,
    )


@pytest.mark.anyio
async def test_ensure_archive_downloads_verifies_extracts_and_reuses_cache(tmp_path: Path) -> None:
    """Archive is SHA-256 verified before extraction, keeps exec bits, and reuses cache."""
    binary_bytes = b"#!/bin/sh\necho fake-evaluator\n"
    archive_bytes = _evaluator_tar_bytes(binary_bytes)
    pin = _sample_archive_pin(archive_bytes)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    required = (Path("quint_evaluator"),)
    assert cache.artifact_path(pin) == cache.archive_dir(pin)
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.MISSING)

    first_dir = await cache.ensure_archive(pin, required_executables=required)

    assert first_dir == cache.archive_dir(pin)
    evaluator_bin = first_dir / "quint_evaluator"
    assert evaluator_bin.is_file()
    assert not evaluator_bin.is_symlink()
    assert os.access(evaluator_bin, os.X_OK)
    assert evaluator_bin.read_bytes() == binary_bytes
    assert len(downloader.calls) == 1
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)
    assert list((tmp_path / "cache" / "staging").iterdir()) == []

    second_dir = await cache.ensure_archive(pin, required_executables=required)

    assert second_dir == first_dir
    assert len(downloader.calls) == 1


@pytest.mark.anyio
async def test_ensure_archive_allows_contained_relative_symlink_and_subdirectories(
    tmp_path: Path,
) -> None:
    """Archives with subdirectories and contained relative symlinks extract cleanly."""
    dir_info = tarfile.TarInfo(name="bin")
    dir_info.type = tarfile.DIRTYPE
    dir_info.mode = 0o755

    empty_dir = tarfile.TarInfo(name="empty_dir")
    empty_dir.type = tarfile.DIRTYPE
    empty_dir.mode = 0o755

    file_info = tarfile.TarInfo(name="bin/real_tool")
    file_info.type = tarfile.REGTYPE
    file_info.mode = 0o755

    link_info = tarfile.TarInfo(name="tool_link")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "bin/real_tool"

    archive_bytes = _build_tar_gz(
        [(dir_info, None), (empty_dir, None), (file_info, b"#!/bin/sh\n"), (link_info, None)]
    )
    pin = _sample_archive_pin(archive_bytes, required_executables=(Path("bin/real_tool"),))
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )

    extracted = await cache.ensure_archive(pin, required_executables=(Path("bin/real_tool"),))
    assert (extracted / "bin" / "real_tool").is_file()
    assert (extracted / "empty_dir").is_dir()
    assert (extracted / "tool_link").is_symlink()
    assert (extracted / "tool_link").readlink() == Path("bin/real_tool")
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)


async def _install_structured_archive(tmp_path: Path) -> tuple[ToolCache, ArtifactPin, Path]:
    """Install a small archive with dirs, an executable file, and a contained symlink."""
    dir_info = tarfile.TarInfo(name="bin")
    dir_info.type = tarfile.DIRTYPE
    dir_info.mode = 0o755

    empty_dir = tarfile.TarInfo(name="lib")
    empty_dir.type = tarfile.DIRTYPE
    empty_dir.mode = 0o755

    file_info = tarfile.TarInfo(name="bin/real_tool")
    file_info.type = tarfile.REGTYPE
    file_info.mode = 0o755

    link_info = tarfile.TarInfo(name="tool_link")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "bin/real_tool"

    archive_bytes = _build_tar_gz(
        [(dir_info, None), (empty_dir, None), (file_info, b"#!/bin/sh\n"), (link_info, None)]
    )
    pin = _sample_archive_pin(archive_bytes, required_executables=(Path("bin/real_tool"),))
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )
    extracted = await cache.ensure_archive(pin, required_executables=(Path("bin/real_tool"),))
    return cache, pin, extracted


@pytest.mark.anyio
async def test_archive_inspect_detects_extra_and_missing_entries_with_reasons(
    tmp_path: Path,
) -> None:
    """Added or missing files, dirs, and symlinks in an extracted archive report CORRUPT."""
    cache, pin, extracted = await _install_structured_archive(tmp_path)

    stray_file = extracted / "stray.txt"
    stray_file.write_text("injected\n", encoding="utf-8")
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "stray.txt" in res.reason
    stray_file.unlink()
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)

    extra_dir = extracted / "extra_dir"
    extra_dir.mkdir()
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "extra_dir" in res.reason
    extra_dir.rmdir()

    extra_link = extracted / "extra_link"
    extra_link.symlink_to("bin/real_tool")
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "extra_link" in res.reason
    extra_link.unlink()

    (extracted / "lib").rmdir()
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "lib" in res.reason
    (extracted / "lib").mkdir()
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)


@pytest.mark.anyio
async def test_archive_inspect_detects_tampered_symlinks_exec_and_fifo_with_reasons(
    tmp_path: Path,
) -> None:
    """Tampered or missing symlinks, lost `+x`, and injected FIFOs report CORRUPT with reasons."""
    cache, pin, extracted = await _install_structured_archive(tmp_path)

    link = extracted / "tool_link"
    link.unlink()
    link.symlink_to("../outside")
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "tool_link" in res.reason
    link.unlink()

    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "tool_link" in res.reason
    link.symlink_to("bin/real_tool")

    (extracted / "bin" / "real_tool").chmod(NON_EXEC_FILE_MODE)
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "executable" in res.reason
    (extracted / "bin" / "real_tool").chmod(0o755)

    fifo = extracted / "pipe_in_archive"
    os.mkfifo(fifo)
    res = await cache.inspect(pin)
    assert res.state is CacheState.CORRUPT
    assert res.reason is not None
    assert "pipe_in_archive" in res.reason
    fifo.unlink()
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)


@pytest.mark.anyio
async def test_ensure_archive_checksum_mismatch_rejects_before_extraction(tmp_path: Path) -> None:
    """A tampered archive fails SHA-256 verification without extracting or leaving cache files."""
    expected_bytes = _evaluator_tar_bytes(b"good")
    tampered_bytes = _evaluator_tar_bytes(b"bad")
    pin = _sample_archive_pin(expected_bytes)
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: tampered_bytes}),
    )

    with pytest.raises(ChecksumMismatchError):
        await cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))

    assert not cache.archive_dir(pin).exists()
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.MISSING)
    assert list((tmp_path / "cache" / "staging").iterdir()) == []


def _unsafe_archive_cases() -> list[tuple[str, bytes, str]]:
    abs_info = tarfile.TarInfo(name="/etc/evil")
    abs_info.type = tarfile.REGTYPE
    abs_info.mode = 0o755

    dotdot_info = tarfile.TarInfo(name="../escape")
    dotdot_info.type = tarfile.REGTYPE
    dotdot_info.mode = 0o755

    abs_sym = tarfile.TarInfo(name="bad_link")
    abs_sym.type = tarfile.SYMTYPE
    abs_sym.linkname = "/etc/passwd"

    rel_escape_sym = tarfile.TarInfo(name="sub/bad_link")
    rel_escape_sym.type = tarfile.SYMTYPE
    rel_escape_sym.linkname = "../../outside"

    # Lexical-bypass symlink chains: `x -> .` then `L -> x/..` (and reverse order).
    dot_sym = tarfile.TarInfo(name="x")
    dot_sym.type = tarfile.SYMTYPE
    dot_sym.linkname = "."
    chain_escape_sym = tarfile.TarInfo(name="L")
    chain_escape_sym.type = tarfile.SYMTYPE
    chain_escape_sym.linkname = "x/.."

    hardlink = tarfile.TarInfo(name="hard_link")
    hardlink.type = tarfile.LNKTYPE
    hardlink.linkname = "quint_evaluator"

    fifo = tarfile.TarInfo(name="pipe_node")
    fifo.type = tarfile.FIFOTYPE

    other_file = tarfile.TarInfo(name="other_file")
    other_file.type = tarfile.REGTYPE
    other_file.mode = 0o755

    manifest_collision = tarfile.TarInfo(name=".smolquint-archive.json")
    manifest_collision.type = tarfile.REGTYPE
    manifest_collision.mode = 0o644

    sym_dir = tarfile.TarInfo(name="sub")
    sym_dir.type = tarfile.SYMTYPE
    sym_dir.linkname = "."
    through_sym = tarfile.TarInfo(name="sub/quint_evaluator")
    through_sym.type = tarfile.REGTYPE
    through_sym.mode = 0o755

    return [
        ("absolute-path", _build_tar_gz([(abs_info, b"x")]), "absolute"),
        ("dotdot-traversal", _build_tar_gz([(dotdot_info, b"x")]), r"\.\."),
        ("absolute-symlink", _build_tar_gz([(abs_sym, None)]), "symlink"),
        ("escaping-symlink", _build_tar_gz([(rel_escape_sym, None)]), "symlink"),
        (
            "chained-symlink-escape-forward",
            _build_tar_gz([(dot_sym, None), (chain_escape_sym, None)]),
            "symlink",
        ),
        (
            "chained-symlink-escape-reverse",
            _build_tar_gz([(chain_escape_sym, None), (dot_sym, None)]),
            "symlink",
        ),
        ("symlink-ancestor", _build_tar_gz([(sym_dir, None), (through_sym, b"x")]), "symlink"),
        ("hard-link", _build_tar_gz([(hardlink, None)]), "hard link"),
        ("fifo-member", _build_tar_gz([(fifo, None)]), "unsupported"),
        ("manifest-collision", _build_tar_gz([(manifest_collision, b"{}")]), "reserved manifest"),
        ("malformed-bytes", b"not-a-tar-gz", "Failed to extract"),
        ("missing-required", _build_tar_gz([(other_file, b"x")]), "quint_evaluator"),
        (
            "non-executable-required",
            _evaluator_tar_bytes(b"data", mode=NON_EXEC_FILE_MODE),
            "executable",
        ),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(("case_name", "archive_bytes", "match"), _unsafe_archive_cases())
async def test_ensure_archive_rejects_unsafe_or_malformed_archives(
    tmp_path: Path,
    case_name: str,
    archive_bytes: bytes,
    match: str,
) -> None:
    """Unsafe or invalid archives raise ArchiveError and leave nothing usable in cache."""
    del case_name
    pin = _sample_archive_pin(archive_bytes)
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )

    with pytest.raises(ArchiveError, match=match):
        await cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))

    assert not cache.archive_dir(pin).exists()
    assert list((tmp_path / "cache" / "staging").iterdir()) == []


@pytest.mark.anyio
async def test_corrupted_cached_archive_recovers_by_removing_and_redownloading(
    tmp_path: Path,
) -> None:
    """Tampered files, symlinks, or bad manifests in cached archives recover cleanly."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho ok\n")
    pin = _sample_archive_pin(archive_bytes)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)
    required = (Path("quint_evaluator"),)

    installed = await cache.ensure_archive(pin, required_executables=required)
    (installed / "quint_evaluator").write_bytes(b"tampered")
    corrupt_check = await cache.inspect(pin)
    assert corrupt_check.state is CacheState.CORRUPT
    assert corrupt_check.reason is not None

    recovered = await cache.ensure_archive(pin, required_executables=required)
    assert recovered == installed
    assert (recovered / "quint_evaluator").read_bytes() == b"#!/bin/sh\necho ok\n"
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS

    # Corrupt by replacing target dir with a symlink pointing outside.
    outside_dir = tmp_path / "outside-eval"
    outside_dir.mkdir()
    shutil.rmtree(installed)
    installed.symlink_to(outside_dir)
    symlink_check = await cache.inspect(pin)
    assert symlink_check.state is CacheState.CORRUPT
    assert symlink_check.reason is not None

    recovered_again = await cache.ensure_archive(pin, required_executables=required)
    assert not recovered_again.is_symlink()
    assert (recovered_again / "quint_evaluator").is_file()
    assert outside_dir.is_dir()


# ---------------------------------------------------------------------------
# Cancellable non-blocking flock: task & subprocess contention + cancellation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cache_flock_serializes_concurrent_ensure_binary(tmp_path: Path) -> None:
    """`ensure_binary` polls non-blocking flock with anyio.sleep and re-checks validity."""
    bin_payload = b"#!/bin/sh\necho peer-bin\n"
    bin_pin = _sample_pin(bin_payload)
    cache_dir = tmp_path / "cache"
    bin_downloader = FakeDownloader({bin_pin.url: bin_payload})
    bin_cache = ToolCache(
        cache_dir=cache_dir,
        downloader=bin_downloader,
        lock_initial_backoff_seconds=FAST_LOCK_INITIAL_BACKOFF,
        lock_max_backoff_seconds=FAST_LOCK_MAX_BACKOFF,
    )
    bin_target = bin_cache.binary_path(bin_pin)
    bin_target.parent.mkdir(parents=True, exist_ok=True)
    bin_target.write_bytes(b"stale-corrupt")

    locks_dir = cache_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    bin_lock_path = locks_dir / f"{bin_pin.name}-{bin_pin.sha256}"
    waiter_started = anyio.Event()
    waiter_result: list[Path] = []

    lock_fd = os.open(bin_lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        async def _wait_bin() -> None:
            waiter_started.set()
            waiter_result.append(await bin_cache.ensure_binary(bin_pin))

        async with anyio.create_task_group() as tg:
            tg.start_soon(_wait_bin)
            await waiter_started.wait()
            # Let the waiter spin at least once against the held lock without completing.
            await anyio.sleep(FAST_LOCK_INITIAL_BACKOFF * 3)
            assert waiter_result == []
            # Peer publishes valid binary while holding lock; waiter must reuse without download.
            bin_target.write_bytes(bin_payload)
            bin_target.chmod(0o755)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert waiter_result == [bin_target]
    assert bin_downloader.calls == []
    assert await bin_cache.inspect(bin_pin) == CacheInspection(state=CacheState.VALID)


@pytest.mark.anyio
async def test_cache_flock_serializes_concurrent_ensure_archive(tmp_path: Path) -> None:
    """`ensure_archive` polls non-blocking flock with anyio.sleep and re-checks validity."""
    cache_dir = tmp_path / "cache"
    locks_dir = cache_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho peer-eval\n")
    arch_pin = _sample_archive_pin(archive_bytes)
    required = (Path("quint_evaluator"),)
    seed_cache = ToolCache(
        cache_dir=tmp_path / "seed-cache",
        downloader=FakeDownloader({arch_pin.url: archive_bytes}),
    )
    seeded_dir = await seed_cache.ensure_archive(arch_pin, required_executables=required)

    arch_downloader = FakeDownloader({arch_pin.url: archive_bytes})
    arch_cache = ToolCache(
        cache_dir=cache_dir,
        downloader=arch_downloader,
        lock_initial_backoff_seconds=FAST_LOCK_INITIAL_BACKOFF,
        lock_max_backoff_seconds=FAST_LOCK_MAX_BACKOFF,
    )
    arch_target = arch_cache.archive_dir(arch_pin)
    arch_lock_path = locks_dir / f"{arch_pin.name}-{arch_pin.sha256}"
    waiter_started = anyio.Event()
    arch_result: list[Path] = []

    lock_fd = os.open(arch_lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        async def _wait_arch() -> None:
            waiter_started.set()
            arch_result.append(
                await arch_cache.ensure_archive(arch_pin, required_executables=required)
            )

        async with anyio.create_task_group() as tg:
            tg.start_soon(_wait_arch)
            await waiter_started.wait()
            await anyio.sleep(FAST_LOCK_INITIAL_BACKOFF * 3)
            assert arch_result == []
            arch_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(seeded_dir, arch_target)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert arch_result == [arch_target]
    assert arch_downloader.calls == []
    assert await arch_cache.inspect(arch_pin) == CacheInspection(state=CacheState.VALID)


@pytest.mark.anyio
async def test_artifact_lock_waiter_cancels_while_another_process_holds_lock(
    tmp_path: Path,
) -> None:
    """Cancelling a cache waiter while another process holds `flock` exits cleanly with no leak."""
    payload = b"#!/bin/sh\necho locked\n"
    pin = _sample_pin(payload)
    cache_dir = tmp_path / "cache"
    locks_dir = cache_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{pin.name}-{pin.sha256}"
    ready_file = tmp_path / "holder-ready.txt"

    holder_script = (
        "import fcntl, os, pathlib, sys, time; "
        f"fd = os.open({str(lock_path)!r}, os.O_CREAT | os.O_RDWR, 0o644); "
        "fcntl.flock(fd, fcntl.LOCK_EX); "
        f"pathlib.Path({str(ready_file)!r}).write_text('held\\n', encoding='utf-8'); "
        "time.sleep(60)"
    )

    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(
        cache_dir=cache_dir,
        downloader=downloader,
        lock_initial_backoff_seconds=FAST_LOCK_INITIAL_BACKOFF,
        lock_max_backoff_seconds=FAST_LOCK_MAX_BACKOFF,
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.2, drain_timeout_seconds=0.2)

    async with runner.start(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", holder_script),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    ):
        await _wait_for_file(ready_file)
        fds_before = _open_fd_count()
        waiter_started = anyio.Event()
        waiter_cancelled = False

        async def _waiter() -> None:
            nonlocal waiter_cancelled
            waiter_started.set()
            try:
                await cache.ensure_binary(pin)
            except anyio.get_cancelled_exc_class():
                waiter_cancelled = True
                raise

        async with anyio.create_task_group() as tg:
            with anyio.CancelScope() as wait_scope:

                async def _cancel_waiter() -> None:
                    await waiter_started.wait()
                    await anyio.sleep(FAST_LOCK_INITIAL_BACKOFF * 3)
                    wait_scope.cancel()

                tg.start_soon(_cancel_waiter)
                await _waiter()

        assert waiter_cancelled is True
        assert downloader.calls == []
        assert not cache.binary_path(pin).exists()
        assert _open_fd_count() == fds_before

        # The holder process MUST still own the exclusive lock after waiter cancellation.
        probe_fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)


# ---------------------------------------------------------------------------
# Mid-download cancellation & limited non-abandoned hashing/extraction threads
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ensure_binary_cancel_mid_download_leaves_no_partial_artifact(
    tmp_path: Path,
    httpx2_mock: respx.Router,
) -> None:
    """Cancelling `ensure_binary` mid-download with `HttpxDownloader` leaves zero cache files."""
    payload = b"A" * 64
    pin = _sample_pin(payload)
    first_chunk_sent = anyio.Event()
    stream_closed = False

    async def _slow_stream() -> AsyncIterator[bytes]:
        nonlocal stream_closed
        try:
            yield payload[:SMALL_STREAM_CHUNK]
            first_chunk_sent.set()
            await anyio.sleep(60)
            yield payload[SMALL_STREAM_CHUNK:]
        finally:
            stream_closed = True

    httpx2_mock.get(pin.url).respond(200, content=_slow_stream())
    cache_dir = tmp_path / "cache"
    cache = ToolCache(
        cache_dir=cache_dir,
        downloader=HttpxDownloader(chunk_size=SMALL_STREAM_CHUNK),
    )
    fds_before = _open_fd_count()
    cancelled = False

    async def _download_binary() -> None:
        nonlocal cancelled
        try:
            await cache.ensure_binary(pin)
        except anyio.get_cancelled_exc_class():
            cancelled = True
            raise

    async with anyio.create_task_group() as tg:
        with anyio.CancelScope() as scope:

            async def _cancel_mid_stream() -> None:
                await first_chunk_sent.wait()
                await anyio.sleep(0.01)
                scope.cancel()

            tg.start_soon(_cancel_mid_stream)
            await _download_binary()

    assert cancelled is True
    assert stream_closed is True
    assert not cache.binary_path(pin).exists()
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.MISSING)
    assert list((cache_dir / "staging").iterdir()) == []
    assert _open_fd_count() == fds_before

    # Lock was released cleanly: a subsequent full download succeeds.
    httpx2_mock.get(pin.url).respond(200, content=payload)
    installed = await cache.ensure_binary(pin)
    assert installed.read_bytes() == payload


@pytest.mark.anyio
async def test_ensure_archive_cancel_mid_download_leaves_no_partial_artifact(
    tmp_path: Path,
    httpx2_mock: respx.Router,
) -> None:
    """Cancelling `ensure_archive` mid-download with `HttpxDownloader` leaves zero cache files."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho archive-ok\n")
    pin = _sample_archive_pin(archive_bytes)
    first_chunk_sent = anyio.Event()
    stream_closed = False

    async def _slow_stream() -> AsyncIterator[bytes]:
        nonlocal stream_closed
        try:
            yield archive_bytes[:SMALL_STREAM_CHUNK]
            first_chunk_sent.set()
            await anyio.sleep(60)
            yield archive_bytes[SMALL_STREAM_CHUNK:]
        finally:
            stream_closed = True

    httpx2_mock.get(pin.url).respond(200, content=_slow_stream())
    cache_dir = tmp_path / "cache"
    cache = ToolCache(
        cache_dir=cache_dir,
        downloader=HttpxDownloader(chunk_size=SMALL_STREAM_CHUNK),
    )
    fds_before = _open_fd_count()
    cancelled = False

    async def _download_archive() -> None:
        nonlocal cancelled
        try:
            await cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))
        except anyio.get_cancelled_exc_class():
            cancelled = True
            raise

    async with anyio.create_task_group() as tg:
        with anyio.CancelScope() as scope:

            async def _cancel_mid_stream() -> None:
                await first_chunk_sent.wait()
                await anyio.sleep(0.01)
                scope.cancel()

            tg.start_soon(_cancel_mid_stream)
            await _download_archive()

    assert cancelled is True
    assert stream_closed is True
    assert not cache.archive_dir(pin).exists()
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.MISSING)
    assert list((cache_dir / "staging").iterdir()) == []
    assert _open_fd_count() == fds_before


def _install_blocking_extract(
    monkeypatch: pytest.MonkeyPatch,
    *,
    limiter: anyio.CapacityLimiter,
    started_w: int,
    release_r: int,
) -> dict[str, object]:
    """Patch `smolquint.cache._extract_archive_safely` to block on a pipe and record state."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Patch internal extraction worker.

    real_extract = cache_module._extract_archive_safely  # noqa: SLF001  Delegate after unblock.
    observed: dict[str, object] = {"started": False, "finished": False, "borrowed": 0}

    def blocking_extract(
        archive_path: Path,
        extract_root: Path,
        *,
        pin: ArtifactPin,
        required_executables: tuple[Path, ...],
    ) -> None:
        observed["started"] = True
        observed["borrowed"] = limiter.borrowed_tokens
        _write_byte_quietly(started_w)
        _wait_fd_byte(release_r, timeout_seconds=5.0)
        real_extract(
            archive_path,
            extract_root,
            pin=pin,
            required_executables=required_executables,
        )
        observed["finished"] = True

    monkeypatch.setattr(cache_module, "_extract_archive_safely", blocking_extract)
    return observed


@pytest.mark.anyio
async def test_archive_extraction_runs_in_limited_worker_thread_and_never_abandons_on_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archive extraction uses `ToolCache.thread_limiter()` and is never abandoned on cancel."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho extract-worker\n")
    pin = _sample_archive_pin(archive_bytes)
    limiter = anyio.CapacityLimiter(1)
    cache_dir = tmp_path / "cache"
    cache = ToolCache(
        cache_dir=cache_dir,
        downloader=FakeDownloader({pin.url: archive_bytes}),
        thread_limiter=limiter,
    )
    started_r, started_w = os.pipe()
    release_r, release_w = os.pipe()
    observed = _install_blocking_extract(
        monkeypatch,
        limiter=limiter,
        started_w=started_w,
        release_r=release_r,
    )
    exited_before_finish = False
    cancelled = False
    wait_limiter = anyio.CapacityLimiter(1)

    try:

        async def _run_ensure() -> None:
            nonlocal cancelled, exited_before_finish
            try:
                await cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))
            except anyio.get_cancelled_exc_class():
                cancelled = True
                if not observed["finished"]:
                    exited_before_finish = True
                raise

        async with anyio.create_task_group() as tg:
            with anyio.CancelScope() as work_scope:

                async def _cancel_and_release() -> None:
                    await anyio.to_thread.run_sync(_wait_fd_byte, started_r, limiter=wait_limiter)
                    work_scope.cancel()
                    await anyio.sleep(0.03)
                    assert observed["finished"] is False
                    _write_byte_quietly(release_w)

                tg.start_soon(_cancel_and_release)
                await _run_ensure()
    finally:
        _write_byte_quietly(release_w)
        _close_fds((started_r, started_w, release_r, release_w))

    assert observed == {"started": True, "finished": True, "borrowed": 1}
    assert cancelled is True
    assert exited_before_finish is False
    assert limiter.borrowed_tokens == 0
    assert not cache.archive_dir(pin).exists()
    assert list((cache_dir / "staging").iterdir()) == []


@pytest.mark.anyio
async def test_publish_oserror_is_wrapped_in_cache_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw OSErrors during publish replace/rename are wrapped in CacheError (SmolquintError)."""
    bin_payload = b"#!/bin/sh\necho ok\n"
    bin_pin = _sample_pin(bin_payload)
    bin_cache = ToolCache(
        cache_dir=tmp_path / "bin-cache",
        downloader=FakeDownloader({bin_pin.url: bin_payload}),
    )

    def fail_replace(self: Path, target: Path) -> Path:
        del self, target
        msg = "simulated EXDEV on replace"
        raise OSError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "replace", fail_replace)
        with pytest.raises(CacheError, match="Failed to publish"):
            await bin_cache.ensure_binary(bin_pin)
    assert list((tmp_path / "bin-cache" / "staging").iterdir()) == []

    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho ok\n")
    arch_pin = _sample_archive_pin(archive_bytes)
    arch_cache = ToolCache(
        cache_dir=tmp_path / "arch-cache",
        downloader=FakeDownloader({arch_pin.url: archive_bytes}),
    )

    def fail_rename(self: Path, target: Path) -> Path:
        del self, target
        msg = "simulated EXDEV on rename"
        raise OSError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "rename", fail_rename)
        with pytest.raises(CacheError, match="Failed to publish"):
            await arch_cache.ensure_archive(
                arch_pin, required_executables=(Path("quint_evaluator"),)
            )
    assert list((tmp_path / "arch-cache" / "staging").iterdir()) == []


@pytest.mark.anyio
async def test_ensure_project_quint_home_and_generic_link_helper(
    tmp_path: Path,
) -> None:
    """Project and global QUINT_HOME support generic tool linking and evaluator setup."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho eval\n")
    pin = _sample_archive_pin(archive_bytes, version="v0.8.0")
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache_dir = tmp_path / "user-cache"
    cache = ToolCache(cache_dir=cache_dir, downloader=downloader)

    proj_a = tmp_path / "project-a"
    proj_b = tmp_path / "project-b"
    proj_a.mkdir()
    proj_b.mkdir()

    qh_a = await cache.ensure_project_quint_home(proj_a, evaluator_pin=pin)
    qh_b = await cache.ensure_project_quint_home(proj_b, evaluator_pin=pin)
    qh_global = await cache.ensure_project_quint_home(None, evaluator_pin=pin)

    assert qh_a != qh_b
    assert qh_global == (cache_dir / "global" / "quint-home").resolve()
    assert qh_a.is_relative_to(cache_dir.resolve())
    assert qh_b.is_relative_to(cache_dir.resolve())
    assert not qh_a.is_relative_to(proj_a.resolve())
    assert list(proj_a.iterdir()) == []
    assert list(proj_b.iterdir()) == []

    eval_a = qh_a / "rust-evaluator-v0.8.0" / "quint_evaluator"
    eval_b = qh_b / "rust-evaluator-v0.8.0" / "quint_evaluator"
    eval_global = qh_global / "rust-evaluator-v0.8.0" / "quint_evaluator"
    assert eval_a.is_file()
    assert eval_b.is_file()
    assert eval_global.is_file()
    assert os.access(eval_a, os.X_OK)
    assert len(downloader.calls) == 1

    fake_apalache = tmp_path / "apalache-extracted"
    fake_apalache.mkdir()
    (fake_apalache / "bin").mkdir()
    linked_qh = cache.link_into_quint_home(
        proj_a,
        entry_name="apalache-dist-0.62.4",
        target_dir=fake_apalache,
    )
    assert linked_qh == qh_a
    assert (qh_a / "apalache-dist-0.62.4").is_symlink()
    assert (qh_a / "apalache-dist-0.62.4").readlink() == fake_apalache

    with pytest.raises(CacheError, match="Invalid QUINT_HOME entry name"):
        cache.link_into_quint_home(proj_a, entry_name="../escape", target_dir=fake_apalache)

    # Replacing a stray directory or wrong symlink at rust-evaluator-v0.8.0 heals cleanly.
    link_path = qh_a / "rust-evaluator-v0.8.0"
    link_path.unlink()
    link_path.mkdir()
    (link_path / "stale").write_text("junk\n", encoding="utf-8")

    healed = await cache.ensure_project_quint_home(proj_a, evaluator_pin=pin)
    assert healed == qh_a
    assert (healed / "rust-evaluator-v0.8.0" / "quint_evaluator").is_file()
    assert not (healed / "rust-evaluator-v0.8.0" / "stale").exists()
    assert len(downloader.calls) == 1


@pytest.mark.anyio
async def test_fifo_at_cache_target_reports_corrupt_without_blocking_and_recovers(
    tmp_path: Path,
) -> None:
    """A FIFO at the pinned cache path is reported CORRUPT without blocking and recovers."""
    payload = b"#!/bin/sh\necho real-after-fifo\n"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)
    target = cache.artifact_path(pin)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(target)

    inspected = await cache.inspect(pin)
    assert inspected.state is CacheState.CORRUPT
    assert inspected.reason is not None
    assert stat.S_ISFIFO(os.lstat(target).st_mode)

    recovered = await cache.ensure_binary(pin)
    assert recovered == target
    assert stat.S_ISREG(os.lstat(target).st_mode)
    assert sha256_file(target) == pin.sha256
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)
    assert len(downloader.calls) == 1


@pytest.mark.anyio
async def test_open_regular_nofollow_handles_open_error_and_toctou_non_regular(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_open_regular_nofollow` rejects open failures and post-open non-regular descriptors."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Direct check of internal helper.

    payload = b"#!/bin/sh\necho ok\n"
    pin = _sample_pin(payload)
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=FakeDownloader({pin.url: payload}))
    target = await cache.ensure_binary(pin)

    # Simulate OSError during os.open after lstat saw a regular file.
    def fail_open(*_args: object, **_kwargs: object) -> int:
        err = "cannot open"
        raise PermissionError(err)

    monkeypatch.setattr(os, "open", fail_open)
    inspected = await cache.inspect(pin)
    assert inspected.state is CacheState.CORRUPT
    assert inspected.reason is not None
    monkeypatch.undo()

    # Simulate TOCTOU: lstat reports a regular file, but open+fstat lands on a FIFO/non-regular fd.
    reg_stat = os.lstat(target)
    fifo_path = tmp_path / "swapped-fifo"
    os.mkfifo(fifo_path)
    monkeypatch.setattr(os, "lstat", lambda _p: reg_stat)
    opened = cache_module._open_regular_nofollow(fifo_path)  # noqa: SLF001  TOCTOU unit test.
    assert opened is None


@pytest.mark.anyio
async def test_cache_filesystem_errors_wrapped_in_cache_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache path, staging, eviction, and QUINT_HOME filesystem errors raise CacheError."""
    import tempfile as _tempfile  # noqa: PLC0415  Local alias for staging failure injection.

    # 1. Unexpandable `~nonexistent` in resolve_cache_dir raises CacheError (SmolquintError).
    with pytest.raises(CacheError, match="Failed to resolve cache path"):
        resolve_cache_dir(env={"SMOLQUINT_CACHE_DIR": "~smolquint-no-such-user-999999"})

    # 2. Permission error creating QUINT_HOME link raises CacheError.
    project = tmp_path / "project"
    project.mkdir()
    target_dir = tmp_path / "apalache-dir"
    target_dir.mkdir()
    cache = ToolCache(cache_dir=tmp_path / "qh-cache", downloader=FakeDownloader())
    qh = cache.quint_home_dir(project)
    qh.mkdir(parents=True)
    qh.chmod(0o555)
    try:
        with pytest.raises(CacheError, match="QUINT_HOME"):
            cache.link_into_quint_home(
                project,
                entry_name="apalache-dist-0.62.4",
                target_dir=target_dir,
            )
    finally:
        qh.chmod(0o755)

    # 3. Staging failure (mkstemp / mkdtemp) in ensure_binary and ensure_archive raises CacheError.
    bin_payload = b"#!/bin/sh\necho ok\n"
    bin_pin = _sample_pin(bin_payload)
    bin_cache = ToolCache(
        cache_dir=tmp_path / "bin-stage-cache",
        downloader=FakeDownloader({bin_pin.url: bin_payload}),
    )

    def fail_mkstemp(*_args: object, **_kwargs: object) -> tuple[int, str]:
        msg = "permission denied in staging"
        raise PermissionError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(_tempfile, "mkstemp", fail_mkstemp)
        with pytest.raises(CacheError, match="staging"):
            await bin_cache.ensure_binary(bin_pin)

    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho ok\n")
    arch_pin = _sample_archive_pin(archive_bytes)
    arch_cache = ToolCache(
        cache_dir=tmp_path / "arch-stage-cache",
        downloader=FakeDownloader({arch_pin.url: archive_bytes}),
    )

    def fail_mkdtemp(*_args: object, **_kwargs: object) -> str:
        msg = "permission denied creating extract dir"
        raise PermissionError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(_tempfile, "mkdtemp", fail_mkdtemp)
        with pytest.raises(CacheError, match="staging"):
            await arch_cache.ensure_archive(
                arch_pin, required_executables=(Path("quint_evaluator"),)
            )
    # Staged .part file created before mkdtemp failed must be cleaned up.
    assert list((tmp_path / "arch-stage-cache" / "staging").iterdir()) == []

    # 4. Corrupt-entry removal failure raises CacheError instead of raw PermissionError.
    corrupt_target = arch_cache.archive_dir(arch_pin)
    corrupt_target.mkdir(parents=True)
    (corrupt_target / "bad.txt").write_text("corrupt\n", encoding="utf-8")
    corrupt_target.chmod(0o555)
    try:
        with pytest.raises(CacheError, match="corrupt"):
            await arch_cache.ensure_archive(
                arch_pin, required_executables=(Path("quint_evaluator"),)
            )
    finally:
        corrupt_target.chmod(0o755)


@pytest.mark.anyio
async def test_cache_lock_and_corrupt_lstat_oserrors_raise_cache_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock open/flock failures and corrupt-entry lstat errors raise CacheError."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Direct internal helper access.

    payload = b"#!/bin/sh\necho ok\n"
    pin = _sample_pin(payload)

    # 1. `_artifact_lock` open failure (`locks` path is a regular file).
    bad_lock_root = tmp_path / "bad-lock-cache"
    bad_lock_root.mkdir()
    (bad_lock_root / "locks").write_text("not a dir\n", encoding="utf-8")
    bad_lock_cache = ToolCache(cache_dir=bad_lock_root, downloader=FakeDownloader())
    with pytest.raises(CacheError, match="Failed to open cache lock"):
        await bad_lock_cache.ensure_binary(pin)

    # 2. `_artifact_lock` non-contention flock failure closes fd and raises CacheError.
    flock_cache = ToolCache(
        cache_dir=tmp_path / "flock-cache",
        downloader=FakeDownloader({pin.url: payload}),
    )

    def fail_flock(_fd: int, _op: int) -> None:
        msg = "flock unsupported"
        raise OSError(msg)

    fds_before = _open_fd_count()
    with monkeypatch.context() as mp:
        mp.setattr(fcntl, "flock", fail_flock)
        with pytest.raises(CacheError, match="Failed to acquire cache lock"):
            await flock_cache.ensure_binary(pin)
    assert _open_fd_count() == fds_before

    # 3. `_remove_corrupt_entry` non-ENOENT lstat error raises CacheError.
    def fail_lstat(_path: Path) -> os.stat_result:
        msg = "stat permission denied"
        raise PermissionError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", fail_lstat)
        with pytest.raises(CacheError, match="Failed to inspect corrupt cache entry"):
            cache_module._remove_corrupt_entry(tmp_path / "any")  # noqa: SLF001  Direct check.


@pytest.mark.anyio
async def test_cache_staging_prepare_and_inspect_oserrors_raise_cache_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staging chmod, archive inspect, and staged-archive digest OSErrors raise CacheError."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Direct internal helper access.

    payload = b"#!/bin/sh\necho ok\n"
    pin = _sample_pin(payload)
    bin_cache = ToolCache(
        cache_dir=tmp_path / "chmod-cache",
        downloader=FakeDownloader({pin.url: payload}),
    )

    def fail_chmod(self: Path, _mode: int) -> None:
        if self.suffix == ".part":
            msg = "chmod denied"
            raise PermissionError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "chmod", fail_chmod)
        with pytest.raises(CacheError, match="Failed to prepare cached"):
            await bin_cache.ensure_binary(pin)

    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho ok\n")
    arch_pin = _sample_archive_pin(archive_bytes)
    arch_cache = ToolCache(
        cache_dir=tmp_path / "arch-oserr-cache",
        downloader=FakeDownloader({arch_pin.url: archive_bytes}),
    )
    assert arch_cache.project_quint_home(tmp_path / "proj") == arch_cache.quint_home_dir(
        tmp_path / "proj"
    )

    def fail_inspect(*_args: object, **_kwargs: object) -> CacheInspection:
        msg = "unreadable cache tree"
        raise PermissionError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(cache_module, "_inspect_archive_dir", fail_inspect)
        with pytest.raises(CacheError, match="Failed to inspect cached"):
            await arch_cache.ensure_archive(
                arch_pin, required_executables=(Path("quint_evaluator"),)
            )

    def fail_digest(_path: Path, _pin: object) -> None:
        msg = "i/o error reading staging"
        raise OSError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(cache_module, "_verify_digest", fail_digest)
        with pytest.raises(CacheError, match="Failed to read staged archive"):
            await arch_cache.ensure_archive(
                arch_pin, required_executables=(Path("quint_evaluator"),)
            )


@pytest.mark.anyio
async def test_cache_archive_extraction_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover NUL member, `.` root entry, symlink overwrite, and None stream extraction."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Direct internal helper access.

    # 1. NUL byte in member name raises ArchiveError.
    with pytest.raises(ArchiveError, match="NUL byte"):
        cache_module._validate_archive_member_path(  # noqa: SLF001  Direct edge check.
            "bad\x00name",
            archive_name="bad.tgz",
        )

    # 2. Archive containing `.` root member extracts cleanly (skips `.`).
    dot_buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=dot_buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        dot_info = tarfile.TarInfo(name=".")
        dot_info.type = tarfile.DIRTYPE
        tf.addfile(dot_info)
        exe_bytes = b"#!/bin/sh\necho ok\n"
        exe_info = tarfile.TarInfo(name="./quint_evaluator")
        exe_info.type = tarfile.REGTYPE
        exe_info.size = len(exe_bytes)
        exe_info.mode = 0o755
        tf.addfile(exe_info, io.BytesIO(exe_bytes))
    dot_bytes = dot_buf.getvalue()
    dot_pin = _sample_archive_pin(dot_bytes)
    cache = ToolCache(
        cache_dir=tmp_path / "dot-cache",
        downloader=FakeDownloader({dot_pin.url: dot_bytes}),
    )
    extracted = await cache.ensure_archive(
        dot_pin, required_executables=(Path("quint_evaluator"),)
    )
    assert (extracted / "quint_evaluator").is_file()

    # 3. Archive overwriting an extracted symlink entry with a regular file raises ArchiveError.
    sym_buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=sym_buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        sym_info = tarfile.TarInfo(name="alias")
        sym_info.type = tarfile.SYMTYPE
        sym_info.linkname = "quint_evaluator"
        tf.addfile(sym_info)
        overwrite = tarfile.TarInfo(name="alias")
        overwrite.type = tarfile.REGTYPE
        overwrite.size = 4
        overwrite.mode = 0o644
        tf.addfile(overwrite, io.BytesIO(b"data"))
    sym_bytes = sym_buf.getvalue()
    sym_pin = _sample_archive_pin(sym_bytes)
    sym_cache = ToolCache(
        cache_dir=tmp_path / "sym-cache",
        downloader=FakeDownloader({sym_pin.url: sym_bytes}),
    )
    with pytest.raises(ArchiveError, match="overwrites symlink entry"):
        await sym_cache.ensure_archive(sym_pin)

    # 4. `tf.extractfile` returning None raises ArchiveError.
    with monkeypatch.context() as mp:
        mp.setattr(tarfile.TarFile, "extractfile", lambda _self, _member: None)
        with pytest.raises(ArchiveError, match="failed to read regular file"):
            await ToolCache(
                cache_dir=tmp_path / "none-stream-cache",
                downloader=FakeDownloader({dot_pin.url: dot_bytes}),
            ).ensure_archive(dot_pin)


@pytest.mark.anyio
async def test_cache_archive_manifest_write_and_load_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manifest write OSError raises CacheError; bad manifests report CORRUPT with reasons."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho ok\n")
    pin = _sample_archive_pin(archive_bytes)
    real_write_text = Path.write_text

    def fail_manifest_write(self: Path, data: str, encoding: str | None = None) -> int:
        if self.name == ARCHIVE_MANIFEST_NAME:
            msg = "no space for manifest"
            raise OSError(msg)
        return real_write_text(self, data, encoding=encoding)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "write_text", fail_manifest_write)
        with pytest.raises(CacheError, match="Failed to write archive manifest"):
            await ToolCache(
                cache_dir=tmp_path / "manifest-write-cache",
                downloader=FakeDownloader({pin.url: archive_bytes}),
            ).ensure_archive(pin)

    cache = ToolCache(
        cache_dir=tmp_path / "manifest-load-cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )
    extracted = await cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))
    manifest_file = extracted / ARCHIVE_MANIFEST_NAME
    incomplete_manifest = (
        f'{{"archive_sha256": "{pin.sha256}", "directories": "bad", '
        '"files": {}, "symlinks": {}}'
    )
    for bad_content, expected_fragment in (
        ("{not-json", "malformed archive manifest"),
        ("[]", "invalid archive manifest"),
        ('{"archive_sha256": "0000", "directories": [], "files": {}, "symlinks": {}}', "SHA-256"),
        (incomplete_manifest, "incomplete or malformed"),
    ):
        manifest_file.write_text(bad_content, encoding="utf-8")
        inspected = await cache.inspect(pin)
        assert inspected.state is CacheState.CORRUPT
        assert inspected.reason is not None
        assert expected_fragment in inspected.reason
