# Copyright 2026 Steven Cutting
"""Tests for the per-user tool cache, checksum verification, recovery, and containment."""

import hashlib
import io
import os
import stat
import tarfile
from pathlib import Path

import pytest

from smolquint.cache import CacheState, ToolCache, resolve_cache_dir, sha256_file
from smolquint.errors import (
    ArchiveError,
    CacheLocationError,
    ChecksumMismatchError,
    DownloadError,
)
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

    restored = cache.ensure_binary(pin)
    assert restored == installed
    assert os.access(restored, os.X_OK)
    assert cache.inspect_binary(pin) is CacheState.VALID
    assert len(downloader.calls) == 1


def _build_tgz(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    """Build an in-memory `.tar.gz` archive from explicit TarInfo entries."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        for info, data in entries:
            if data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)
    return buf.getvalue()


def _tar_dir(name: str, mode: int = 0o755) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.DIRTYPE
    info.mode = mode
    return info, None


def _tar_file(name: str, data: bytes, mode: int = 0o644) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.REGTYPE
    info.mode = mode
    return info, data


def _tar_symlink(name: str, target: str) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    return info, None


def _tar_pax_file(name: str, pax_path: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.REGTYPE
    info.mode = 0o644
    info.pax_headers = {"path": pax_path}
    return info, data


def _tar_hardlink(name: str, target: str) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.LNKTYPE
    info.linkname = target
    return info, None


def _tar_fifo(name: str) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.FIFOTYPE
    return info, None


def _sample_archive_pin(
    archive_bytes: bytes,
    *,
    name: str = "apalache",
    version: str = "0.62.4",
    platform: Platform | None = None,
    entrypoint: str | None = "apalache/bin/apalache-mc",
) -> ArtifactPin:
    return ArtifactPin(
        name=name,
        version=version,
        platform=platform,
        url=f"https://example.invalid/{name}-{version}.tgz",
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        filename=f"{name}.tgz",
        entrypoint=entrypoint,
    )


def _valid_apalache_archive() -> bytes:
    return _build_tgz(
        [
            _tar_dir("apalache"),
            _tar_dir("apalache/bin"),
            _tar_dir("apalache/lib"),
            _tar_file("apalache/bin/apalache-mc", b"#!/bin/sh\necho apalache\n", mode=0o755),
            _tar_file("apalache/lib/apalache.jar", b"jar-bytes", mode=0o644),
            _tar_symlink("apalache/bin/apalache-link", "apalache-mc"),
        ]
    )


def test_ensure_archive_downloads_verifies_extracts_and_reuses_cache(tmp_path: Path) -> None:
    """First archive run downloads, verifies SHA-256, extracts safely, and reuses cache."""
    archive_bytes = _valid_apalache_archive()
    pin = _sample_archive_pin(archive_bytes)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    assert cache.inspect_archive(pin) is CacheState.MISSING

    first_tree = cache.ensure_archive(pin)

    assert first_tree == cache.archive_dir(pin)
    assert "any" in first_tree.parts
    assert pin.version in first_tree.parts
    assert pin.sha256 in first_tree.parts
    launcher = first_tree / "apalache" / "bin" / "apalache-mc"
    jar = first_tree / "apalache" / "lib" / "apalache.jar"
    link = first_tree / "apalache" / "bin" / "apalache-link"
    assert launcher.is_file()
    assert os.access(launcher, os.X_OK)
    assert jar.read_bytes() == b"jar-bytes"
    assert not os.access(jar, os.X_OK)
    assert link.is_symlink()
    assert str(link.readlink()) == "apalache-mc"
    assert len(downloader.calls) == 1
    assert cache.inspect_archive(pin) is CacheState.VALID
    assert list((tmp_path / "cache" / "staging").iterdir()) == []

    second_tree = cache.ensure_archive(pin)
    assert second_tree == first_tree
    assert len(downloader.calls) == 1


def test_ensure_archive_checksum_mismatch_rejects_before_extraction(tmp_path: Path) -> None:
    """Archive checksum mismatch fails cleanly without extracting or leaving staged files."""
    pin = _sample_archive_pin(_valid_apalache_archive())
    downloader = FakeDownloader({pin.url: b"tampered-archive"})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    with pytest.raises(ChecksumMismatchError):
        cache.ensure_archive(pin)

    assert not cache.archive_bundle_dir(pin).exists()
    assert cache.inspect_archive(pin) is CacheState.MISSING
    assert list((tmp_path / "cache" / "staging").iterdir()) == []


@pytest.mark.parametrize(
    ("label", "entries", "match"),
    [
        (
            "absolute-path",
            [_tar_file("/etc/evil", b"x", mode=0o755)],
            "absolute",
        ),
        (
            "dotdot-traversal",
            [_tar_file("apalache/../../evil", b"x", mode=0o755)],
            "escapes",
        ),
        (
            "nul-in-name",
            [_tar_pax_file("apalache/bad", "apalache/bad\x00name", b"x")],
            "NUL",
        ),
        (
            "hard-link",
            [
                _tar_file("apalache/bin/apalache-mc", b"#!/bin/sh\n", mode=0o755),
                _tar_hardlink("apalache/bin/hard", "apalache/bin/apalache-mc"),
            ],
            "hard link",
        ),
        (
            "fifo-member",
            [_tar_fifo("apalache/pipe")],
            "unsupported member",
        ),
        (
            "absolute-symlink",
            [_tar_symlink("apalache/bin/escape", "/etc/passwd")],
            "symlink",
        ),
        (
            "escaping-symlink",
            [_tar_symlink("apalache/bin/escape", "../../../outside")],
            "symlink",
        ),
        (
            "chained-escaping-symlink",
            [
                _tar_dir("apalache"),
                _tar_dir("apalache/a"),
                _tar_dir("apalache/b"),
                _tar_symlink("apalache/b/out", "../.."),
                _tar_symlink("apalache/a/hop", "../b/out/../outside"),
            ],
            "symlink",
        ),
        (
            "symlink-loop",
            [
                _tar_dir("apalache"),
                _tar_symlink("apalache/a", "b"),
                _tar_symlink("apalache/b", "a"),
            ],
            "symlink",
        ),
        (
            "nested-under-symlink",
            [
                _tar_dir("apalache"),
                _tar_dir("apalache/real"),
                _tar_symlink("apalache/link", "real"),
                _tar_file("apalache/link/file.txt", b"hi"),
            ],
            "symlink",
        ),
        (
            "missing-entrypoint",
            [_tar_file("apalache/lib/apalache.jar", b"jar")],
            "entrypoint",
        ),
        (
            "non-executable-entrypoint",
            [_tar_file("apalache/bin/apalache-mc", b"#!/bin/sh\n", mode=0o644)],
            "executable",
        ),
    ],
)
def test_ensure_archive_rejects_unsafe_or_invalid_archives(
    tmp_path: Path,
    label: str,
    entries: list[tuple[tarfile.TarInfo, bytes | None]],
    match: str,
) -> None:
    """Unsafe archive members or missing/non-executable entrypoints raise ArchiveError."""
    del label
    archive_bytes = _build_tgz(entries)
    pin = _sample_archive_pin(archive_bytes)
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )

    with pytest.raises(ArchiveError, match=match):
        cache.ensure_archive(pin)

    assert not cache.archive_bundle_dir(pin).exists()
    assert cache.inspect_archive(pin) is CacheState.MISSING
    assert list((tmp_path / "cache" / "staging").iterdir()) == []


def test_ensure_archive_rejects_corrupt_gzip_bytes(tmp_path: Path) -> None:
    """Corrupt non-gzip archive bytes raise ArchiveError and clean staging."""
    bad_bytes = b"not-a-valid-tar-gz"
    pin = _sample_archive_pin(bad_bytes)
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: bad_bytes}),
    )

    with pytest.raises(ArchiveError, match="Failed to extract"):
        cache.ensure_archive(pin)

    assert not cache.archive_bundle_dir(pin).exists()
    assert list((tmp_path / "cache" / "staging").iterdir()) == []


def test_corrupted_cached_archive_recovers_by_removing_and_redownloading(tmp_path: Path) -> None:
    """Modified file, stray file, missing file, bad manifest, or symlink bundle all recover."""
    archive_bytes = _valid_apalache_archive()
    pin = _sample_archive_pin(archive_bytes)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    tree = cache.ensure_archive(pin)
    assert len(downloader.calls) == 1

    # 1. Tamper with an extracted file's contents.
    (tree / "apalache" / "lib" / "apalache.jar").write_bytes(b"tampered")
    assert cache.inspect_archive(pin) is CacheState.CORRUPT
    cache.ensure_archive(pin)
    assert (tree / "apalache" / "lib" / "apalache.jar").read_bytes() == b"jar-bytes"
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS

    # 2. Drop an unexpected stray file into the tree.
    (tree / "stray.txt").write_text("junk\n", encoding="utf-8")
    assert cache.inspect_archive(pin) is CacheState.CORRUPT
    cache.ensure_archive(pin)
    assert not (tree / "stray.txt").exists()

    # 3. Corrupt manifest.json.
    (cache.archive_bundle_dir(pin) / "manifest.json").write_text("{bad json", encoding="utf-8")
    assert cache.inspect_archive(pin) is CacheState.CORRUPT
    cache.ensure_archive(pin)
    assert cache.inspect_archive(pin) is CacheState.VALID

    # 4. Strip +x on an executable file without tampering bytes -> restores mode offline.
    calls_before_chmod = len(downloader.calls)
    launcher = tree / "apalache" / "bin" / "apalache-mc"
    launcher.chmod(NON_EXEC_FILE_MODE)
    assert cache.inspect_archive(pin) is CacheState.CORRUPT
    cache.ensure_archive(pin)
    assert os.access(launcher, os.X_OK)
    assert cache.inspect_archive(pin) is CacheState.VALID
    assert len(downloader.calls) == calls_before_chmod


def test_archive_download_failure_reuses_concurrently_published_valid_bundle(
    tmp_path: Path,
) -> None:
    """A transient DownloadError reuses a valid bundle published concurrently by a peer."""
    archive_bytes = _valid_apalache_archive()
    pin = _sample_archive_pin(archive_bytes)
    cache_dir = tmp_path / "cache"

    # Prepare a valid peer bundle in a separate cache to copy atomically during the simulated race.
    peer_cache = ToolCache(
        cache_dir=tmp_path / "peer-cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )
    peer_cache.ensure_archive(pin)
    peer_bundle = peer_cache.archive_bundle_dir(pin)

    probe = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    target_bundle = probe.archive_bundle_dir(pin)

    class _RacingDownloader:
        def download(self, url: str, destination: Path) -> None:
            del url, destination
            import shutil  # noqa: PLC0415  Local test helper import.

            target_bundle.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(peer_bundle, target_bundle, symlinks=True)
            msg = "network blip"
            raise DownloadError(msg)

    cache = ToolCache(cache_dir=cache_dir, downloader=_RacingDownloader())
    tree = cache.ensure_archive(pin)
    assert tree == cache.archive_dir(pin)
    assert cache.inspect_archive(pin) is CacheState.VALID
    assert list((cache_dir / "staging").iterdir()) == []


def test_archive_corruption_variants_and_dot_root_entry(tmp_path: Path) -> None:
    """Symlink bundles, bad manifest schemas, missing tree dir, and `.` tar roots work cleanly."""
    archive_bytes = _build_tgz(
        [
            _tar_dir("."),
            _tar_file("./tool/run.sh", b"#!/bin/sh\necho ok\n", mode=0o755),
        ]
    )
    pin = _sample_archive_pin(archive_bytes, name="tool", version="1.0.0", entrypoint=None)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    tree = cache.ensure_archive(pin)
    assert (tree / "tool" / "run.sh").is_file()
    bundle = cache.archive_bundle_dir(pin)
    manifest_path = bundle / "manifest.json"

    # Bad manifest shapes all report CORRUPT.
    for bad_manifest in (
        '{"archive_sha256": "wrong", "dirs": [], "files": {}, "symlinks": {}}',
        (
            f'{{"archive_sha256": "{pin.sha256}", "dirs": "not-a-list", '
            f'"files": {{}}, "symlinks": {{}}}}'
        ),
        f'{{"archive_sha256": "{pin.sha256}", "dirs": [], "files": "bad", "symlinks": {{}}}}',
        f'{{"archive_sha256": "{pin.sha256}", "dirs": [], "files": {{"a": 1}}, "symlinks": {{}}}}',
        (
            f'{{"archive_sha256": "{pin.sha256}", "dirs": [], '
            f'"files": {{"a": {{"sha256": 123, "executable": true}}}}, "symlinks": {{}}}}'
        ),
        (
            f'{{"archive_sha256": "{pin.sha256}", "dirs": ["tool"], '
            f'"files": {{"tool/run.sh": {{"sha256": "abc", "executable": true}}}}, '
            f'"symlinks": {{"escape": "/etc/passwd"}}}}'
        ),
    ):
        manifest_path.write_text(bad_manifest, encoding="utf-8")
        assert cache.inspect_archive(pin) is CacheState.CORRUPT

    # Replacing bundle with a symlink to an outside directory reports CORRUPT and recovers.
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    import shutil  # noqa: PLC0415  Local test cleanup import.

    shutil.rmtree(bundle)
    bundle.symlink_to(outside)
    assert cache.inspect_archive(pin) is CacheState.CORRUPT
    cache.ensure_archive(pin)
    assert not bundle.is_symlink()
    assert cache.inspect_archive(pin) is CacheState.VALID

    # Replacing tree with a regular file reports CORRUPT and recovers.
    shutil.rmtree(tree)
    tree.write_text("not a dir\n", encoding="utf-8")
    assert cache.inspect_archive(pin) is CacheState.CORRUPT
    cache.ensure_archive(pin)
    assert cache.inspect_archive(pin) is CacheState.VALID


def test_archive_concurrent_rename_race_reuses_peer_bundle(tmp_path: Path) -> None:
    """If a peer publishes a valid bundle right before rename, ensure_archive reuses it."""
    import shutil  # noqa: PLC0415  Local helper import for peer bundle copy.

    archive_bytes = _valid_apalache_archive()
    pin = _sample_archive_pin(archive_bytes)
    peer_cache = ToolCache(
        cache_dir=tmp_path / "peer",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )
    peer_cache.ensure_archive(pin)
    peer_bundle = peer_cache.archive_bundle_dir(pin)

    cache_dir = tmp_path / "cache"
    probe = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    target_bundle = probe.archive_bundle_dir(pin)

    class _PreRenamePeerDownloader:
        def download(self, url: str, destination: Path) -> None:
            del url
            destination.write_bytes(archive_bytes)
            target_bundle.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(peer_bundle, target_bundle, symlinks=True)

    cache = ToolCache(cache_dir=cache_dir, downloader=_PreRenamePeerDownloader())
    tree = cache.ensure_archive(pin)
    assert tree == cache.archive_dir(pin)
    assert cache.inspect_archive(pin) is CacheState.VALID
    assert list((cache_dir / "staging").iterdir()) == []
