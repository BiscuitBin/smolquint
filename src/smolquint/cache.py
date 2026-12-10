# Copyright 2026 Steven Cutting
"""Per-user tool cache keyed by tool, version, platform, and SHA-256 (decision 0013)."""

import hashlib
import os
import platform as _platform
import shutil
import stat
import tempfile
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

from smolquint.download import Downloader
from smolquint.errors import CacheLocationError, ChecksumMismatchError, DownloadError
from smolquint.pins import ArtifactPin

EXECUTABLE_MODE = 0o755
STAGING_DIR_MODE = 0o700


class CacheState(StrEnum):
    """Integrity state of a pinned binary in the per-user cache."""

    MISSING = "missing"
    VALID = "valid"
    CORRUPT = "corrupt"


def sha256_file(path: Path) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of `path`."""
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _hash_fd(fd: int) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of an already-open file descriptor."""
    with os.fdopen(fd, "rb", closefd=False) as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _verify_digest(path: Path, pin: ArtifactPin) -> None:
    """Verify `path` matches `pin.sha256`, raising ChecksumMismatchError on mismatch."""
    actual = sha256_file(path)
    if actual != pin.sha256:
        raise ChecksumMismatchError(
            artifact_name=pin.name,
            expected_sha256=pin.sha256,
            actual_sha256=actual,
        )


def _normalize_dir(path: Path) -> Path:
    """Expand user markers and return a normalized absolute Path without interior `//`."""
    return Path(os.path.normpath(str(path.expanduser().resolve())))


def ensure_cache_outside_project(cache_dir: Path, project_root: Path) -> None:
    """Refuse a cache directory that resolves inside `project_root`."""
    norm_cache = _normalize_dir(cache_dir)
    norm_project = _normalize_dir(project_root)
    if norm_cache.is_relative_to(norm_project):
        msg = (
            f"Tool cache directory {norm_cache} must not resolve inside project directory "
            f"{norm_project}."
        )
        raise CacheLocationError(msg)


def resolve_cache_dir(
    *,
    env: Mapping[str, str] | None = None,
    system: str | None = None,
    project_root: Path | None = None,
) -> Path:
    """Resolve the per-user smolquint cache directory outside any project or worktree."""
    active_env = os.environ if env is None else env
    override = active_env.get("SMOLQUINT_CACHE_DIR", "").strip()
    if override:
        resolved = _normalize_dir(Path(override))
    else:
        home_raw = active_env.get("HOME", "").strip()
        home = Path(home_raw) if home_raw else Path.home()
        resolved_system = _platform.system() if system is None else system

        if resolved_system == "Darwin":
            resolved = _normalize_dir(home / "Library" / "Caches" / "smolquint")
        else:
            xdg_raw = active_env.get("XDG_CACHE_HOME", "").strip()
            if xdg_raw and Path(xdg_raw).is_absolute():
                resolved = _normalize_dir(Path(xdg_raw) / "smolquint")
            else:
                resolved = _normalize_dir(home / ".cache" / "smolquint")

    if project_root is not None:
        ensure_cache_outside_project(resolved, project_root)
    return resolved


def _open_regular_nofollow(path: Path) -> tuple[int, os.stat_result] | None:
    """Open `path` read-only without following symlinks or blocking on FIFOs."""
    try:
        lstat_res = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(lstat_res.st_mode):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None
    return fd, st


def _use_valid_existing(target: Path, pin: ArtifactPin) -> Path | None:
    """Return `target` if it is a regular non-symlink file matching `pin.sha256`."""
    opened = _open_regular_nofollow(target)
    if opened is None:
        return None
    fd, st = opened
    try:
        if _hash_fd(fd) != pin.sha256:
            return None
        if not (st.st_mode & stat.S_IXUSR):
            os.fchmod(fd, EXECUTABLE_MODE)
    finally:
        os.close(fd)
    return target


def _remove_corrupt_entry(target: Path) -> None:
    """Remove a corrupt managed cache entry (file, symlink, or directory) if present."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)


class ToolCache:
    """Content- and version-addressed per-user cache for downloaded tool binaries."""

    def __init__(
        self,
        *,
        cache_dir: Path,
        downloader: Downloader,
        project_root: Path | None = None,
    ) -> None:
        """Initialize the cache rooted at `cache_dir` using `downloader` on cache misses."""
        self._cache_dir = _normalize_dir(cache_dir)
        if project_root is not None:
            ensure_cache_outside_project(self._cache_dir, project_root)
        self._downloader = downloader

    @property
    def cache_dir(self) -> Path:
        """Return the normalized root directory of this tool cache."""
        return self._cache_dir

    def binary_path(self, pin: ArtifactPin) -> Path:
        """Return the deterministic cache path for a pinned standalone executable."""
        platform_segment = "any" if pin.platform is None else pin.platform.value
        return (
            self._cache_dir
            / "tools"
            / pin.name
            / pin.version
            / platform_segment
            / pin.sha256
            / pin.name
        )

    def artifact_path(self, pin: ArtifactPin) -> Path:
        """Return the deterministic cache path for any pinned tool artifact."""
        return self.binary_path(pin)

    def inspect_binary(self, pin: ArtifactPin) -> CacheState:
        """Report whether `pin` is missing, valid, or corrupt in the cache."""
        target = self.binary_path(pin)
        try:
            os.lstat(target)
        except FileNotFoundError:
            return CacheState.MISSING

        opened = _open_regular_nofollow(target)
        if opened is None:
            return CacheState.CORRUPT
        fd, st = opened
        try:
            if _hash_fd(fd) == pin.sha256 and bool(st.st_mode & stat.S_IXUSR):
                return CacheState.VALID
        finally:
            os.close(fd)
        return CacheState.CORRUPT

    def inspect(self, pin: ArtifactPin) -> CacheState:
        """Read-only integrity inspection for any pinned tool artifact in the cache."""
        return self.inspect_binary(pin)

    def ensure_binary(self, pin: ArtifactPin) -> Path:
        """Return a verified executable path for `pin`, recovering corrupt entries via download."""
        target = self.binary_path(pin)
        existing = _use_valid_existing(target, pin)
        if existing is not None:
            return existing

        _remove_corrupt_entry(target)

        staging_dir = self._cache_dir / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True, mode=STAGING_DIR_MODE)
        fd, raw_staging = tempfile.mkstemp(
            prefix=f"{pin.name}-",
            suffix=".part",
            dir=staging_dir,
        )
        os.close(fd)
        staging_path = Path(raw_staging)

        try:
            self._downloader.download(pin.url, staging_path)
            _verify_digest(staging_path, pin)
            staging_path.chmod(EXECUTABLE_MODE)
            target.parent.mkdir(parents=True, exist_ok=True)
            staging_path.replace(target)
        except DownloadError:
            staging_path.unlink(missing_ok=True)
            concurrent = _use_valid_existing(target, pin)
            if concurrent is not None:
                return concurrent
            raise
        except BaseException:
            staging_path.unlink(missing_ok=True)
            raise

        return target
