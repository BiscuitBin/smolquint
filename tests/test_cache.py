# Copyright 2026 Steven Cutting
"""Tests for the per-user tool cache, checksum verification, recovery, and containment."""

import hashlib
import os
import stat
from pathlib import Path

import pytest

from smolquint.cache import CacheState, ToolCache, resolve_cache_dir, sha256_file
from smolquint.errors import CacheLocationError, ChecksumMismatchError, DownloadError
from smolquint.fakes import FakeDownloader
from smolquint.pins import ArtifactPin, Platform

EXPECTED_TWO_DOWNLOADS = 2
NON_EXEC_FILE_MODE = 0o644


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


def test_ensure_binary_downloads_verifies_and_reuses_cache(tmp_path: Path) -> None:
    """First run downloads and checksum-verifies into the cache; second run reuses it."""
    payload = b"#!/bin/sh\necho fake-quint\n"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    assert cache.cache_dir == (tmp_path / "cache").resolve()
    assert cache.inspect_binary(pin) is CacheState.MISSING

    first_path = cache.ensure_binary(pin)

    assert first_path == cache.binary_path(pin)
    assert first_path.is_file()
    assert os.access(first_path, os.X_OK)
    assert sha256_file(first_path) == pin.sha256
    assert pin.version in first_path.parts
    assert pin.sha256 in first_path.parts
    assert len(downloader.calls) == 1
    assert downloader.calls[0].url == pin.url
    assert cache.inspect_binary(pin) is CacheState.VALID
    staging_dir = tmp_path / "cache" / "staging"
    assert list(staging_dir.iterdir()) == []

    second_path = cache.ensure_binary(pin)

    assert second_path == first_path
    assert len(downloader.calls) == 1


def test_ensure_binary_supports_platform_independent_pin(tmp_path: Path) -> None:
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

    installed = cache.ensure_binary(pin)
    assert "any" in installed.parts


def test_checksum_mismatch_fails_without_leaving_usable_or_staged_file(tmp_path: Path) -> None:
    """A tampered download raises ChecksumMismatchError and leaves no usable or partial file."""
    expected_payload = b"expected-binary-bytes"
    tampered_payload = b"tampered-binary-bytes"
    pin = _sample_pin(expected_payload)
    downloader = FakeDownloader({pin.url: tampered_payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    with pytest.raises(ChecksumMismatchError) as exc_info:
        cache.ensure_binary(pin)

    assert exc_info.value.expected_sha256 == pin.sha256
    assert exc_info.value.actual_sha256 == hashlib.sha256(tampered_payload).hexdigest()
    assert not cache.binary_path(pin).exists()
    assert cache.inspect_binary(pin) is CacheState.MISSING
    staging_dir = tmp_path / "cache" / "staging"
    assert list(staging_dir.iterdir()) == []


def test_download_error_cleans_up_staging_file(tmp_path: Path) -> None:
    """A download failure propagates DownloadError and leaves no partial file in staging."""
    pin = _sample_pin(b"valid")
    downloader = FakeDownloader(errors={pin.url: DownloadError("network down")})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    with pytest.raises(DownloadError, match="network down"):
        cache.ensure_binary(pin)

    assert not cache.binary_path(pin).exists()
    staging_dir = tmp_path / "cache" / "staging"
    assert list(staging_dir.iterdir()) == []


def test_corrupted_cached_binary_recovers_by_removing_and_redownloading(tmp_path: Path) -> None:
    """A corrupt cached binary is treated as a miss, removed, and re-downloaded with SHA check."""
    payload = b"original-binary"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    installed = cache.ensure_binary(pin)
    installed.write_bytes(b"corrupted-after-install")

    assert cache.inspect_binary(pin) is CacheState.CORRUPT

    recovered = cache.ensure_binary(pin)

    assert recovered == installed
    assert sha256_file(recovered) == pin.sha256
    assert os.access(recovered, os.X_OK)
    assert cache.inspect_binary(pin) is CacheState.VALID
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS


def test_symlink_and_directory_at_cache_target_are_corrupt_and_never_chmodded(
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

    assert cache.inspect_binary(pin) is CacheState.CORRUPT
    installed = cache.ensure_binary(pin)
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

    assert cache.inspect_binary(pin) is CacheState.CORRUPT
    reinstalled = cache.ensure_binary(pin)
    assert reinstalled == target
    assert target.is_file()
    assert not target.is_symlink()
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS


def test_download_failure_returns_concurrently_published_valid_binary(tmp_path: Path) -> None:
    """If download fails after a peer published a valid binary, reuse that valid binary."""
    payload = b"#!/bin/sh\necho peer-published\n"
    pin = _sample_pin(payload)
    cache_dir = tmp_path / "cache"

    class _ConcurrentPeerDownloader:
        def __init__(self, target: Path, peer_bytes: bytes) -> None:
            self._target = target
            self._peer_bytes = peer_bytes
            self.calls = 0

        def download(self, url: str, destination: Path) -> None:
            del url, destination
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
    recovered = cache.ensure_binary(pin)
    assert recovered == target
    assert valid_peer.calls == 1
    assert sha256_file(recovered) == pin.sha256
    assert list((cache_dir / "staging").iterdir()) == []

    # Peer publishes corrupt binary before download fails -> DownloadError still raised.
    target.unlink()
    corrupt_peer = _ConcurrentPeerDownloader(target, b"not-the-right-bytes")
    cache_corrupt = ToolCache(cache_dir=cache_dir, downloader=corrupt_peer)
    with pytest.raises(DownloadError, match="transient network failure"):
        cache_corrupt.ensure_binary(pin)
    assert list((cache_dir / "staging").iterdir()) == []


def test_cached_binary_without_exec_bit_reports_corrupt_and_restores_mode(tmp_path: Path) -> None:
    """A valid-checksum regular cached binary missing `+x` reports CORRUPT until restored."""
    payload = b"#!/bin/sh\nexit 0\n"
    pin = _sample_pin(payload)
    downloader = FakeDownloader({pin.url: payload})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    installed = cache.ensure_binary(pin)
    installed.chmod(NON_EXEC_FILE_MODE)
    assert cache.inspect_binary(pin) is CacheState.CORRUPT
    assert cache.inspect(pin) is CacheState.CORRUPT
    assert cache.artifact_path(pin) == cache.binary_path(pin)

    restored = cache.ensure_binary(pin)
    assert restored == installed
    assert os.access(restored, os.X_OK)
    assert cache.inspect_binary(pin) is CacheState.VALID
    assert cache.inspect(pin) is CacheState.VALID
    assert len(downloader.calls) == 1


def test_fifo_at_cache_target_reports_corrupt_without_blocking_and_recovers(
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

    # Must return immediately without blocking on a writer.
    assert cache.inspect(pin) is CacheState.CORRUPT
    assert stat.S_ISFIFO(os.lstat(target).st_mode)

    recovered = cache.ensure_binary(pin)
    assert recovered == target
    assert stat.S_ISREG(os.lstat(target).st_mode)
    assert sha256_file(target) == pin.sha256
    assert cache.inspect(pin) is CacheState.VALID
    assert len(downloader.calls) == 1


def test_open_regular_nofollow_handles_open_error_and_toctou_non_regular(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_open_regular_nofollow` rejects open failures and post-open non-regular descriptors."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Direct check of internal helper.

    payload = b"#!/bin/sh\necho ok\n"
    pin = _sample_pin(payload)
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=FakeDownloader({pin.url: payload}))
    target = cache.ensure_binary(pin)

    # Simulate OSError during os.open after lstat saw a regular file.
    def fail_open(*_args: object, **_kwargs: object) -> int:
        err = "cannot open"
        raise PermissionError(err)

    monkeypatch.setattr(os, "open", fail_open)
    assert cache.inspect(pin) is CacheState.CORRUPT
    monkeypatch.undo()

    # Simulate TOCTOU: lstat reports a regular file, but open+fstat lands on a FIFO/non-regular fd.
    reg_stat = os.lstat(target)
    fifo_path = tmp_path / "swapped-fifo"
    os.mkfifo(fifo_path)
    monkeypatch.setattr(os, "lstat", lambda _p: reg_stat)
    opened = cache_module._open_regular_nofollow(fifo_path)  # noqa: SLF001  TOCTOU unit test.
    assert opened is None
