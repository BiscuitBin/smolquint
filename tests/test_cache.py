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
from smolquint.pins import ArtifactKind, ArtifactPin, Platform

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


def _build_tar_gz(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    """Create an in-memory gzipped tar archive from explicit TarInfo entries."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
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


def test_ensure_archive_downloads_verifies_extracts_and_reuses_cache(tmp_path: Path) -> None:
    """Archive is SHA-256 verified before extraction, keeps exec bits, and reuses cache."""
    binary_bytes = b"#!/bin/sh\necho fake-evaluator\n"
    archive_bytes = _evaluator_tar_bytes(binary_bytes)
    pin = _sample_archive_pin(archive_bytes)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)

    required = (Path("quint_evaluator"),)
    assert cache.artifact_path(pin) == cache.archive_dir(pin)
    assert cache.inspect(pin) is CacheState.MISSING

    first_dir = cache.ensure_archive(pin, required_executables=required)

    assert first_dir == cache.archive_dir(pin)
    evaluator_bin = first_dir / "quint_evaluator"
    assert evaluator_bin.is_file()
    assert not evaluator_bin.is_symlink()
    assert os.access(evaluator_bin, os.X_OK)
    assert evaluator_bin.read_bytes() == binary_bytes
    assert len(downloader.calls) == 1
    assert cache.inspect(pin) is CacheState.VALID
    assert list((tmp_path / "cache" / "staging").iterdir()) == []

    second_dir = cache.ensure_archive(pin, required_executables=required)

    assert second_dir == first_dir
    assert len(downloader.calls) == 1


def test_ensure_archive_allows_contained_relative_symlink_and_subdirectories(
    tmp_path: Path,
) -> None:
    """Archives with subdirectories and contained relative symlinks extract cleanly."""
    dir_info = tarfile.TarInfo(name="bin")
    dir_info.type = tarfile.DIRTYPE
    dir_info.mode = 0o755

    file_info = tarfile.TarInfo(name="bin/real_tool")
    file_info.type = tarfile.REGTYPE
    file_info.mode = 0o755

    link_info = tarfile.TarInfo(name="tool_link")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "bin/real_tool"

    archive_bytes = _build_tar_gz(
        [(dir_info, None), (file_info, b"#!/bin/sh\n"), (link_info, None)]
    )
    pin = _sample_archive_pin(archive_bytes, required_executables=(Path("bin/real_tool"),))
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )

    extracted = cache.ensure_archive(pin, required_executables=(Path("bin/real_tool"),))
    assert (extracted / "bin" / "real_tool").is_file()
    assert (extracted / "tool_link").is_symlink()
    assert (extracted / "tool_link").readlink() == Path("bin/real_tool")
    assert cache.inspect(pin) is CacheState.VALID


def test_ensure_archive_checksum_mismatch_rejects_before_extraction(tmp_path: Path) -> None:
    """A tampered archive fails SHA-256 verification without extracting or leaving cache files."""
    expected_bytes = _evaluator_tar_bytes(b"good")
    tampered_bytes = _evaluator_tar_bytes(b"bad")
    pin = _sample_archive_pin(expected_bytes)
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: tampered_bytes}),
    )

    with pytest.raises(ChecksumMismatchError):
        cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))

    assert not cache.archive_dir(pin).exists()
    assert cache.inspect(pin) is CacheState.MISSING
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


@pytest.mark.parametrize(("case_name", "archive_bytes", "match"), _unsafe_archive_cases())
def test_ensure_archive_rejects_unsafe_or_malformed_archives(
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
        cache.ensure_archive(pin, required_executables=(Path("quint_evaluator"),))

    assert not cache.archive_dir(pin).exists()
    assert list((tmp_path / "cache" / "staging").iterdir()) == []


def test_corrupted_cached_archive_recovers_by_removing_and_redownloading(tmp_path: Path) -> None:
    """Tampered files, symlinks, or bad manifests in cached archives recover cleanly."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho ok\n")
    pin = _sample_archive_pin(archive_bytes)
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=downloader)
    required = (Path("quint_evaluator"),)

    installed = cache.ensure_archive(pin, required_executables=required)
    (installed / "quint_evaluator").write_bytes(b"tampered")
    assert cache.inspect(pin) is CacheState.CORRUPT

    recovered = cache.ensure_archive(pin, required_executables=required)
    assert recovered == installed
    assert (recovered / "quint_evaluator").read_bytes() == b"#!/bin/sh\necho ok\n"
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS

    # Corrupt by replacing target dir with a symlink pointing outside.
    outside_dir = tmp_path / "outside-eval"
    outside_dir.mkdir()
    import shutil  # noqa: PLC0415  Test helper to simulate corrupt cache entry.

    shutil.rmtree(installed)
    installed.symlink_to(outside_dir)
    assert cache.inspect(pin) is CacheState.CORRUPT

    recovered_again = cache.ensure_archive(pin, required_executables=required)
    assert not recovered_again.is_symlink()
    assert (recovered_again / "quint_evaluator").is_file()
    assert outside_dir.is_dir()


def test_archive_download_failure_reuses_concurrently_published_valid_archive(
    tmp_path: Path,
) -> None:
    """If archive download fails after a concurrent peer published a valid dir, reuse it."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho peer\n")
    pin = _sample_archive_pin(archive_bytes)
    cache_dir = tmp_path / "cache"
    required = (Path("quint_evaluator"),)

    peer_cache = ToolCache(
        cache_dir=cache_dir,
        downloader=FakeDownloader({pin.url: archive_bytes}),
    )

    class _ConcurrentArchivePeer:
        def download(self, url: str, destination: Path) -> None:
            del url, destination
            peer_cache.ensure_archive(pin, required_executables=required)
            msg = "network reset"
            raise DownloadError(msg)

    cache = ToolCache(cache_dir=cache_dir, downloader=_ConcurrentArchivePeer())
    recovered = cache.ensure_archive(pin, required_executables=required)
    assert (recovered / "quint_evaluator").read_bytes() == b"#!/bin/sh\necho peer\n"
    assert list((cache_dir / "staging").iterdir()) == []

    # Without a valid peer directory, DownloadError propagates.
    empty_cache = ToolCache(
        cache_dir=tmp_path / "empty-cache",
        downloader=FakeDownloader(errors={pin.url: DownloadError("offline")}),
    )
    with pytest.raises(DownloadError, match="offline"):
        empty_cache.ensure_archive(pin, required_executables=required)


def test_ensure_project_quint_home_preinstalls_evaluator_isolated_per_project(
    tmp_path: Path,
) -> None:
    """Each project gets an isolated QUINT_HOME in the user cache with the evaluator linked."""
    archive_bytes = _evaluator_tar_bytes(b"#!/bin/sh\necho eval\n")
    pin = _sample_archive_pin(archive_bytes, version="v0.8.0")
    downloader = FakeDownloader({pin.url: archive_bytes})
    cache_dir = tmp_path / "user-cache"
    cache = ToolCache(cache_dir=cache_dir, downloader=downloader)

    proj_a = tmp_path / "project-a"
    proj_b = tmp_path / "project-b"
    proj_a.mkdir()
    proj_b.mkdir()

    qh_a = cache.ensure_project_quint_home(proj_a, evaluator_pin=pin)
    qh_b = cache.ensure_project_quint_home(proj_b, evaluator_pin=pin)

    assert qh_a != qh_b
    assert qh_a.is_relative_to(cache_dir.resolve())
    assert qh_b.is_relative_to(cache_dir.resolve())
    assert not qh_a.is_relative_to(proj_a.resolve())
    assert list(proj_a.iterdir()) == []
    assert list(proj_b.iterdir()) == []

    eval_a = qh_a / "rust-evaluator-v0.8.0" / "quint_evaluator"
    eval_b = qh_b / "rust-evaluator-v0.8.0" / "quint_evaluator"
    assert eval_a.is_file()
    assert eval_b.is_file()
    assert os.access(eval_a, os.X_OK)
    assert len(downloader.calls) == 1

    # Replacing a stray directory or wrong symlink at rust-evaluator-v0.8.0 heals cleanly.
    link_path = qh_a / "rust-evaluator-v0.8.0"
    link_path.unlink()
    link_path.mkdir()
    (link_path / "stale").write_text("junk\n", encoding="utf-8")

    healed = cache.ensure_project_quint_home(proj_a, evaluator_pin=pin)
    assert healed == qh_a
    assert (healed / "rust-evaluator-v0.8.0" / "quint_evaluator").is_file()
    assert not (healed / "rust-evaluator-v0.8.0" / "stale").exists()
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
