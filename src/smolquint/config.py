# Copyright 2026 Steven Cutting
"""Project configuration (`smolquint.toml`) initialization and validation (decision 0012)."""

import contextlib
import tomllib
from dataclasses import dataclass
from pathlib import Path

from smolquint.errors import ConfigError, ConfigExistsError

CONFIG_FILENAME = "smolquint.toml"
SCHEMA_VERSION = 1
STARTER_SPEC_RELPATH = Path("specs/counter.qnt")

ALLOWED_TOP_LEVEL_KEYS = frozenset({"schema_version", "specs", "tests"})
ALLOWED_TEST_KEYS = frozenset({"spec", "main", "match", "name", "max_samples"})

STARTER_CONFIG_TEMPLATE = (
    f"schema_version = {SCHEMA_VERSION}\n"
    f'specs = ["{STARTER_SPEC_RELPATH.as_posix()}"]\n'
    "\n"
    "[[tests]]\n"
    f'spec = "{STARTER_SPEC_RELPATH.as_posix()}"\n'
)

STARTER_SPEC_TEMPLATE = (
    "module counter {\n"
    "  var count: int\n"
    "\n"
    "  action init = {\n"
    "    count' = 0\n"
    "  }\n"
    "\n"
    "  action step = {\n"
    "    count' = count + 1\n"
    "  }\n"
    "\n"
    "  val non_negative = count >= 0\n"
    "\n"
    "  run incrementTest = init.then(step).expect(count == 1)\n"
    "}\n"
)


@dataclass(frozen=True)
class SpecTestTarget:
    """One configured `quint test` target from `[[tests]]` in `smolquint.toml`."""

    spec: Path
    main: str | None = None
    match: str | None = None
    name: str | None = None
    max_samples: int | None = None

    @property
    def label(self) -> str:
        """Return a human-readable label identifying this test target in reports."""
        if self.name is not None:
            return self.name
        parts: list[str] = []
        if self.main is not None:
            parts.append(f"main={self.main}")
        if self.match is not None:
            parts.append(f"match={self.match}")
        if parts:
            return f"{self.spec.as_posix()} ({', '.join(parts)})"
        return self.spec.as_posix()


@dataclass(frozen=True)
class ProjectConfig:
    """Validated project configuration loaded from `smolquint.toml`."""

    root: Path
    config_path: Path
    schema_version: int
    specs: tuple[Path, ...]
    tests: tuple[SpecTestTarget, ...] = ()


@dataclass(frozen=True)
class InitResult:
    """Paths written by `smolquint init`."""

    config_path: Path
    spec_path: Path


def find_project_root(start_dir: Path) -> Path | None:
    """Walk upward from `start_dir` for `smolquint.toml`, returning None when none is found."""
    resolved = start_dir.resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / CONFIG_FILENAME).is_file():
            return candidate
    return None


def _path_occupied(path: Path) -> bool:
    """Return True if `path` exists or is a symlink (even a dangling one)."""
    return path.exists() or path.is_symlink()


def _ensure_contained(path: Path, *, project_root: Path, label: str) -> None:
    """Ensure `path` resolves inside `project_root`, raising ConfigError otherwise."""
    try:
        resolved = path.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        msg = f"Invalid path {label!r} in {project_root}: {exc}"
        raise ConfigError(msg) from exc
    if not resolved.is_relative_to(project_root):
        msg = f"Path {label!r} escapes the project directory {project_root}."
        raise ConfigError(msg)


def _write_exclusive(path: Path, content: str, created: list[Path]) -> None:
    """Create `path` exclusively (`mode='x'`), recording it in `created` on creation."""
    try:
        with path.open("x", encoding="utf-8") as fh:
            created.append(path)
            fh.write(content)
    except FileExistsError as exc:
        msg = f"{path.name} already exists at {path}; refusing to overwrite."
        raise ConfigExistsError(msg) from exc
    except OSError as exc:
        msg = f"Failed to write {path}: {exc}"
        raise ConfigError(msg) from exc


def _rollback_created(created_files: list[Path], created_dir: Path | None) -> None:
    """Remove only files and directories created during a failed `init_project` call."""
    for created_file in reversed(created_files):
        created_file.unlink(missing_ok=True)
    if created_dir is not None:
        with contextlib.suppress(OSError):
            created_dir.rmdir()


def init_project(project_dir: Path) -> InitResult:
    """Write `smolquint.toml` and a starter spec exclusively without overwriting existing files."""
    if not project_dir.is_dir():
        msg = f"Project directory does not exist: {project_dir}"
        raise ConfigError(msg)

    root = project_dir.resolve()
    config_path = root / CONFIG_FILENAME
    spec_path = root / STARTER_SPEC_RELPATH

    _ensure_contained(config_path, project_root=root, label=CONFIG_FILENAME)
    _ensure_contained(
        spec_path.parent,
        project_root=root,
        label=STARTER_SPEC_RELPATH.parent.as_posix(),
    )
    _ensure_contained(spec_path, project_root=root, label=STARTER_SPEC_RELPATH.as_posix())

    if _path_occupied(config_path):
        msg = f"{CONFIG_FILENAME} already exists at {config_path}; refusing to overwrite."
        raise ConfigExistsError(msg)

    spec_dir = spec_path.parent
    created_files: list[Path] = []
    created_dir: Path | None = None

    try:
        try:
            spec_dir.mkdir(parents=True, exist_ok=False)
            created_dir = spec_dir
        except FileExistsError:
            if not spec_dir.is_dir():
                msg = f"Cannot create starter spec directory: {spec_dir} is not a directory."
                raise ConfigError(msg) from None
            _ensure_contained(
                spec_dir,
                project_root=root,
                label=STARTER_SPEC_RELPATH.parent.as_posix(),
            )

        _write_exclusive(spec_path, STARTER_SPEC_TEMPLATE, created_files)
        _write_exclusive(config_path, STARTER_CONFIG_TEMPLATE, created_files)
    except BaseException:
        _rollback_created(created_files, created_dir)
        raise

    return InitResult(config_path=config_path, spec_path=spec_path)


def _validate_schema_version(raw: object, config_path: Path) -> int:
    """Validate optional `schema_version`, rejecting booleans and unsupported integers."""
    if raw is None:
        return SCHEMA_VERSION
    if isinstance(raw, bool) or not isinstance(raw, int) or raw != SCHEMA_VERSION:
        msg = (
            f"Unsupported schema_version {raw!r} in {config_path}: "
            f"expected integer {SCHEMA_VERSION}."
        )
        raise ConfigError(msg)
    return raw


def _validate_spec_entry(
    entry: object,
    *,
    project_root: Path,
    config_path: Path,
) -> tuple[Path, Path]:
    """Validate one spec path string and return `(relative_path, resolved_path)`."""
    if not isinstance(entry, str) or not entry.strip():
        msg = f"Every entry in `specs` in {config_path} must be a non-empty string."
        raise ConfigError(msg)
    if "\x00" in entry:
        msg = f"Spec path {entry!r} in {config_path} contains a NUL character."
        raise ConfigError(msg)
    rel = Path(entry)
    if rel.is_absolute():
        msg = f"Spec path {entry!r} in {config_path} must be relative to the project root."
        raise ConfigError(msg)
    try:
        resolved = (project_root / rel).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        msg = f"Invalid spec path {entry!r} in {config_path}: {exc}"
        raise ConfigError(msg) from exc
    if not resolved.is_relative_to(project_root):
        msg = f"Spec path {entry!r} in {config_path} escapes the project directory."
        raise ConfigError(msg)
    return rel, resolved


def _validate_specs(raw: object, *, project_root: Path, config_path: Path) -> tuple[Path, ...]:
    """Validate the configured `specs` list and ensure paths stay inside the project root."""
    if raw is None:
        msg = f"No specs configured in {config_path}: add a non-empty `specs = [...]` list."
        raise ConfigError(msg)
    if not isinstance(raw, list):
        msg = f"`specs` in {config_path} must be a list of relative file paths."
        raise ConfigError(msg)
    if not raw:
        msg = f"No specs configured in {config_path}: `specs` list is empty."
        raise ConfigError(msg)

    parsed: list[Path] = []
    seen_resolved: set[Path] = set()
    for entry in raw:
        rel, resolved = _validate_spec_entry(
            entry,
            project_root=project_root,
            config_path=config_path,
        )
        if resolved in seen_resolved:
            msg = f"Duplicate spec path {entry!r} in {config_path}."
            raise ConfigError(msg)
        seen_resolved.add(resolved)
        parsed.append(rel)

    return tuple(parsed)


def _validate_optional_str(
    raw: object,
    *,
    field_name: str,
    config_path: Path,
) -> str | None:
    """Validate an optional non-empty string field without NUL characters."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        msg = f"`tests.{field_name}` in {config_path} must be a non-empty string."
        raise ConfigError(msg)
    if "\x00" in raw:
        msg = f"`tests.{field_name}` in {config_path} contains a NUL character."
        raise ConfigError(msg)
    return raw


def _validate_optional_positive_int(
    raw: object,
    *,
    field_name: str,
    config_path: Path,
) -> int | None:
    """Validate an optional positive integer field (rejecting booleans and <= 0)."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        msg = f"`tests.{field_name}` in {config_path} must be a positive integer."
        raise ConfigError(msg)
    return raw


def _validate_tests(
    raw: object,
    *,
    project_root: Path,
    config_path: Path,
) -> tuple[SpecTestTarget, ...]:
    """Validate optional `[[tests]]` targets declared in `smolquint.toml`."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        msg = f"`tests` in {config_path} must be a list of `[[tests]]` tables."
        raise ConfigError(msg)

    targets: list[SpecTestTarget] = []
    seen_keys: set[tuple[Path, str | None, str | None]] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            msg = f"Every entry in `tests` in {config_path} must be a `[[tests]]` table."
            raise ConfigError(msg)
        unknown_keys = sorted(set(entry) - ALLOWED_TEST_KEYS)
        if unknown_keys:
            joined = ", ".join(unknown_keys)
            msg = f"Unknown key(s) in `[[tests]]` in {config_path}: {joined}."
            raise ConfigError(msg)
        if "spec" not in entry:
            msg = f"Every `[[tests]]` entry in {config_path} must declare a `spec` path."
            raise ConfigError(msg)

        rel, resolved = _validate_spec_entry(
            entry["spec"],
            project_root=project_root,
            config_path=config_path,
        )
        main = _validate_optional_str(
            entry.get("main"),
            field_name="main",
            config_path=config_path,
        )
        match = _validate_optional_str(
            entry.get("match"),
            field_name="match",
            config_path=config_path,
        )
        name = _validate_optional_str(
            entry.get("name"),
            field_name="name",
            config_path=config_path,
        )
        max_samples = _validate_optional_positive_int(
            entry.get("max_samples"),
            field_name="max_samples",
            config_path=config_path,
        )

        dedup_key = (resolved, main, match)
        if dedup_key in seen_keys:
            msg = f"Duplicate `[[tests]]` target for spec {rel.as_posix()!r} in {config_path}."
            raise ConfigError(msg)
        seen_keys.add(dedup_key)
        targets.append(
            SpecTestTarget(
                spec=rel,
                main=main,
                match=match,
                name=name,
                max_samples=max_samples,
            )
        )

    return tuple(targets)


def load_config(project_dir: Path) -> ProjectConfig:
    """Load and validate `smolquint.toml` from `project_dir`."""
    root = project_dir.resolve()
    config_path = root / CONFIG_FILENAME
    if not config_path.is_file():
        msg = f"Configuration file not found: {config_path}. Run `smolquint init` to create one."
        raise ConfigError(msg)

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        msg = f"Invalid UTF-8 in {config_path}: {exc}"
        raise ConfigError(msg) from exc
    except OSError as exc:
        msg = f"Unable to read {config_path}: {exc}"
        raise ConfigError(msg) from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        msg = f"Invalid TOML in {config_path}: {exc}"
        raise ConfigError(msg) from exc

    unknown_keys = sorted(set(data) - ALLOWED_TOP_LEVEL_KEYS)
    if unknown_keys:
        joined = ", ".join(unknown_keys)
        msg = f"Unknown top-level key(s) in {config_path}: {joined}."
        raise ConfigError(msg)

    schema_version = _validate_schema_version(data.get("schema_version"), config_path)
    specs = _validate_specs(data.get("specs"), project_root=root, config_path=config_path)
    tests = _validate_tests(data.get("tests"), project_root=root, config_path=config_path)
    return ProjectConfig(
        root=root,
        config_path=config_path,
        schema_version=schema_version,
        specs=specs,
        tests=tests,
    )
