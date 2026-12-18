# Copyright 2026 Steven Cutting
"""Project configuration (`smolquint.toml`) init and validation (decisions 0012, 0019)."""

import contextlib
import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from smolquint.errors import ConfigError, ConfigExistsError

CONFIG_FILENAME = "smolquint.toml"
SCHEMA_VERSION = 1
STARTER_SPEC_RELPATH = Path("specs/counter.qnt")
DEFAULT_VERIFY_TIMEOUT_SECONDS = 300.0
DEFAULT_VERIFY_PASS_SHARDS = 1

ALLOWED_TOP_LEVEL_KEYS = frozenset({"schema_version", "specs", "tests", "verify"})
ALLOWED_TEST_KEYS = frozenset({"spec", "main", "match", "name", "max_samples"})
ALLOWED_VERIFY_KEYS = frozenset({"instances", "mutants", "timeout_seconds"})
ALLOWED_VERIFY_INSTANCE_KEYS = frozenset(
    {
        "name",
        "spec",
        "main",
        "init",
        "step",
        "max_steps",
        "invariants",
        "canary",
        "witnesses",
        "timeout_seconds",
        "pass_shards",
    }
)
REQUIRED_VERIFY_INSTANCE_KEYS = ALLOWED_VERIFY_INSTANCE_KEYS - {
    "witnesses",
    "timeout_seconds",
    "pass_shards",
}
ALLOWED_VERIFY_MUTANT_KEYS = frozenset({"name", "instance", "patch", "timeout_seconds"})

_INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_QUINT_IDENTIFIER_PART_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_QUINT_RESERVED_WORDS = frozenset(
    {
        "true",
        "false",
        "module",
        "import",
        "export",
        "from",
        "as",
        "const",
        "var",
        "val",
        "def",
        "pure",
        "action",
        "temporal",
        "run",
        "type",
        "assume",
        "nondet",
        "if",
        "else",
        "match",
        "all",
        "any",
        "and",
        "or",
        "iff",
        "implies",
        "not",
        "in",
        "int",
        "str",
        "bool",
        "Int",
        "Nat",
        "Bool",
    }
)

STARTER_CONFIG_TEMPLATE = (
    f"schema_version = {SCHEMA_VERSION}\n"
    f'specs = ["{STARTER_SPEC_RELPATH.as_posix()}"]\n'
    "\n"
    "[[tests]]\n"
    f'spec = "{STARTER_SPEC_RELPATH.as_posix()}"\n'
    "\n"
    "[[verify.instances]]\n"
    'name = "counter_non_negative"\n'
    f'spec = "{STARTER_SPEC_RELPATH.as_posix()}"\n'
    'main = "counter"\n'
    'init = "init"\n'
    'step = "step"\n'
    "max_steps = 5\n"
    'invariants = ["non_negative"]\n'
    'canary = "canary_counter_moves"\n'
    'witnesses = ["reached_three"]\n'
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
    "  val canary_counter_moves = count < 1\n"
    "  val reached_three = count == 3\n"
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
class VerifyInstanceConfig:
    """One explicitly configured Apalache verification instance from `smolquint.toml`."""

    name: str
    spec: Path
    main: str
    init: str
    step: str
    max_steps: int
    invariants: tuple[str, ...]
    canary: str
    witnesses: tuple[str, ...] = ()
    timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS
    pass_shards: int = DEFAULT_VERIFY_PASS_SHARDS


@dataclass(frozen=True)
class VerifyMutantConfig:
    """One explicitly configured mutant check from `[[verify.mutants]]` in `smolquint.toml`."""

    name: str
    instance: str
    patch: Path
    timeout_seconds: float


@dataclass(frozen=True)
class VerifyConfig:
    """Validated `[verify]` configuration from `smolquint.toml`."""

    instances: tuple[VerifyInstanceConfig, ...] = ()
    mutants: tuple[VerifyMutantConfig, ...] = ()
    timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS


@dataclass(frozen=True)
class ProjectConfig:
    """Validated project configuration loaded from `smolquint.toml`."""

    root: Path
    config_path: Path
    schema_version: int
    specs: tuple[Path, ...]
    tests: tuple[SpecTestTarget, ...] = ()
    verify: VerifyConfig = VerifyConfig()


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


def _validate_timeout(raw: object, *, default: float, location: str) -> float:
    """Validate an optional positive finite timeout in seconds."""
    if raw is None:
        return default
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw <= 0
    ):
        msg = f"`timeout_seconds` in {location} must be a positive finite number, got {raw!r}."
        raise ConfigError(msg)
    return float(raw)


def is_valid_quint_identifier(value: str) -> bool:
    """Return True if `value` is a valid simple or `::`-qualified Quint identifier."""
    segments = value.split("::")
    return all(
        _QUINT_IDENTIFIER_PART_RE.fullmatch(seg) is not None
        and seg != "_"
        and seg not in _QUINT_RESERVED_WORDS
        for seg in segments
    )


def _validate_quint_symbol(
    raw: object,
    *,
    field_name: str,
    location: str,
) -> str:
    """Validate a required Quint module, action, or invariant identifier (qualified allowed)."""
    if not isinstance(raw, str) or not is_valid_quint_identifier(raw):
        msg = (
            f"`{field_name}` in {location} must be a valid Quint identifier "
            f"(qualified `::` names allowed; literals and expressions are not), got {raw!r}."
        )
        raise ConfigError(msg)
    return raw


def _validate_max_steps(raw: object, *, location: str) -> int:
    """Validate required non-negative integer `max_steps` (rejecting booleans)."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        msg = f"`max_steps` in {location} must be a non-negative integer, got {raw!r}."
        raise ConfigError(msg)
    return raw


def _validate_invariants(raw: object, *, location: str) -> tuple[str, ...]:
    """Validate a required non-empty list of distinct Quint invariant identifiers."""
    if not isinstance(raw, list) or not raw:
        msg = f"`invariants` in {location} must be a non-empty list of invariant names."
        raise ConfigError(msg)

    parsed: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        symbol = _validate_quint_symbol(
            entry,
            field_name="invariants",
            location=location,
        )
        if symbol in seen:
            msg = f"Duplicate invariant {symbol!r} in {location}."
            raise ConfigError(msg)
        seen.add(symbol)
        parsed.append(symbol)
    return tuple(parsed)


def _validate_witnesses(raw: object, *, location: str) -> tuple[str, ...]:
    """Validate an optional list of distinct Quint witness observation identifiers."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        msg = f"`witnesses` in {location} must be a list of witness observation names."
        raise ConfigError(msg)

    parsed: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        symbol = _validate_quint_symbol(
            entry,
            field_name="witnesses",
            location=location,
        )
        if symbol in seen:
            msg = f"Duplicate witness {symbol!r} in {location}."
            raise ConfigError(msg)
        seen.add(symbol)
        parsed.append(symbol)
    return tuple(parsed)


def _validate_pass_shards(raw: object, *, invariant_count: int, location: str) -> int:
    """Validate optional `pass_shards` (default 1, integer in `1..invariant_count`)."""
    if raw is None:
        return DEFAULT_VERIFY_PASS_SHARDS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        msg = f"`pass_shards` in {location} must be a positive integer, got {raw!r}."
        raise ConfigError(msg)
    if raw > invariant_count:
        msg = (
            f"`pass_shards` ({raw}) in {location} exceeds the number of configured "
            f"invariants ({invariant_count})."
        )
        raise ConfigError(msg)
    return raw


def _validate_verify_instance(
    raw: object,
    *,
    index: int,
    default_timeout: float,
    project_root: Path,
    config_path: Path,
) -> VerifyInstanceConfig:
    """Validate one `[[verify.instances]]` table."""
    location = f"`verify.instances[{index}]` in {config_path}"
    if not isinstance(raw, dict):
        msg = f"{location} must be a TOML table."
        raise ConfigError(msg)

    unknown = sorted(set(raw) - ALLOWED_VERIFY_INSTANCE_KEYS)
    if unknown:
        joined = ", ".join(unknown)
        msg = f"Unknown key(s) in {location}: {joined}."
        raise ConfigError(msg)

    missing = sorted(REQUIRED_VERIFY_INSTANCE_KEYS - set(raw))
    if missing:
        joined = ", ".join(missing)
        msg = f"Missing required key(s) in {location}: {joined}."
        raise ConfigError(msg)

    raw_name = raw.get("name")
    if not isinstance(raw_name, str) or not _INSTANCE_NAME_RE.fullmatch(raw_name):
        msg = f"`name` in {location} must match {_INSTANCE_NAME_RE.pattern!r}, got {raw_name!r}."
        raise ConfigError(msg)

    spec_rel, _resolved = _validate_spec_entry(
        raw.get("spec"),
        project_root=project_root,
        config_path=config_path,
    )
    main = _validate_quint_symbol(raw.get("main"), field_name="main", location=location)
    init = _validate_quint_symbol(raw.get("init"), field_name="init", location=location)
    step = _validate_quint_symbol(raw.get("step"), field_name="step", location=location)
    max_steps = _validate_max_steps(raw.get("max_steps"), location=location)
    invariants = _validate_invariants(raw.get("invariants"), location=location)
    canary = _validate_quint_symbol(raw.get("canary"), field_name="canary", location=location)
    if canary in invariants:
        msg = f"`canary` {canary!r} in {location} must not also appear in `invariants`."
        raise ConfigError(msg)
    witnesses = _validate_witnesses(raw.get("witnesses"), location=location)
    timeout = _validate_timeout(
        raw.get("timeout_seconds"),
        default=default_timeout,
        location=location,
    )
    pass_shards = _validate_pass_shards(
        raw.get("pass_shards"),
        invariant_count=len(invariants),
        location=location,
    )
    return VerifyInstanceConfig(
        name=raw_name,
        spec=spec_rel,
        main=main,
        init=init,
        step=step,
        max_steps=max_steps,
        invariants=invariants,
        canary=canary,
        witnesses=witnesses,
        timeout_seconds=timeout,
        pass_shards=pass_shards,
    )


def _validate_mutant_patch_path(
    entry: object,
    *,
    location: str,
    project_root: Path,
) -> tuple[Path, Path]:
    """Validate one mutant `patch` path string and return `(relative_path, resolved_path)`."""
    if not isinstance(entry, str) or not entry.strip():
        msg = f"`patch` in {location} must be a non-empty relative path string."
        raise ConfigError(msg)
    if "\x00" in entry:
        msg = f"Mutant patch path {entry!r} in {location} contains a NUL character."
        raise ConfigError(msg)
    rel = Path(entry)
    if rel.is_absolute():
        msg = f"Mutant patch path {entry!r} in {location} must be relative to the project root."
        raise ConfigError(msg)
    try:
        resolved = (project_root / rel).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        msg = f"Invalid mutant patch path {entry!r} in {location}: {exc}"
        raise ConfigError(msg) from exc
    if not resolved.is_relative_to(project_root):
        msg = f"Mutant patch path {entry!r} in {location} escapes the project directory."
        raise ConfigError(msg)
    return rel, resolved


def _validate_verify_mutant(
    entry: object,
    *,
    index: int,
    instances_by_name: dict[str, VerifyInstanceConfig],
    project_root: Path,
    config_path: Path,
) -> tuple[VerifyMutantConfig, Path]:
    """Validate one `[[verify.mutants]]` table and return `(config, resolved_patch_path)`."""
    location = f"`verify.mutants[{index}]` in {config_path}"
    if not isinstance(entry, dict):
        msg = f"{location} must be a TOML table."
        raise ConfigError(msg)

    unknown = sorted(set(entry) - ALLOWED_VERIFY_MUTANT_KEYS)
    if unknown:
        joined = ", ".join(unknown)
        msg = f"Unknown key(s) in {location}: {joined}."
        raise ConfigError(msg)

    raw_instance = entry.get("instance")
    if not isinstance(raw_instance, str) or not raw_instance.strip():
        msg = f"`instance` in {location} must be a non-empty verify instance name."
        raise ConfigError(msg)
    target_instance = instances_by_name.get(raw_instance)
    if target_instance is None:
        msg = f"{location} references unknown verify instance {raw_instance!r}."
        raise ConfigError(msg)

    patch_rel, patch_resolved = _validate_mutant_patch_path(
        entry.get("patch"),
        location=location,
        project_root=project_root,
    )

    raw_name = entry.get("name")
    if raw_name is None:
        mutant_name = patch_rel.as_posix()
    elif isinstance(raw_name, str) and _INSTANCE_NAME_RE.fullmatch(raw_name):
        mutant_name = raw_name
    else:
        msg = f"`name` in {location} must match {_INSTANCE_NAME_RE.pattern!r}, got {raw_name!r}."
        raise ConfigError(msg)

    timeout = _validate_timeout(
        entry.get("timeout_seconds"),
        default=target_instance.timeout_seconds,
        location=location,
    )
    return (
        VerifyMutantConfig(
            name=mutant_name,
            instance=target_instance.name,
            patch=patch_rel,
            timeout_seconds=timeout,
        ),
        patch_resolved,
    )


def _validate_verify_mutants(
    raw: object,
    *,
    instances_by_name: dict[str, VerifyInstanceConfig],
    project_root: Path,
    config_path: Path,
) -> tuple[VerifyMutantConfig, ...]:
    """Validate optional `[[verify.mutants]]` tables referencing declared verify instances."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        msg = f"`verify.mutants` in {config_path} must be a list of tables."
        raise ConfigError(msg)

    parsed: list[VerifyMutantConfig] = []
    seen_patches: set[tuple[str, Path]] = set()
    seen_names: set[tuple[str, str]] = set()
    for idx, entry in enumerate(raw):
        mutant, patch_resolved = _validate_verify_mutant(
            entry,
            index=idx,
            instances_by_name=instances_by_name,
            project_root=project_root,
            config_path=config_path,
        )
        patch_key = (mutant.instance, patch_resolved)
        if patch_key in seen_patches:
            msg = (
                f"Duplicate mutant patch {mutant.patch.as_posix()!r} for instance "
                f"{mutant.instance!r} in {config_path}."
            )
            raise ConfigError(msg)
        seen_patches.add(patch_key)

        name_key = (mutant.instance, mutant.name)
        if name_key in seen_names:
            msg = (
                f"Duplicate mutant name {mutant.name!r} for instance "
                f"{mutant.instance!r} in {config_path}."
            )
            raise ConfigError(msg)
        seen_names.add(name_key)
        parsed.append(mutant)

    return tuple(parsed)


def _validate_verify(
    raw: object,
    *,
    project_root: Path,
    config_path: Path,
) -> VerifyConfig:
    """Validate the optional `[verify]` section of `smolquint.toml`."""
    if raw is None:
        return VerifyConfig()

    location = f"`verify` in {config_path}"
    if not isinstance(raw, dict):
        msg = f"{location} must be a TOML table."
        raise ConfigError(msg)

    unknown = sorted(set(raw) - ALLOWED_VERIFY_KEYS)
    if unknown:
        joined = ", ".join(unknown)
        msg = f"Unknown key(s) in {location}: {joined}."
        raise ConfigError(msg)

    default_timeout = _validate_timeout(
        raw.get("timeout_seconds"),
        default=DEFAULT_VERIFY_TIMEOUT_SECONDS,
        location=location,
    )

    raw_instances = raw.get("instances")
    parsed: list[VerifyInstanceConfig] = []
    instances_by_name: dict[str, VerifyInstanceConfig] = {}
    if raw_instances is not None:
        if not isinstance(raw_instances, list):
            msg = f"`verify.instances` in {config_path} must be a list of tables."
            raise ConfigError(msg)
        if not raw_instances:
            msg = f"`verify.instances` in {config_path} must not be empty."
            raise ConfigError(msg)

        for idx, entry in enumerate(raw_instances):
            instance = _validate_verify_instance(
                entry,
                index=idx,
                default_timeout=default_timeout,
                project_root=project_root,
                config_path=config_path,
            )
            if instance.name in instances_by_name:
                msg = f"Duplicate verify instance name {instance.name!r} in {config_path}."
                raise ConfigError(msg)
            instances_by_name[instance.name] = instance
            parsed.append(instance)

    mutants = _validate_verify_mutants(
        raw.get("mutants"),
        instances_by_name=instances_by_name,
        project_root=project_root,
        config_path=config_path,
    )
    return VerifyConfig(
        instances=tuple(parsed),
        mutants=mutants,
        timeout_seconds=default_timeout,
    )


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
    verify = _validate_verify(data.get("verify"), project_root=root, config_path=config_path)
    return ProjectConfig(
        root=root,
        config_path=config_path,
        schema_version=schema_version,
        specs=specs,
        tests=tests,
        verify=verify,
    )
