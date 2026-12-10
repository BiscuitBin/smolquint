# Copyright 2026 Steven Cutting
"""Per-user tool cache keyed by tool, version, platform, and SHA-256 (decision 0013)."""

import hashlib
import json
import os
import platform as _platform
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path, PurePosixPath

from smolquint.download import Downloader
from smolquint.errors import (
    ArchiveError,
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


class CacheState(StrEnum):
    """Integrity state of a pinned binary or archive in the per-user cache."""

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


def _extract_tar_member(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    *,
    extract_root: Path,
    archive_name: str,
    extracted_files: dict[str, str],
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
        return

    if member.issym():
        link_target = member.linkname
        if not link_target or "\x00" in link_target or link_target.startswith("/"):
            msg = (
                f"Archive {archive_name} contains forbidden symlink target "
                f"{link_target!r} at {member.name!r}."
            )
            raise ArchiveError(msg)
        dest = _ensure_no_symlink_ancestors(extract_root, rel, archive_name=archive_name)
        resolved_root = extract_root.resolve()
        resolved_link = Path(os.path.normpath(str(dest.parent.resolve() / link_target)))
        if not resolved_link.is_relative_to(resolved_root):
            msg = (
                f"Archive {archive_name} contains escaping symlink "
                f"{member.name!r} -> {link_target!r}."
            )
            raise ArchiveError(msg)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(link_target)
        return

    if member.isfile():
        dest = _ensure_no_symlink_ancestors(extract_root, rel, archive_name=archive_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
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
        extracted_files[rel.as_posix()] = hasher.hexdigest()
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
    """Safely extract `archive_path` into `extract_root`, verifying required executables."""
    extracted_files: dict[str, str] = {}
    try:
        with tarfile.open(archive_path, mode="r:*") as tf:
            for member in tf.getmembers():
                _extract_tar_member(
                    tf,
                    member,
                    extract_root=extract_root,
                    archive_name=pin.filename,
                    extracted_files=extracted_files,
                )
    except ArchiveError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        msg = f"Failed to extract archive {pin.filename}: {exc}"
        raise ArchiveError(msg) from exc

    for req_rel in required_executables:
        rel_posix = req_rel.as_posix()
        req_path = extract_root / req_rel
        opened = _open_regular_nofollow(req_path)
        if opened is None or rel_posix not in extracted_files:
            msg = f"Archive {pin.filename} is missing required executable {rel_posix!r}."
            raise ArchiveError(msg)
        fd, st = opened
        os.close(fd)
        if not (st.st_mode & stat.S_IXUSR):
            msg = f"Archive {pin.filename} entry {rel_posix!r} is not executable."
            raise ArchiveError(msg)

    manifest = {"archive_sha256": pin.sha256, "files": extracted_files}
    (extract_root / ARCHIVE_MANIFEST_NAME).write_text(
        json.dumps(manifest, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _load_archive_manifest(
    target_dir: Path, expected_archive_sha256: str
) -> dict[str, str] | None:
    """Read and validate the extracted archive manifest, returning `files` map or None."""
    manifest_opened = _open_regular_nofollow(target_dir / ARCHIVE_MANIFEST_NAME)
    if manifest_opened is None:
        return None
    manifest_fd, _ = manifest_opened
    try:
        with os.fdopen(manifest_fd, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError, UnicodeDecodeError):
        return None

    if not isinstance(manifest, dict) or manifest.get("archive_sha256") != expected_archive_sha256:
        return None
    raw_files = manifest.get("files")
    if not isinstance(raw_files, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_files.items()
    ):
        return None
    return raw_files


def _verify_manifest_file(
    path: Path,
    *,
    expected_digest: str,
    require_executable: bool,
) -> bool:
    """Return True if `path` is a regular non-symlink matching digest and executable flag."""
    opened = _open_regular_nofollow(path)
    if opened is None:
        return False
    fd, file_st = opened
    try:
        digest_ok = _hash_fd(fd) == expected_digest
    finally:
        os.close(fd)
    return digest_ok and (not require_executable or bool(file_st.st_mode & stat.S_IXUSR))


def _use_valid_existing_archive(
    target_dir: Path,
    pin: ArtifactPin,
    required_executables: Sequence[Path],
) -> Path | None:
    """Return `target_dir` if it is a verified non-symlink extracted archive directory."""
    try:
        st = os.lstat(target_dir)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None

    files = _load_archive_manifest(target_dir, pin.sha256)
    required_set = {req.as_posix() for req in required_executables}
    if files is None or not required_set.issubset(files):
        return None

    valid = all(
        _verify_manifest_file(
            target_dir / rel_posix,
            expected_digest=expected_digest,
            require_executable=rel_posix in required_set,
        )
        for rel_posix, expected_digest in files.items()
    )
    return target_dir if valid else None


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
        tmp_link.unlink(missing_ok=True)
        raise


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
        if pin.kind is ArtifactKind.ARCHIVE:
            target = self.archive_dir(pin)
            try:
                os.lstat(target)
            except FileNotFoundError:
                return CacheState.MISSING
            if _use_valid_existing_archive(target, pin, pin.required_executables) is not None:
                return CacheState.VALID
            return CacheState.CORRUPT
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

    def ensure_archive(
        self,
        pin: ArtifactPin,
        *,
        required_executables: Sequence[Path] = (),
    ) -> Path:
        """Return a verified extracted archive directory for `pin`, downloading on miss."""
        target = self.archive_dir(pin)
        existing = _use_valid_existing_archive(target, pin, required_executables)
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
        staging_archive = Path(raw_staging)
        staging_extract = Path(tempfile.mkdtemp(prefix=f"{pin.name}-extract-", dir=staging_dir))

        try:
            self._downloader.download(pin.url, staging_archive)
            _verify_digest(staging_archive, pin)
            _extract_archive_safely(
                staging_archive,
                staging_extract,
                pin=pin,
                required_executables=required_executables,
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                staging_extract.rename(target)
            except OSError:
                concurrent = _use_valid_existing_archive(target, pin, required_executables)
                if concurrent is not None:
                    return concurrent
                raise
        except DownloadError:
            concurrent = _use_valid_existing_archive(target, pin, required_executables)
            if concurrent is not None:
                return concurrent
            raise
        finally:
            staging_archive.unlink(missing_ok=True)
            if staging_extract.exists():
                shutil.rmtree(staging_extract)

        return target

    def project_quint_home(self, project_root: Path) -> Path:
        """Return the isolated per-project `QUINT_HOME` directory inside the per-user cache."""
        norm_project = _normalize_dir(project_root)
        ensure_cache_outside_project(self._cache_dir, norm_project)
        project_key = hashlib.sha256(str(norm_project).encode("utf-8")).hexdigest()[
            :PROJECT_ID_HEX_LEN
        ]
        return self._cache_dir / "projects" / project_key / "quint-home"

    def ensure_project_quint_home(
        self,
        project_root: Path,
        *,
        evaluator_pin: ArtifactPin,
    ) -> Path:
        """Install the pinned Rust evaluator into the project's `QUINT_HOME` and return it."""
        quint_home = self.project_quint_home(project_root)
        evaluator_dir = self.ensure_archive(
            evaluator_pin,
            required_executables=(Path("quint_evaluator"),),
        )
        quint_home.mkdir(parents=True, exist_ok=True)
        link_path = quint_home / f"rust-evaluator-{evaluator_pin.version}"
        _atomic_symlink(evaluator_dir, link_path)
        return quint_home
