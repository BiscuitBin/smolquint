# Copyright 2026 Steven Cutting
"""Per-user tool cache keyed by tool, version, platform, and SHA-256 (decision 0013)."""

import contextlib
import errno
import fcntl
import functools
import hashlib
import json
import math
import os
import platform as _platform
import shutil
import stat
import tarfile
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TypeGuard

import anyio

from smolquint.async_process import DEFAULT_THREAD_LIMITER_TOKENS
from smolquint.download import Downloader
from smolquint.errors import (
    ArchiveError,
    CacheError,
    CacheLocationError,
    ChecksumMismatchError,
    DownloadError,
)
from smolquint.pins import ArtifactKind, ArtifactPin

EXECUTABLE_MODE = 0o755
REGULAR_FILE_MODE = 0o644
STAGING_DIR_MODE = 0o700
ARCHIVE_MANIFEST_NAME = ".smolquint-archive.json"
PROJECT_ID_HEX_LEN = 16
DEFAULT_LOCK_INITIAL_BACKOFF_SECONDS = 0.01
DEFAULT_LOCK_MAX_BACKOFF_SECONDS = 0.1
DEFAULT_CLEANUP_TIMEOUT_SECONDS = 30.0


def _remove_staging_tree(path: Path) -> None:
    """Remove an extracted staging directory tree if it still exists."""
    if path.exists():
        shutil.rmtree(path)


async def _cancel_checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


def _is_lock_contended(exc: OSError) -> bool:
    """Return True when non-blocking `flock` failed because another holder owns the lock."""
    return isinstance(exc, BlockingIOError) or exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}


def _validate_positive_finite(name: str, value: float) -> float:
    """Ensure a numeric duration parameter is finite, positive, and not a bool."""
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a finite positive number, got {value!r}"
        raise ValueError(msg)
    return float(value)


class CacheState(StrEnum):
    """Integrity state of a pinned binary or archive in the per-user cache."""

    MISSING = "missing"
    VALID = "valid"
    CORRUPT = "corrupt"


@dataclass(frozen=True)
class CacheInspection:
    """Result of read-only integrity inspection for one pinned tool artifact."""

    state: CacheState
    reason: str | None = None


@dataclass(frozen=True)
class _ArchiveManifest:
    """Validated manifest recorded alongside an extracted archive in the cache."""

    directories: frozenset[str]
    files: dict[str, str]
    symlinks: dict[str, str]


@dataclass
class _ExtractedArchiveState:
    """Mutable accumulator of extracted directories, file digests, and symlinks."""

    directories: set[str] = field(default_factory=set)
    files: dict[str, str] = field(default_factory=dict)
    symlinks: dict[str, str] = field(default_factory=dict)


@dataclass
class _ObservedArchiveTree:
    """On-disk entries observed while walking an extracted archive directory."""

    directories: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)
    symlinks: dict[str, str] = field(default_factory=dict)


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
    try:
        return Path(os.path.normpath(str(path.expanduser().resolve())))
    except (OSError, RuntimeError) as exc:
        msg = f"Failed to resolve cache path {path}: {exc}"
        raise CacheError(msg) from exc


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


def _binary_mode_reason(mode: int) -> str | None:
    """Return a corruption reason when `mode` is not a regular file, else None."""
    if stat.S_ISLNK(mode):
        return "expected regular file, found link"
    if stat.S_ISDIR(mode):
        return "expected regular file, found directory"
    if not stat.S_ISREG(mode):
        return "expected regular file, found non-regular entry"
    return None


def _inspect_binary_path(target: Path, pin: ArtifactPin) -> CacheInspection:
    """Inspect a cached standalone binary without mutating or following symlinks."""
    try:
        lstat_res = os.lstat(target)
    except FileNotFoundError:
        return CacheInspection(state=CacheState.MISSING)

    mode_reason = _binary_mode_reason(lstat_res.st_mode)
    if mode_reason is not None:
        return CacheInspection(state=CacheState.CORRUPT, reason=mode_reason)

    opened = _open_regular_nofollow(target)
    if opened is None:
        return CacheInspection(
            state=CacheState.CORRUPT,
            reason="unable to open cached binary as a regular file",
        )
    fd, st = opened
    try:
        if _hash_fd(fd) != pin.sha256:
            return CacheInspection(state=CacheState.CORRUPT, reason="SHA-256 checksum mismatch")
        if not (st.st_mode & stat.S_IXUSR):
            return CacheInspection(
                state=CacheState.CORRUPT,
                reason="cached binary is not executable",
            )
    finally:
        os.close(fd)
    return CacheInspection(state=CacheState.VALID)


def _remove_corrupt_entry(target: Path) -> None:
    """Remove a corrupt managed cache entry (file, symlink, or directory) if present."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return
    except OSError as exc:
        msg = f"Failed to inspect corrupt cache entry {target}: {exc}"
        raise CacheError(msg) from exc
    try:
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
    except OSError as exc:
        msg = f"Failed to remove corrupt cache entry {target}: {exc}"
        raise CacheError(msg) from exc


def _validate_archive_member_path(raw_name: str, *, archive_name: str) -> PurePosixPath | None:
    """Validate one tar member path, returning a clean relative PurePosixPath or None for `.`."""
    if "\x00" in raw_name:
        msg = f"Archive {archive_name} contains a NUL byte in member name {raw_name!r}."
        raise ArchiveError(msg)
    if raw_name.startswith("/") or PurePosixPath(raw_name).is_absolute():
        msg = f"Archive {archive_name} contains an absolute member path: {raw_name!r}."
        raise ArchiveError(msg)

    raw_parts = PurePosixPath(raw_name).parts
    if ".." in raw_parts:
        msg = f"Archive {archive_name} contains a `..` traversal component: {raw_name!r}."
        raise ArchiveError(msg)

    clean_parts = tuple(part for part in raw_parts if part not in ("", "."))
    if not clean_parts:
        return None
    rel = PurePosixPath(*clean_parts)
    if rel == PurePosixPath(ARCHIVE_MANIFEST_NAME):
        msg = f"Archive {archive_name} collides with reserved manifest {ARCHIVE_MANIFEST_NAME!r}."
        raise ArchiveError(msg)
    return rel


def _ensure_no_symlink_ancestors(root: Path, rel: PurePosixPath, *, archive_name: str) -> Path:
    """Verify no existing ancestor of `rel` inside `root` is a symlink and return target Path."""
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink():
            msg = (
                f"Archive {archive_name} extracts through a symlink directory: {rel.as_posix()!r}."
            )
            raise ArchiveError(msg)
    dest = current / rel.parts[-1]
    if dest.is_symlink():
        msg = f"Archive {archive_name} overwrites symlink entry: {rel.as_posix()!r}."
        raise ArchiveError(msg)
    return dest


def _record_parent_dirs(rel: PurePosixPath, directories: set[str]) -> None:
    """Record every non-root parent directory of `rel` in `directories`."""
    for parent in rel.parents:
        if parent != PurePosixPath("."):
            directories.add(parent.as_posix())


def _assert_symlink_stays_in_root(
    link_path: Path,
    *,
    resolved_root: Path,
    archive_name: str,
    rel_posix: str,
    link_target: str,
) -> None:
    """Verify `os.path.realpath(link_path)` stays inside `resolved_root`, raising ArchiveError."""
    resolved_target = Path(os.path.realpath(link_path))
    if not resolved_target.is_relative_to(resolved_root):
        msg = f"Archive {archive_name} contains escaping symlink {rel_posix!r} -> {link_target!r}."
        raise ArchiveError(msg)


def _extract_symlink_member(
    member: tarfile.TarInfo,
    rel: PurePosixPath,
    *,
    extract_root: Path,
    archive_name: str,
    state: _ExtractedArchiveState,
) -> None:
    """Validate and extract a symlink tar member, verifying realpath containment."""
    link_target = member.linkname
    if not link_target or "\x00" in link_target or link_target.startswith("/"):
        msg = (
            f"Archive {archive_name} contains forbidden symlink target "
            f"{link_target!r} at {member.name!r}."
        )
        raise ArchiveError(msg)
    dest = _ensure_no_symlink_ancestors(extract_root, rel, archive_name=archive_name)
    resolved_root = Path(os.path.realpath(extract_root))
    lexical_target = Path(os.path.normpath(str(Path(os.path.realpath(dest.parent)) / link_target)))
    if not lexical_target.is_relative_to(resolved_root):
        msg = (
            f"Archive {archive_name} contains escaping symlink {member.name!r} -> {link_target!r}."
        )
        raise ArchiveError(msg)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _record_parent_dirs(rel, state.directories)
    dest.symlink_to(link_target)
    _assert_symlink_stays_in_root(
        dest,
        resolved_root=resolved_root,
        archive_name=archive_name,
        rel_posix=rel.as_posix(),
        link_target=link_target,
    )
    state.symlinks[rel.as_posix()] = link_target


def _extract_tar_member(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    *,
    extract_root: Path,
    archive_name: str,
    state: _ExtractedArchiveState,
) -> None:
    """Validate and extract one tar member under decision 0011's archive safety policy."""
    rel = _validate_archive_member_path(member.name, archive_name=archive_name)
    if rel is None:
        return

    if member.islnk():
        msg = f"Archive {archive_name} contains forbidden hard link: {member.name!r}."
        raise ArchiveError(msg)

    if member.isdir():
        dest = _ensure_no_symlink_ancestors(extract_root, rel, archive_name=archive_name)
        dest.mkdir(parents=True, exist_ok=True, mode=EXECUTABLE_MODE)
        state.directories.add(rel.as_posix())
        _record_parent_dirs(rel, state.directories)
        return

    if member.issym():
        _extract_symlink_member(
            member,
            rel,
            extract_root=extract_root,
            archive_name=archive_name,
            state=state,
        )
        return

    if member.isfile():
        dest = _ensure_no_symlink_ancestors(extract_root, rel, archive_name=archive_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _record_parent_dirs(rel, state.directories)
        stream = tf.extractfile(member)
        if stream is None:
            msg = f"Archive {archive_name} failed to read regular file {member.name!r}."
            raise ArchiveError(msg)
        hasher = hashlib.sha256()
        with stream, dest.open("wb") as out_fh:
            while chunk := stream.read(65_536):
                hasher.update(chunk)
                out_fh.write(chunk)
        mode = EXECUTABLE_MODE if (member.mode & 0o111) else REGULAR_FILE_MODE
        dest.chmod(mode)
        state.files[rel.as_posix()] = hasher.hexdigest()
        return

    msg = f"Archive {archive_name} contains unsupported member type for {member.name!r}."
    raise ArchiveError(msg)


def _extract_archive_safely(
    archive_path: Path,
    extract_root: Path,
    *,
    pin: ArtifactPin,
    required_executables: Sequence[Path],
) -> None:
    """Safely extract `archive_path` into `extract_root`, verifying symlinks and executables."""
    state = _ExtractedArchiveState()
    try:
        with tarfile.open(archive_path, mode="r:*") as tf:
            for member in tf.getmembers():
                _extract_tar_member(
                    tf,
                    member,
                    extract_root=extract_root,
                    archive_name=pin.filename,
                    state=state,
                )
    except ArchiveError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        msg = f"Failed to extract archive {pin.filename}: {exc}"
        raise ArchiveError(msg) from exc

    resolved_root = Path(os.path.realpath(extract_root))
    for rel_posix, link_target in state.symlinks.items():
        _assert_symlink_stays_in_root(
            extract_root / rel_posix,
            resolved_root=resolved_root,
            archive_name=pin.filename,
            rel_posix=rel_posix,
            link_target=link_target,
        )

    for req_rel in required_executables:
        rel_posix = req_rel.as_posix()
        req_path = extract_root / req_rel
        opened = _open_regular_nofollow(req_path)
        if opened is None or rel_posix not in state.files:
            msg = f"Archive {pin.filename} is missing required executable {rel_posix!r}."
            raise ArchiveError(msg)
        fd, st = opened
        os.close(fd)
        if not (st.st_mode & stat.S_IXUSR):
            msg = f"Archive {pin.filename} entry {rel_posix!r} is not executable."
            raise ArchiveError(msg)

    manifest = {
        "archive_sha256": pin.sha256,
        "directories": sorted(state.directories),
        "files": state.files,
        "symlinks": state.symlinks,
    }
    try:
        (extract_root / ARCHIVE_MANIFEST_NAME).write_text(
            json.dumps(manifest, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        msg = f"Failed to write archive manifest for {pin.name}: {exc}"
        raise CacheError(msg) from exc


def _is_str_dict(raw: object) -> TypeGuard[dict[str, str]]:
    """Return True if `raw` is a dict mapping strings to strings."""
    return isinstance(raw, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    )


def _load_archive_manifest(
    target_dir: Path,
    expected_archive_sha256: str,
) -> tuple[_ArchiveManifest | None, str | None]:
    """Read and validate the extracted archive manifest, returning `(manifest, reason)`."""
    manifest_opened = _open_regular_nofollow(target_dir / ARCHIVE_MANIFEST_NAME)
    if manifest_opened is None:
        return None, f"missing or unreadable archive manifest {ARCHIVE_MANIFEST_NAME}"
    manifest_fd, _ = manifest_opened
    try:
        with os.fdopen(manifest_fd, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError, UnicodeDecodeError):
        return None, f"malformed archive manifest {ARCHIVE_MANIFEST_NAME}"

    if not isinstance(manifest, dict):
        return None, f"invalid archive manifest {ARCHIVE_MANIFEST_NAME}"
    if manifest.get("archive_sha256") != expected_archive_sha256:
        return None, "archive manifest SHA-256 mismatch"

    raw_dirs = manifest.get("directories")
    raw_files = manifest.get("files")
    raw_symlinks = manifest.get("symlinks")
    if (
        not isinstance(raw_dirs, list)
        or not all(isinstance(entry, str) for entry in raw_dirs)
        or not _is_str_dict(raw_files)
        or not _is_str_dict(raw_symlinks)
    ):
        return None, f"incomplete or malformed archive manifest {ARCHIVE_MANIFEST_NAME}"

    return (
        _ArchiveManifest(
            directories=frozenset(raw_dirs),
            files=dict(raw_files),
            symlinks=dict(raw_symlinks),
        ),
        None,
    )


def _scan_archive_tree(target_dir: Path) -> tuple[_ObservedArchiveTree | None, str | None]:
    """Walk `target_dir` without following symlinks, rejecting non-regular special entries."""
    observed = _ObservedArchiveTree()
    stack: list[tuple[Path, PurePosixPath]] = [(target_dir, PurePosixPath())]
    while stack:
        current_dir, rel_prefix = stack.pop()
        with os.scandir(current_dir) as entries:
            for entry in entries:
                rel = rel_prefix / entry.name if rel_prefix.parts else PurePosixPath(entry.name)
                rel_posix = rel.as_posix()
                if rel_posix == ARCHIVE_MANIFEST_NAME:
                    continue
                if entry.is_symlink():
                    observed.symlinks[rel_posix] = str(Path(entry.path).readlink())
                elif entry.is_dir(follow_symlinks=False):
                    observed.directories.add(rel_posix)
                    stack.append((Path(entry.path), rel))
                elif entry.is_file(follow_symlinks=False):
                    observed.files.add(rel_posix)
                else:
                    return None, f"unexpected non-regular entry in archive: {rel_posix}"
    return observed, None


def _compare_archive_sets(
    manifest: _ArchiveManifest,
    observed: _ObservedArchiveTree,
) -> str | None:
    """Return a corruption reason if observed dirs/files/symlinks differ from `manifest`."""
    expected_files = set(manifest.files)
    expected_symlinks = set(manifest.symlinks)
    checks: tuple[tuple[set[str], set[str] | frozenset[str], str], ...] = (
        (observed.directories, manifest.directories, "directory"),
        (observed.files, expected_files, "file"),
        (set(observed.symlinks), expected_symlinks, "symlink"),
    )
    for actual_set, expected_set, label in checks:
        extra = sorted(actual_set - expected_set)
        if extra:
            return f"unexpected {label} in archive: {extra[0]}"
        missing = sorted(expected_set - actual_set)
        if missing:
            return f"missing {label} in archive: {missing[0]}"
    return None


def _verify_archive_symlinks(
    target_dir: Path,
    manifest: _ArchiveManifest,
    observed: _ObservedArchiveTree,
) -> str | None:
    """Verify every archive symlink target matches manifest and stays inside `target_dir`."""
    resolved_root = Path(os.path.realpath(target_dir))
    for rel_posix, expected_target in sorted(manifest.symlinks.items()):
        actual_target = observed.symlinks[rel_posix]
        if actual_target != expected_target:
            return (
                f"symlink {rel_posix} target mismatch: "
                f"expected {expected_target!r}, got {actual_target!r}"
            )
        resolved_link = Path(os.path.realpath(target_dir / rel_posix))
        if not resolved_link.is_relative_to(resolved_root):
            return f"symlink {rel_posix} escapes archive directory"
    return None


def _verify_archive_files(
    target_dir: Path,
    manifest: _ArchiveManifest,
    required_set: set[str],
) -> str | None:
    """Verify required executables and SHA-256 digests of every file in `manifest`."""
    missing_req = sorted(required_set - set(manifest.files))
    if missing_req:
        return f"missing required executable in archive: {missing_req[0]}"

    for rel_posix, expected_digest in sorted(manifest.files.items()):
        opened = _open_regular_nofollow(target_dir / rel_posix)
        if opened is None:
            return f"unreadable or non-regular file in archive: {rel_posix}"
        fd, file_st = opened
        try:
            if _hash_fd(fd) != expected_digest:
                return f"SHA-256 checksum mismatch for {rel_posix}"
            if rel_posix in required_set and not (file_st.st_mode & stat.S_IXUSR):
                return f"required executable is not executable: {rel_posix}"
        finally:
            os.close(fd)
    return None


def _inspect_archive_dir(
    target_dir: Path,
    pin: ArtifactPin,
    required_executables: Sequence[Path],
) -> CacheInspection:
    """Inspect an extracted archive directory and return `(state, reason)`."""
    try:
        st = os.lstat(target_dir)
    except FileNotFoundError:
        return CacheInspection(state=CacheState.MISSING)
    if not stat.S_ISDIR(st.st_mode):
        kind = "link" if stat.S_ISLNK(st.st_mode) else "non-directory entry"
        return CacheInspection(
            state=CacheState.CORRUPT,
            reason=f"expected archive directory, found {kind}",
        )

    manifest, manifest_err = _load_archive_manifest(target_dir, pin.sha256)
    if manifest is None:
        return CacheInspection(state=CacheState.CORRUPT, reason=manifest_err)

    observed, scan_err = _scan_archive_tree(target_dir)
    if observed is None:
        return CacheInspection(state=CacheState.CORRUPT, reason=scan_err)

    required_set = {req.as_posix() for req in required_executables}
    reason = (
        _compare_archive_sets(manifest, observed)
        or _verify_archive_symlinks(target_dir, manifest, observed)
        or _verify_archive_files(target_dir, manifest, required_set)
    )
    if reason is not None:
        return CacheInspection(state=CacheState.CORRUPT, reason=reason)
    return CacheInspection(state=CacheState.VALID)


def _atomic_symlink(target: Path, link_path: Path) -> None:
    """Atomically point `link_path` at `target`, replacing any stale symlink or directory."""
    try:
        st = os.lstat(link_path)
    except FileNotFoundError:
        st = None

    if st is not None:
        if stat.S_ISLNK(st.st_mode) and link_path.readlink() == target:
            return
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(link_path)

    tmp_link = link_path.parent / f".{link_path.name}.{os.getpid()}.tmp"
    tmp_link.unlink(missing_ok=True)
    try:
        tmp_link.symlink_to(target)
        tmp_link.replace(link_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_link.unlink(missing_ok=True)
        raise


def _validate_quint_home_entry_name(entry_name: str) -> None:
    """Ensure `entry_name` is a single safe path segment inside `QUINT_HOME`."""
    if (
        not entry_name
        or "\x00" in entry_name
        or "/" in entry_name
        or "\\" in entry_name
        or entry_name in {".", ".."}
    ):
        msg = f"Invalid QUINT_HOME entry name: {entry_name!r}."
        raise CacheError(msg)


class ToolCache:
    """Content- and version-addressed per-user cache for downloaded tool binaries and archives."""

    def __init__(  # noqa: PLR0913  Explicit cache tuning keywords avoid extra config wrapper.
        self,
        *,
        cache_dir: Path,
        downloader: Downloader,
        project_root: Path | None = None,
        thread_limiter: anyio.CapacityLimiter | None = None,
        thread_limiter_tokens: int = DEFAULT_THREAD_LIMITER_TOKENS,
        lock_initial_backoff_seconds: float = DEFAULT_LOCK_INITIAL_BACKOFF_SECONDS,
        lock_max_backoff_seconds: float = DEFAULT_LOCK_MAX_BACKOFF_SECONDS,
    ) -> None:
        """Initialize the cache rooted at `cache_dir` using `downloader` on cache misses."""
        if isinstance(thread_limiter_tokens, bool) or thread_limiter_tokens < 1:
            msg = (
                f"thread_limiter_tokens must be a positive integer, got {thread_limiter_tokens!r}"
            )
            raise ValueError(msg)
        initial_backoff = _validate_positive_finite(
            "lock_initial_backoff_seconds",
            lock_initial_backoff_seconds,
        )
        max_backoff = _validate_positive_finite(
            "lock_max_backoff_seconds",
            lock_max_backoff_seconds,
        )
        if max_backoff < initial_backoff:
            msg = (
                "lock_max_backoff_seconds must be >= lock_initial_backoff_seconds, "
                f"got {max_backoff!r} < {initial_backoff!r}"
            )
            raise ValueError(msg)

        self._cache_dir = _normalize_dir(cache_dir)
        if project_root is not None:
            ensure_cache_outside_project(self._cache_dir, project_root)
        self._downloader = downloader
        self._thread_limiter = thread_limiter
        self._thread_limiter_tokens = thread_limiter_tokens
        self._lock_initial_backoff_seconds = initial_backoff
        self._lock_max_backoff_seconds = max_backoff

    @property
    def cache_dir(self) -> Path:
        """Return the normalized root directory of this tool cache."""
        return self._cache_dir

    def thread_limiter(self) -> anyio.CapacityLimiter:
        """Return this cache's lazily created CapacityLimiter inside the active event loop."""
        if self._thread_limiter is None:
            self._thread_limiter = anyio.CapacityLimiter(self._thread_limiter_tokens)
        return self._thread_limiter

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

    def archive_dir(self, pin: ArtifactPin) -> Path:
        """Return the deterministic cache directory for an extracted pinned archive."""
        platform_segment = "any" if pin.platform is None else pin.platform.value
        return self._cache_dir / "tools" / pin.name / pin.version / platform_segment / pin.sha256

    def artifact_path(self, pin: ArtifactPin) -> Path:
        """Return the deterministic cache path for any pinned tool artifact."""
        if pin.kind is ArtifactKind.ARCHIVE:
            return self.archive_dir(pin)
        return self.binary_path(pin)

    async def inspect_binary(self, pin: ArtifactPin) -> CacheState:
        """Report whether standalone binary `pin` is missing, valid, or corrupt in the cache."""
        inspection = await anyio.to_thread.run_sync(
            functools.partial(_inspect_binary_path, self.binary_path(pin), pin),
            limiter=self.thread_limiter(),
        )
        await _cancel_checkpoint()
        return inspection.state

    async def inspect(self, pin: ArtifactPin) -> CacheInspection:
        """Read-only integrity inspection for any pinned tool artifact in the cache."""
        limiter = self.thread_limiter()
        if pin.kind is ArtifactKind.ARCHIVE:
            inspection = await anyio.to_thread.run_sync(
                functools.partial(
                    _inspect_archive_dir,
                    self.archive_dir(pin),
                    pin,
                    pin.required_executables,
                ),
                limiter=limiter,
            )
        else:
            inspection = await anyio.to_thread.run_sync(
                functools.partial(_inspect_binary_path, self.binary_path(pin), pin),
                limiter=limiter,
            )
        await _cancel_checkpoint()
        return inspection

    @contextlib.asynccontextmanager
    async def _artifact_lock(self, pin: ArtifactPin) -> AsyncIterator[None]:
        """Serialize cache mutations for `pin` using cancellable non-blocking `fcntl.flock`."""
        await _cancel_checkpoint()
        locks_dir = self._cache_dir / "locks"
        lock_path = locks_dir / f"{pin.name}-{pin.sha256}"
        try:
            locks_dir.mkdir(parents=True, exist_ok=True, mode=STAGING_DIR_MODE)
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, REGULAR_FILE_MODE)
        except OSError as exc:
            msg = f"Failed to open cache lock {lock_path}: {exc}"
            raise CacheError(msg) from exc

        acquired = False
        delay = self._lock_initial_backoff_seconds
        try:
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if not _is_lock_contended(exc):
                        msg = f"Failed to acquire cache lock {lock_path}: {exc}"
                        raise CacheError(msg) from exc
                await anyio.sleep(delay)
                delay = min(delay * 2.0, self._lock_max_backoff_seconds)
            yield
        finally:
            if acquired:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def _create_staging_file(self, pin: ArtifactPin) -> Path:
        """Create a private file under `<cache>/staging`, wrapping OSError in CacheError."""
        staging_dir = self._cache_dir / "staging"
        try:
            staging_dir.mkdir(parents=True, exist_ok=True, mode=STAGING_DIR_MODE)
            fd, raw_staging = tempfile.mkstemp(
                prefix=f"{pin.name}-",
                suffix=".part",
                dir=staging_dir,
            )
            os.close(fd)
        except OSError as exc:
            msg = f"Failed to prepare cache staging for {pin.name}: {exc}"
            raise CacheError(msg) from exc
        return Path(raw_staging)

    def _create_archive_staging(self, pin: ArtifactPin) -> tuple[Path, Path]:
        """Create staging archive file and extraction dir, cleaning up and raising CacheError."""
        staging_archive = self._create_staging_file(pin)
        try:
            staging_extract = Path(
                tempfile.mkdtemp(prefix=f"{pin.name}-extract-", dir=self._cache_dir / "staging")
            )
        except OSError as exc:
            with contextlib.suppress(OSError):
                staging_archive.unlink(missing_ok=True)
            msg = f"Failed to prepare archive staging for {pin.name}: {exc}"
            raise CacheError(msg) from exc
        return staging_archive, staging_extract

    async def ensure_binary(self, pin: ArtifactPin) -> Path:
        """Return a verified executable path for `pin`, recovering corrupt entries via download."""
        target = self.binary_path(pin)
        limiter = self.thread_limiter()
        async with self._artifact_lock(pin):
            existing = await anyio.to_thread.run_sync(
                functools.partial(_use_valid_existing, target, pin),
                limiter=limiter,
            )
            await _cancel_checkpoint()
            if existing is not None:
                return existing

            await anyio.to_thread.run_sync(_remove_corrupt_entry, target, limiter=limiter)
            await _cancel_checkpoint()
            staging_path = self._create_staging_file(pin)

            try:
                await self._downloader.download(pin.url, staging_path)
                try:
                    await anyio.to_thread.run_sync(
                        functools.partial(_verify_digest, staging_path, pin),
                        limiter=limiter,
                    )
                    await _cancel_checkpoint()
                    staging_path.chmod(EXECUTABLE_MODE)
                except OSError as exc:
                    msg = f"Failed to prepare cached {pin.name} in staging: {exc}"
                    raise CacheError(msg) from exc
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    staging_path.replace(target)
                except OSError as exc:
                    msg = f"Failed to publish cached {pin.name} at {target}: {exc}"
                    raise CacheError(msg) from exc
            except DownloadError:
                with contextlib.suppress(OSError):
                    staging_path.unlink(missing_ok=True)
                concurrent = await anyio.to_thread.run_sync(
                    functools.partial(_use_valid_existing, target, pin),
                    limiter=limiter,
                )
                await _cancel_checkpoint()
                if concurrent is not None:
                    return concurrent
                raise
            except BaseException:
                with contextlib.suppress(OSError):
                    staging_path.unlink(missing_ok=True)
                raise

        return target

    async def ensure_archive(
        self,
        pin: ArtifactPin,
        *,
        required_executables: Sequence[Path] = (),
    ) -> Path:
        """Return a verified extracted archive directory for `pin`, downloading on miss."""
        target = self.archive_dir(pin)
        limiter = self.thread_limiter()
        async with self._artifact_lock(pin):
            try:
                inspection = await anyio.to_thread.run_sync(
                    functools.partial(_inspect_archive_dir, target, pin, required_executables),
                    limiter=limiter,
                )
                await _cancel_checkpoint()
            except OSError as exc:
                msg = f"Failed to inspect cached {pin.name} at {target}: {exc}"
                raise CacheError(msg) from exc
            if inspection.state is CacheState.VALID:
                return target

            await anyio.to_thread.run_sync(_remove_corrupt_entry, target, limiter=limiter)
            await _cancel_checkpoint()
            staging_archive, staging_extract = self._create_archive_staging(pin)
            published = False

            try:
                await self._downloader.download(pin.url, staging_archive)
                try:
                    await anyio.to_thread.run_sync(
                        functools.partial(_verify_digest, staging_archive, pin),
                        limiter=limiter,
                    )
                    await _cancel_checkpoint()
                except OSError as exc:
                    msg = f"Failed to read staged archive for {pin.name}: {exc}"
                    raise CacheError(msg) from exc
                await anyio.to_thread.run_sync(
                    functools.partial(
                        _extract_archive_safely,
                        staging_archive,
                        staging_extract,
                        pin=pin,
                        required_executables=required_executables,
                    ),
                    limiter=limiter,
                )
                await _cancel_checkpoint()
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    staging_extract.rename(target)
                    published = True
                except OSError as exc:
                    msg = f"Failed to publish cached {pin.name} at {target}: {exc}"
                    raise CacheError(msg) from exc
            finally:
                with contextlib.suppress(OSError):
                    staging_archive.unlink(missing_ok=True)
                if not published:
                    with (
                        anyio.move_on_after(DEFAULT_CLEANUP_TIMEOUT_SECONDS, shield=True),
                        contextlib.suppress(OSError),
                    ):
                        await anyio.to_thread.run_sync(
                            _remove_staging_tree,
                            staging_extract,
                            limiter=limiter,
                        )

        return target

    def quint_home_dir(self, project_root: Path | None) -> Path:
        """Return the per-project or global `QUINT_HOME` directory inside the per-user cache."""
        if project_root is None:
            return self._cache_dir / "global" / "quint-home"
        norm_project = _normalize_dir(project_root)
        ensure_cache_outside_project(self._cache_dir, norm_project)
        project_key = hashlib.sha256(str(norm_project).encode("utf-8")).hexdigest()[
            :PROJECT_ID_HEX_LEN
        ]
        return self._cache_dir / "projects" / project_key / "quint-home"

    def project_quint_home(self, project_root: Path) -> Path:
        """Return the isolated per-project `QUINT_HOME` directory inside the per-user cache."""
        return self.quint_home_dir(project_root)

    def link_into_quint_home(
        self,
        project_root: Path | None,
        *,
        entry_name: str,
        target_dir: Path,
    ) -> Path:
        """Atomically symlink `entry_name -> target_dir` inside the resolved `QUINT_HOME`."""
        _validate_quint_home_entry_name(entry_name)
        quint_home = self.quint_home_dir(project_root)
        try:
            quint_home.mkdir(parents=True, exist_ok=True)
            _atomic_symlink(target_dir, quint_home / entry_name)
        except OSError as exc:
            msg = f"Failed to link {entry_name} into QUINT_HOME {quint_home}: {exc}"
            raise CacheError(msg) from exc
        return quint_home

    async def ensure_project_quint_home(
        self,
        project_root: Path | None,
        *,
        evaluator_pin: ArtifactPin,
    ) -> Path:
        """Install the pinned Rust evaluator into the managed `QUINT_HOME` and return it."""
        required = evaluator_pin.required_executables or (Path("quint_evaluator"),)
        evaluator_dir = await self.ensure_archive(evaluator_pin, required_executables=required)
        return self.link_into_quint_home(
            project_root,
            entry_name=f"rust-evaluator-{evaluator_pin.version}",
            target_dir=evaluator_dir,
        )
