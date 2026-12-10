# Copyright 2026 Steven Cutting
"""Per-user tool cache keyed by tool, version, platform, and SHA-256 (decision 0013)."""

import hashlib
import os
import platform as _platform
import tempfile
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

from smolquint.download import Downloader
from smolquint.errors import ChecksumMismatchError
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


def resolve_cache_dir(
    *,
    env: Mapping[str, str] | None = None,
    system: str | None = None,
) -> Path:
    """Resolve the per-user smolquint cache directory outside any project or worktree."""
    active_env = os.environ if env is None else env
    override = active_env.get("SMOLQUINT_CACHE_DIR", "").strip()
    if override:
        return _normalize_dir(Path(override))

    home_raw = active_env.get("HOME", "").strip()
    home = Path(home_raw) if home_raw else Path.home()
    resolved_system = _platform.system() if system is None else system

    if resolved_system == "Darwin":
        return _normalize_dir(home / "Library" / "Caches" / "smolquint")

    xdg_raw = active_env.get("XDG_CACHE_HOME", "").strip()
    if xdg_raw and Path(xdg_raw).is_absolute():
        return _normalize_dir(Path(xdg_raw) / "smolquint")
    return _normalize_dir(home / ".cache" / "smolquint")


class ToolCache:
    """Content- and version-addressed per-user cache for downloaded tool binaries."""

    def __init__(self, *, cache_dir: Path, downloader: Downloader) -> None:
        """Initialize the cache rooted at `cache_dir` using `downloader` on cache misses."""
        self._cache_dir = _normalize_dir(cache_dir)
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

    def inspect_binary(self, pin: ArtifactPin) -> CacheState:
        """Report whether `pin` is missing, valid, or corrupt in the cache."""
        target = self.binary_path(pin)
        if not target.is_file():
            return CacheState.MISSING
        if sha256_file(target) == pin.sha256 and os.access(target, os.X_OK):
            return CacheState.VALID
        return CacheState.CORRUPT

    def ensure_binary(self, pin: ArtifactPin) -> Path:
        """Return a verified executable path for `pin`, downloading on a cache miss."""
        target = self.binary_path(pin)
        if target.is_file():
            _verify_digest(target, pin)
            if not os.access(target, os.X_OK):
                target.chmod(EXECUTABLE_MODE)
            return target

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
        except BaseException:
            staging_path.unlink(missing_ok=True)
            raise

        return target
