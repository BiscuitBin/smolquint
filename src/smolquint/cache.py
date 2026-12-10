# Copyright 2026 Steven Cutting
"""Per-user tool cache keyed by tool, version, platform, and SHA-256 (decisions 0013, 0020)."""

import hashlib
import json
import os
import platform as _platform
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from smolquint.download import Downloader
from smolquint.errors import (
    ArchiveError,
    CacheLocationError,
    ChecksumMismatchError,
    DownloadError,
)
from smolquint.pins import ArtifactPin

EXECUTABLE_MODE = 0o755
REGULAR_FILE_MODE = 0o644
DIRECTORY_MODE = 0o755
STAGING_DIR_MODE = 0o700
_ARCHIVE_COPY_CHUNK = 65_536
_MAX_SYMLINK_HOPS = 64
_MANIFEST_FILENAME = "manifest.json"


class CacheState(StrEnum):
    """Integrity state of a pinned tool binary or archive bundle in the per-user cache."""

    MISSING = "missing"
    VALID = "valid"
    CORRUPT = "corrupt"


@dataclass(frozen=True)
class _FileRecord:
    """Recorded regular file integrity metadata inside an archive manifest."""

    sha256: str
    executable: bool


@dataclass(frozen=True)
class _ArchiveManifest:
    """Integrity manifest describing an extracted tool archive tree."""

    archive_sha256: str
    dirs: frozenset[str]
    files: Mapping[str, _FileRecord]
    symlinks: Mapping[str, str]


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
    """Open `path` read-only without following symlinks, returning `(fd, fstat)` if regular."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None
    return fd, st


def _is_real_dir(path: Path) -> bool:
    """Return True if `path` exists as a real directory (never following a symlink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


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


def _normalize_tar_path(raw_name: str) -> PurePosixPath | None:
    """Validate and normalize one tar member path relative to the extraction root."""
    if "\x00" in raw_name:
        msg = f"Archive member name contains NUL byte: {raw_name!r}"
        raise ArchiveError(msg)
    if raw_name.startswith("/"):
        msg = f"Archive member uses an absolute path: {raw_name!r}"
        raise ArchiveError(msg)

    normalized: list[str] = []
    for part in PurePosixPath(raw_name).parts:
        if part == "..":
            msg = f"Archive member path escapes extraction root: {raw_name!r}"
            raise ArchiveError(msg)
        if part not in {"", "."}:
            normalized.append(part)
    if not normalized:
        return None
    return PurePosixPath(*normalized)


def _validate_symlink_lexical(rel: PurePosixPath, linkname: str) -> None:
    """Reject empty, NUL, absolute, or lexically escaping symlink targets."""
    if not linkname or "\x00" in linkname or linkname.startswith("/"):
        msg = f"Unsafe symlink target {linkname!r} for {rel.as_posix()!r}."
        raise ArchiveError(msg)
    stack = list(rel.parent.parts)
    for segment in linkname.split("/"):
        if segment in {"", "."}:
            continue
        if segment == "..":
            if not stack:
                msg = f"Unsafe symlink {rel.as_posix()!r} escapes root via {linkname!r}."
                raise ArchiveError(msg)
            stack.pop()
        else:
            stack.append(segment)


def _resolve_symlink_in_tree(
    start: PurePosixPath,
    symlinks: Mapping[PurePosixPath, str],
) -> PurePosixPath:
    """Resolve chained symlinks inside an archive tree, rejecting escapes and loops."""
    stack: list[str] = []
    queue = list(start.parts)
    active_links: set[PurePosixPath] = set()
    hops = 0

    while queue:
        segment = queue.pop(0)
        if segment in {"", "."}:
            continue
        if segment == "..":
            if not stack:
                msg = f"Unsafe symlink {start.as_posix()!r} escapes archive root."
                raise ArchiveError(msg)
            stack.pop()
            continue
        stack.append(segment)
        candidate = PurePosixPath(*stack)
        target = symlinks.get(candidate)
        if target is not None:
            hops += 1
            if candidate in active_links or hops > _MAX_SYMLINK_HOPS:
                msg = f"Unsafe symlink loop involving {start.as_posix()!r}."
                raise ArchiveError(msg)
            active_links.add(candidate)
            stack.pop()
            queue = [*target.split("/"), *queue]
    return PurePosixPath(*stack)


def _collect_parent_dirs(
    all_paths: set[PurePosixPath],
    symlinks: Mapping[PurePosixPath, str],
) -> set[PurePosixPath]:
    """Verify no archive member sits under a symlink and collect all implicit parent dirs."""
    implicit_dirs: set[PurePosixPath] = set()
    for rel in all_paths:
        for ancestor in rel.parents:
            if ancestor in symlinks:
                msg = (
                    f"Archive member {rel.as_posix()!r} traverses symlink {ancestor.as_posix()!r}."
                )
                raise ArchiveError(msg)
            if ancestor != PurePosixPath("."):
                implicit_dirs.add(ancestor)
    return implicit_dirs


def _plan_archive_members(
    members: list[tarfile.TarInfo],
) -> tuple[
    set[PurePosixPath],
    list[tuple[PurePosixPath, tarfile.TarInfo]],
    dict[PurePosixPath, str],
]:
    """Validate all tar members before touching the filesystem."""
    dirs: set[PurePosixPath] = set()
    files: list[tuple[PurePosixPath, tarfile.TarInfo]] = []
    file_paths: set[PurePosixPath] = set()
    symlinks: dict[PurePosixPath, str] = {}

    for member in members:
        if member.islnk():
            msg = f"Refusing hard link in archive: {member.name!r}"
            raise ArchiveError(msg)
        if not (member.isdir() or member.isfile() or member.issym()):
            msg = f"Refusing unsupported member type in archive: {member.name!r}"
            raise ArchiveError(msg)

        rel = _normalize_tar_path(member.name)
        if rel is None:
            continue

        if member.isdir():
            dirs.add(rel)
        elif member.isfile():
            file_paths.add(rel)
            files.append((rel, member))
        else:
            _validate_symlink_lexical(rel, member.linkname)
            symlinks[rel] = member.linkname

    for sym_path in symlinks:
        _resolve_symlink_in_tree(sym_path, symlinks)

    dirs.update(_collect_parent_dirs(dirs | file_paths | set(symlinks), symlinks))
    return dirs, files, symlinks


def _validate_archive_entrypoint(
    pin: ArtifactPin,
    files: Mapping[str, _FileRecord],
    symlinks: Mapping[str, str],
) -> None:
    """Ensure `pin.entrypoint` (when declared) resolves to an executable extracted file."""
    if pin.entrypoint is None:
        return
    symlink_paths = {PurePosixPath(k): v for k, v in symlinks.items()}
    resolved = _resolve_symlink_in_tree(PurePosixPath(pin.entrypoint), symlink_paths).as_posix()
    record = files.get(resolved)
    if record is None:
        msg = f"Archive for {pin.name} is missing expected entrypoint {pin.entrypoint!r}."
        raise ArchiveError(msg)
    if not record.executable:
        msg = f"Archive entrypoint {pin.entrypoint!r} for {pin.name} is not executable."
        raise ArchiveError(msg)


def _extract_regular_member(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    dest: Path,
) -> _FileRecord:
    """Stream one validated regular tar member to `dest`, hashing and preserving `+x`."""
    extracted = tf.extractfile(member)
    if extracted is None:  # pragma: no cover - guarded by member.isfile()
        msg = f"Failed to read regular file member {member.name!r}."
        raise ArchiveError(msg)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
    hasher = hashlib.sha256()
    with extracted, dest.open("wb") as out_fh:
        while chunk := extracted.read(_ARCHIVE_COPY_CHUNK):
            hasher.update(chunk)
            out_fh.write(chunk)
    executable = bool(member.mode & 0o111)
    dest.chmod(EXECUTABLE_MODE if executable else REGULAR_FILE_MODE)
    return _FileRecord(sha256=hasher.hexdigest(), executable=executable)


def _extract_archive_safely(
    archive_path: Path,
    tree_dir: Path,
    pin: ArtifactPin,
) -> _ArchiveManifest:
    """Safely extract `archive_path` into `tree_dir` and build its integrity manifest."""
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            dirs, files, symlinks = _plan_archive_members(tf.getmembers())

            for rel_dir in sorted(dirs):
                (tree_dir / rel_dir).mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)

            file_records = {
                rel_file.as_posix(): _extract_regular_member(tf, member, tree_dir / rel_file)
                for rel_file, member in files
            }

            symlink_records: dict[str, str] = {}
            for rel_sym, target in sorted(symlinks.items()):
                dest = tree_dir / rel_sym
                dest.parent.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
                dest.symlink_to(target)
                symlink_records[rel_sym.as_posix()] = target
    except ArchiveError:
        raise
    except (tarfile.TarError, OSError) as exc:
        msg = f"Failed to extract archive for {pin.name}: {exc}"
        raise ArchiveError(msg) from exc

    _validate_archive_entrypoint(pin, file_records, symlink_records)
    return _ArchiveManifest(
        archive_sha256=pin.sha256,
        dirs=frozenset(d.as_posix() for d in dirs),
        files=file_records,
        symlinks=symlink_records,
    )


def _write_manifest(path: Path, manifest: _ArchiveManifest) -> None:
    """Serialize `_ArchiveManifest` to JSON inside the staging bundle."""
    payload = {
        "archive_sha256": manifest.archive_sha256,
        "dirs": sorted(manifest.dirs),
        "files": {
            rel: {"sha256": rec.sha256, "executable": rec.executable}
            for rel, rec in sorted(manifest.files.items())
        },
        "symlinks": dict(sorted(manifest.symlinks.items())),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _parse_manifest_files(raw_files: object) -> dict[str, _FileRecord] | None:
    """Parse and validate the `files` mapping inside an archive manifest."""
    if not isinstance(raw_files, dict):
        return None
    parsed: dict[str, _FileRecord] = {}
    for rel, meta in raw_files.items():
        if not isinstance(rel, str) or not isinstance(meta, dict):
            return None
        digest = meta.get("sha256")
        executable = meta.get("executable")
        if not isinstance(digest, str) or not isinstance(executable, bool):
            return None
        parsed[rel] = _FileRecord(sha256=digest, executable=executable)
    return parsed


def _load_manifest(manifest_path: Path, expected_sha256: str) -> _ArchiveManifest | None:
    """Load and structurally validate a cached bundle's manifest without following symlinks."""
    opened = _open_regular_nofollow(manifest_path)
    if opened is None:
        return None
    fd, _st = opened
    try:
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as fh:
            raw: object = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    finally:
        os.close(fd)

    if not isinstance(raw, dict) or raw.get("archive_sha256") != expected_sha256:
        return None
    raw_dirs = raw.get("dirs")
    raw_symlinks = raw.get("symlinks")
    files = _parse_manifest_files(raw.get("files"))
    if (
        files is None
        or not isinstance(raw_dirs, list)
        or not all(isinstance(d, str) for d in raw_dirs)
        or not isinstance(raw_symlinks, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_symlinks.items())
    ):
        return None

    return _ArchiveManifest(
        archive_sha256=expected_sha256,
        dirs=frozenset(raw_dirs),
        files=files,
        symlinks=dict(raw_symlinks),
    )


def _scan_tree_nofollow(
    tree_dir: Path,
) -> tuple[set[str], set[str], dict[str, str]] | None:
    """Walk `tree_dir` without following symlinks, returning `(dirs, files, symlinks)`."""
    dirs: set[str] = set()
    files: set[str] = set()
    symlinks: dict[str, str] = {}
    pending = [tree_dir]

    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            return None
        for entry in entries:
            entry_path = Path(entry.path)
            rel = entry_path.relative_to(tree_dir).as_posix()
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                symlinks[rel] = str(entry_path.readlink())
            elif stat.S_ISDIR(st.st_mode):
                dirs.add(rel)
                pending.append(entry_path)
            elif stat.S_ISREG(st.st_mode):
                files.add(rel)
            else:
                return None
    return dirs, files, symlinks


def _verify_manifest_files(
    tree_dir: Path,
    files: Mapping[str, _FileRecord],
    *,
    repair_modes: bool,
) -> bool:
    """Verify every manifest regular file's SHA-256 and executable bit without following links."""
    for rel, rec in files.items():
        opened = _open_regular_nofollow(tree_dir / rel)
        if opened is None:
            return False
        fd, st = opened
        try:
            if _hash_fd(fd) != rec.sha256:
                return False
            if rec.executable and not (st.st_mode & stat.S_IXUSR):
                if repair_modes:
                    os.fchmod(fd, EXECUTABLE_MODE)
                else:
                    return False
        finally:
            os.close(fd)
    return True


def _verify_manifest_symlinks_and_entrypoint(
    pin: ArtifactPin,
    manifest: _ArchiveManifest,
) -> bool:
    """Verify all manifest symlinks remain inside the tree and `pin.entrypoint` is valid."""
    try:
        symlink_paths = {PurePosixPath(k): v for k, v in manifest.symlinks.items()}
        for sym_rel, sym_target in symlink_paths.items():
            _validate_symlink_lexical(sym_rel, sym_target)
            _resolve_symlink_in_tree(sym_rel, symlink_paths)
        _validate_archive_entrypoint(pin, manifest.files, manifest.symlinks)
    except ArchiveError:
        return False
    return True


def _verify_archive_bundle(
    bundle_dir: Path,
    pin: ArtifactPin,
    *,
    repair_modes: bool,
) -> bool:
    """Return True if `bundle_dir` is a valid, uncorrupted archive bundle matching `pin`."""
    tree_dir = bundle_dir / "tree"
    if not _is_real_dir(bundle_dir) or not _is_real_dir(tree_dir):
        return False

    manifest = _load_manifest(bundle_dir / _MANIFEST_FILENAME, pin.sha256)
    scanned = _scan_tree_nofollow(tree_dir) if manifest is not None else None
    if manifest is None or scanned is None:
        return False

    obs_dirs, obs_files, obs_symlinks = scanned
    structure_ok = (
        obs_dirs == manifest.dirs
        and obs_files == set(manifest.files)
        and obs_symlinks == dict(manifest.symlinks)
    )
    return (
        structure_ok
        and _verify_manifest_symlinks_and_entrypoint(pin, manifest)
        and _verify_manifest_files(tree_dir, manifest.files, repair_modes=repair_modes)
    )


class ToolCache:
    """Content- and version-addressed per-user cache for downloaded tool binaries and archives."""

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

    def _artifact_root(self, pin: ArtifactPin) -> Path:
        """Return `<cache_dir>/tools/<tool>/<version>/<platform>/<sha256>`."""
        platform_segment = "any" if pin.platform is None else pin.platform.value
        return self._cache_dir / "tools" / pin.name / pin.version / platform_segment / pin.sha256

    def binary_path(self, pin: ArtifactPin) -> Path:
        """Return the deterministic cache path for a pinned standalone executable."""
        return self._artifact_root(pin) / pin.name

    def archive_bundle_dir(self, pin: ArtifactPin) -> Path:
        """Return the deterministic cache bundle directory for a pinned extracted archive."""
        return self._artifact_root(pin) / "bundle"

    def archive_dir(self, pin: ArtifactPin) -> Path:
        """Return the deterministic extracted tree directory for a pinned archive."""
        return self.archive_bundle_dir(pin) / "tree"

    def inspect_binary(self, pin: ArtifactPin) -> CacheState:
        """Report whether standalone binary `pin` is missing, valid, or corrupt in the cache."""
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

    def inspect_archive(self, pin: ArtifactPin) -> CacheState:
        """Report whether archive bundle `pin` is missing, valid, or corrupt in the cache."""
        bundle_dir = self.archive_bundle_dir(pin)
        try:
            os.lstat(bundle_dir)
        except FileNotFoundError:
            return CacheState.MISSING
        if _verify_archive_bundle(bundle_dir, pin, repair_modes=False):
            return CacheState.VALID
        return CacheState.CORRUPT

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

    def ensure_archive(self, pin: ArtifactPin) -> Path:
        """Return the verified extracted tree for archive `pin`, downloading if needed."""
        bundle_dir = self.archive_bundle_dir(pin)
        tree_dir = self.archive_dir(pin)
        if _verify_archive_bundle(bundle_dir, pin, repair_modes=True):
            return tree_dir

        _remove_corrupt_entry(bundle_dir)

        staging_dir = self._cache_dir / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True, mode=STAGING_DIR_MODE)
        fd, raw_archive = tempfile.mkstemp(
            prefix=f"{pin.name}-",
            suffix=".part",
            dir=staging_dir,
        )
        os.close(fd)
        archive_part = Path(raw_archive)
        staging_bundle: Path | None = None

        try:
            self._downloader.download(pin.url, archive_part)
            _verify_digest(archive_part, pin)

            staging_bundle = Path(
                tempfile.mkdtemp(prefix=f"{pin.name}-", suffix=".bundle", dir=staging_dir)
            )
            staging_tree = staging_bundle / "tree"
            staging_tree.mkdir(mode=DIRECTORY_MODE)

            manifest = _extract_archive_safely(archive_part, staging_tree, pin)
            archive_part.unlink(missing_ok=True)
            _write_manifest(staging_bundle / _MANIFEST_FILENAME, manifest)
            staging_bundle.chmod(DIRECTORY_MODE)

            bundle_dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                staging_bundle.rename(bundle_dir)
                staging_bundle = None
            except OSError:
                if _verify_archive_bundle(bundle_dir, pin, repair_modes=True):
                    return tree_dir
                raise
        except DownloadError:
            archive_part.unlink(missing_ok=True)
            if _verify_archive_bundle(bundle_dir, pin, repair_modes=True):
                return tree_dir
            raise
        finally:
            archive_part.unlink(missing_ok=True)
            if staging_bundle is not None and staging_bundle.exists():
                shutil.rmtree(staging_bundle)

        return tree_dir
