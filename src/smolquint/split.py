# Copyright 2026 Steven Cutting
"""Deterministic split-verify partitioning, JSON receipts, and offline join (decision 0023)."""

import contextlib
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import smolquint
from smolquint.config import (
    ProjectConfig,
    VerifyInstanceConfig,
    VerifyMutantConfig,
    load_config,
)
from smolquint.errors import ConfigError, MutantHeaderError, ReceiptError
from smolquint.mutants import (
    classify_mutant_outcome,
    discover_spec_files,
    mutant_check_id,
    parse_mutant_header,
)
from smolquint.pins import SHIPPED_PINS, ArtifactPin, PinSet, Platform
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    ParsedQuintVerify,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyReport,
    canary_check_id,
    classify_canary_outcome,
    classify_instance_outcome,
    classify_witness_outcome,
    instance_pass_shards,
    witness_check_id,
)

RECEIPT_FORMAT = "smolquint.verify.receipt"
RECEIPT_SCHEMA_VERSION = 2
_REMOVABLE_RECEIPT_SCHEMA_VERSIONS = frozenset({1, RECEIPT_SCHEMA_VERSION})
_PART_RE = re.compile(r"^(?P<index>[1-9][0-9]*)/(?P<total>[1-9][0-9]*)$")
_MAX_PART_DIGITS = 6
_MAX_PART_VALUE = 100_000
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_KIND_RANK: Mapping[VerifyCheckKind, int] = {
    VerifyCheckKind.INSTANCE: 0,
    VerifyCheckKind.CANARY: 1,
    VerifyCheckKind.WITNESS: 2,
    VerifyCheckKind.MUTANT: 3,
}

_RECEIPT_TOP_KEYS = frozenset(
    {
        "format",
        "schema_version",
        "smolquint_version",
        "part",
        "platform",
        "config_hash",
        "pin_set_hash",
        "pin_set",
        "outcome",
        "checks",
    }
)
_PART_KEYS = frozenset({"index", "total"})
_PIN_SET_KEYS = frozenset(
    {"quint_version", "evaluator_version", "jre_version", "apalache_version"}
)
_CHECK_KEYS = frozenset(
    {
        "check_id",
        "kind",
        "instance",
        "spec",
        "main",
        "outcome",
        "raw_status",
        "target",
        "invariants",
        "detail",
        "returncode",
        "port",
        "attempts",
        "has_trace",
        "witness_reached",
        "duration_seconds",
    }
)


@dataclass(frozen=True)
class VerifyPart:
    """One 1-based slice `index/total` for split verification (`1 <= index <= total`)."""

    index: int
    total: int

    @property
    def label(self) -> str:
        """Return the canonical `N/M` string label."""
        return f"{self.index}/{self.total}"


def parse_verify_part(raw: str) -> VerifyPart:
    """Parse and validate a `N/M` part specification (`1 <= N <= M`)."""
    match = _PART_RE.fullmatch(raw)
    if match is None:
        msg = f"Invalid `--part` value {raw!r}: expected `N/M` with positive integers (e.g. 1/4)."
        raise ValueError(msg)

    raw_index = match.group("index")
    raw_total = match.group("total")
    if len(raw_index) > _MAX_PART_DIGITS or len(raw_total) > _MAX_PART_DIGITS:
        msg = f"Invalid `--part` value {raw!r}: part numbers out of range (max {_MAX_PART_VALUE})."
        raise ValueError(msg)

    index = int(raw_index)
    total = int(raw_total)
    if total > _MAX_PART_VALUE or index > total:
        msg = f"Invalid `--part` value {raw!r}: part index must be between 1 and {total}."
        raise ValueError(msg)
    return VerifyPart(index=index, total=total)


@dataclass(frozen=True)
class PlannedVerifyCheck:
    """One deterministic verification check unit derived from `smolquint.toml`."""

    check_id: str
    kind: VerifyCheckKind
    instance: VerifyInstanceConfig
    target: str | None = None
    mutant: VerifyMutantConfig | None = None
    invariants: tuple[str, ...] = ()


@dataclass(frozen=True)
class PinSetSummary:
    """Human-readable tool version summary recorded inside a verify receipt."""

    quint_version: str
    evaluator_version: str
    jre_version: str
    apalache_version: str

    @classmethod
    def from_pin_set(cls, pins: PinSet) -> "PinSetSummary":
        """Build a summary from a `PinSet`."""
        return cls(
            quint_version=pins.quint_version,
            evaluator_version=pins.evaluator_version,
            jre_version=pins.jre_version,
            apalache_version=pins.apalache_version,
        )

    def to_dict(self) -> dict[str, str]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "quint_version": self.quint_version,
            "evaluator_version": self.evaluator_version,
            "jre_version": self.jre_version,
            "apalache_version": self.apalache_version,
        }


@dataclass(frozen=True)
class VerifyReceipt:
    """Versioned JSON receipt emitted by a split or full `smolquint verify` run."""

    schema_version: int
    smolquint_version: str
    part: VerifyPart
    platform: Platform
    config_hash: str
    pin_set_hash: str
    pin_set: PinSetSummary
    outcome: VerifyOutcome
    checks: tuple[VerifyCheckResult, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize this receipt to a deterministic JSON-compatible dictionary."""
        return {
            "format": RECEIPT_FORMAT,
            "schema_version": self.schema_version,
            "smolquint_version": self.smolquint_version,
            "part": {"index": self.part.index, "total": self.part.total},
            "platform": self.platform.value,
            "config_hash": self.config_hash,
            "pin_set_hash": self.pin_set_hash,
            "pin_set": self.pin_set.to_dict(),
            "outcome": self.outcome.value,
            "checks": [check.to_dict() for check in self.checks],
        }


@dataclass(frozen=True)
class VerifyJoinReport:
    """Aggregated outcome of `smolquint verify join` across a batch of receipts."""

    receipts: tuple[tuple[Path, VerifyReceipt], ...]
    checks: tuple[VerifyCheckResult, ...]
    issues: tuple[str, ...]
    expected_check_count: int
    config_hash: str
    pin_set_hash: str

    @property
    def held_count(self) -> int:
        """Return the number of joined checks that held."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.HELD)

    @property
    def violated_count(self) -> int:
        """Return the number of joined checks that were violated."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.VIOLATED)

    @property
    def tool_error_count(self) -> int:
        """Return the number of joined checks that hit a tool error."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.TOOL_ERROR)

    @property
    def skipped_count(self) -> int:
        """Return the number of joined checks that were skipped."""
        return sum(1 for item in self.checks if item.outcome is VerifyOutcome.SKIPPED)

    @property
    def outcome(self) -> VerifyOutcome:
        """Return overall join outcome: integrity/tool errors take precedence over violations."""
        if self.issues or self.tool_error_count > 0:
            return VerifyOutcome.TOOL_ERROR
        if self.violated_count > 0:
            return VerifyOutcome.VIOLATED
        return VerifyOutcome.HELD

    @property
    def exit_code(self) -> int:
        """Return the CLI exit code (0 held, 1 violated, 3 tool/join/receipt error)."""
        overall = self.outcome
        if overall is VerifyOutcome.HELD:
            return VERIFY_EXIT_OK
        if overall is VerifyOutcome.VIOLATED:
            return VERIFY_EXIT_VIOLATION
        return VERIFY_EXIT_TOOL_ERROR


def _canonical_sha256(payload: Mapping[str, object]) -> str:
    """Return the lowercase SHA-256 hex digest of a canonical JSON object."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_regular_file_bytes(
    path: Path,
    *,
    error_cls: type[ConfigError] | type[ReceiptError],
    label: str,
    follow_symlinks: bool = True,
) -> bytes:
    """Read raw bytes from a regular file non-blockingly so FIFOs and directories fail fast."""
    raw_str = str(path)
    if "\x00" in raw_str:
        msg = f"{label} path {raw_str!r} contains a NUL character."
        raise error_cls(msg)
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        msg = f"Unable to open {label.lower()} {path}: {exc}"
        raise error_cls(msg) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            msg = f"{label} path {path} is not a regular file."
            raise error_cls(msg)
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read()
    except OSError as exc:
        msg = f"Unable to read {label.lower()} {path}: {exc}"
        raise error_cls(msg) from exc
    finally:
        os.close(fd)


def _hash_contained_project_file(
    resolved_project: Path,
    rel_path: Path,
    *,
    label: str,
) -> tuple[str, str]:
    """Resolve one project-contained file and return `(normalized_relative_posix, sha256_hex)`."""
    try:
        resolved = (resolved_project / rel_path).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        msg = f"Invalid {label} path {rel_path.as_posix()!r}: {exc}"
        raise ConfigError(msg) from exc
    if not resolved.is_relative_to(resolved_project):
        msg = f"{label} path {rel_path.as_posix()!r} escapes project root."
        raise ConfigError(msg)
    data = _read_regular_file_bytes(resolved, error_cls=ConfigError, label=label)
    normalized_rel = Path(os.path.normpath(rel_path)).as_posix()
    return normalized_rel, hashlib.sha256(data).hexdigest()


def _collect_source_content_hashes(
    config: ProjectConfig,
) -> tuple[dict[str, str], dict[str, str]]:
    """Hash configured specs, instance specs, transitive Quint imports, and patches by relpath."""
    resolved_project = config.root.resolve()
    seed_specs = (*config.specs, *(inst.spec for inst in config.verify.instances))
    spec_files: dict[str, str] = {}
    for spec in seed_specs:
        rel_posix, digest = _hash_contained_project_file(
            resolved_project,
            spec,
            label="Verify spec",
        )
        spec_files[rel_posix] = digest

    discovered = discover_spec_files(
        resolved_project,
        seed_specs=seed_specs,
        include_logical_aliases=True,
    )
    for rel in sorted(discovered, key=lambda item: item.as_posix()):
        rel_posix = Path(os.path.normpath(rel)).as_posix()
        if rel_posix not in spec_files:
            _, digest = _hash_contained_project_file(
                resolved_project,
                rel,
                label="Imported Quint spec",
            )
            spec_files[rel_posix] = digest

    patch_files: dict[str, str] = {}
    for mutant in sorted(config.verify.mutants, key=lambda item: (item.instance, item.name)):
        rel_posix, digest = _hash_contained_project_file(
            resolved_project,
            mutant.patch,
            label="Mutant patch",
        )
        patch_files[rel_posix] = digest

    return spec_files, patch_files


def _instance_config_hash_payload(inst: VerifyInstanceConfig) -> dict[str, object]:
    """Build the canonical config-hash payload for one verify instance.

    When `pass_shards == 1` (omitted or `1`), omit `pass_shards` and sort `invariants` so
    unsharded hashes stay identical across versions and independent of invariant list order.
    When `pass_shards > 1`, include `pass_shards` and preserve configured invariant order so
    changing shard count or reordering invariants invalidates stale receipts.
    """
    payload: dict[str, object] = {
        "name": inst.name,
        "spec": inst.spec.as_posix(),
        "main": inst.main,
        "init": inst.init,
        "step": inst.step,
        "max_steps": inst.max_steps,
        "invariants": sorted(inst.invariants),
        "canary": inst.canary,
        "witnesses": sorted(inst.witnesses),
        "timeout_seconds": inst.timeout_seconds,
    }
    if inst.pass_shards > 1:
        payload["pass_shards"] = inst.pass_shards
        payload["invariants"] = list(inst.invariants)
    return payload


def compute_config_hash(config: ProjectConfig) -> str:
    """Compute the cross-machine SHA-256 hash of effective verify config and source contents."""
    spec_files, patch_files = _collect_source_content_hashes(config)
    payload: dict[str, object] = {
        "schema_version": config.schema_version,
        "specs": sorted(spec.as_posix() for spec in config.specs),
        "spec_files": spec_files,
        "patch_files": patch_files,
        "verify": {
            "timeout_seconds": config.verify.timeout_seconds,
            "instances": [
                _instance_config_hash_payload(inst)
                for inst in sorted(config.verify.instances, key=lambda item: item.name)
            ],
            "mutants": [
                {
                    "name": mutant.name,
                    "instance": mutant.instance,
                    "patch": mutant.patch.as_posix(),
                    "timeout_seconds": mutant.timeout_seconds,
                }
                for mutant in sorted(
                    config.verify.mutants,
                    key=lambda item: (item.instance, item.name),
                )
            ],
        },
    }
    return _canonical_sha256(payload)


def _artifact_pin_payload(pin: ArtifactPin) -> dict[str, object]:
    """Serialize one `ArtifactPin` into a canonical JSON-safe dictionary."""
    return {
        "name": pin.name,
        "version": pin.version,
        "platform": None if pin.platform is None else pin.platform.value,
        "url": pin.url,
        "sha256": pin.sha256,
        "filename": pin.filename,
        "kind": pin.kind.value,
        "required_executables": [exe.as_posix() for exe in pin.required_executables],
    }


def compute_pin_set_hash(pins: PinSet) -> str:
    """Compute the platform-independent SHA-256 hash of a full `PinSet`."""
    payload: dict[str, object] = {
        "quint_version": pins.quint_version,
        "evaluator_version": pins.evaluator_version,
        "jre_version": pins.jre_version,
        "apalache_version": pins.apalache_version,
        "quint": {
            plat.value: _artifact_pin_payload(pins.quint[plat])
            for plat in sorted(pins.quint, key=lambda p: p.value)
        },
        "evaluator": {
            plat.value: _artifact_pin_payload(pins.evaluator[plat])
            for plat in sorted(pins.evaluator, key=lambda p: p.value)
        },
        "jre": {
            plat.value: _artifact_pin_payload(pins.jre[plat])
            for plat in sorted(pins.jre, key=lambda p: p.value)
        },
        "apalache": _artifact_pin_payload(pins.apalache),
    }
    return _canonical_sha256(payload)


def plan_verify_checks(config: ProjectConfig) -> tuple[PlannedVerifyCheck, ...]:
    """Build the canonical check list across instances, canaries, witnesses, and mutants."""
    instances_by_name = {inst.name: inst for inst in config.verify.instances}
    checks: list[PlannedVerifyCheck] = []
    for inst in config.verify.instances:
        checks.extend(
            PlannedVerifyCheck(
                check_id=shard.check_id,
                kind=VerifyCheckKind.INSTANCE,
                instance=inst,
                invariants=shard.invariants,
            )
            for shard in instance_pass_shards(inst)
        )
        checks.append(
            PlannedVerifyCheck(
                check_id=canary_check_id(inst.name, inst.canary),
                kind=VerifyCheckKind.CANARY,
                instance=inst,
                target=inst.canary,
            )
        )
        checks.extend(
            PlannedVerifyCheck(
                check_id=witness_check_id(inst.name, witness),
                kind=VerifyCheckKind.WITNESS,
                instance=inst,
                target=witness,
            )
            for witness in inst.witnesses
        )
    checks.extend(
        PlannedVerifyCheck(
            check_id=mutant_check_id(mutant.instance, mutant.name),
            kind=VerifyCheckKind.MUTANT,
            instance=instances_by_name[mutant.instance],
            target=mutant.name,
            mutant=mutant,
        )
        for mutant in config.verify.mutants
    )
    checks.sort(key=lambda item: (_KIND_RANK[item.kind], item.check_id))
    return tuple(checks)


def select_verify_part(
    planned: Sequence[PlannedVerifyCheck],
    part: VerifyPart,
) -> tuple[PlannedVerifyCheck, ...]:
    """Select the deterministic round-robin slice for `part` (`1 <= index <= total`)."""
    return tuple(check for idx, check in enumerate(planned) if idx % part.total == part.index - 1)


@dataclass(frozen=True)
class ReceiptIdentity:
    """Release, config/source-content, and pin-set identity captured before checks run."""

    smolquint_version: str
    config_hash: str
    pin_set_hash: str
    pin_set: PinSetSummary

    @classmethod
    def capture(
        cls,
        config: ProjectConfig,
        *,
        pins: PinSet = SHIPPED_PINS,
        smolquint_version: str | None = None,
    ) -> "ReceiptIdentity":
        """Snapshot effective config + source content hash, pin set, and release version."""
        return cls(
            smolquint_version=(
                smolquint.__version__ if smolquint_version is None else smolquint_version
            ),
            config_hash=compute_config_hash(config),
            pin_set_hash=compute_pin_set_hash(pins),
            pin_set=PinSetSummary.from_pin_set(pins),
        )


def build_verify_receipt(
    *,
    identity: ReceiptIdentity,
    platform: Platform,
    part: VerifyPart,
    report: VerifyReport,
) -> VerifyReceipt:
    """Build a `VerifyReceipt` binding a pre-run `ReceiptIdentity` to a `VerifyReport`."""
    return VerifyReceipt(
        schema_version=RECEIPT_SCHEMA_VERSION,
        smolquint_version=identity.smolquint_version,
        part=part,
        platform=platform,
        config_hash=identity.config_hash,
        pin_set_hash=identity.pin_set_hash,
        pin_set=identity.pin_set,
        outcome=report.outcome,
        checks=report.checks,
    )


def _check_existing_output_target(path: Path) -> bool:
    """Return True if `path` is an existing regular smolquint receipt, False if absent.

    Refuses symlinks, directories, non-regular files (such as FIFOs), and any existing regular
    file that does not parse as a smolquint verify receipt without touching it.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        msg = f"Cannot inspect receipt path {path}: {exc}"
        raise ReceiptError(msg) from exc

    if stat.S_ISLNK(st.st_mode):
        msg = f"Refusing to write receipt through symlink: {path}"
        raise ReceiptError(msg)
    if stat.S_ISDIR(st.st_mode):
        msg = f"Receipt path is a directory: {path}"
        raise ReceiptError(msg)
    if not stat.S_ISREG(st.st_mode):
        msg = f"Refusing to write receipt to non-regular file: {path}"
        raise ReceiptError(msg)

    try:
        _load_verify_receipt(
            path,
            follow_symlinks=False,
            allowed_schema_versions=_REMOVABLE_RECEIPT_SCHEMA_VERSIONS,
        )
    except ReceiptError as exc:
        msg = f"Refusing to overwrite {path}: existing file is not a smolquint verify receipt."
        raise ReceiptError(msg) from exc
    return True


def validate_receipt_output_path(path: Path) -> bool:
    """Validate `path` as a receipt destination and return whether an old receipt exists there."""
    raw = str(path)
    if "\x00" in raw:
        msg = f"Receipt path {raw!r} contains a NUL character."
        raise ReceiptError(msg)

    parent = path.parent
    if parent.exists() and not parent.is_dir():
        msg = f"Receipt parent path is not a directory: {parent}"
        raise ReceiptError(msg)

    return _check_existing_output_target(path)


def prepare_receipt_output_path(path: Path) -> None:
    """Validate `path` and immediately remove any stale smolquint verify receipt before work."""
    existed = validate_receipt_output_path(path)
    if existed:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            msg = f"Failed to remove previous receipt at {path}: {exc}"
            raise ReceiptError(msg) from exc


def write_verify_receipt(path: Path, receipt: VerifyReceipt) -> Path:
    """Atomically write `receipt` as UTF-8 JSON to `path`."""
    validate_receipt_output_path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        msg = f"Failed to create receipt directory {path.parent}: {exc}"
        raise ReceiptError(msg) from exc

    serialized = json.dumps(receipt.to_dict(), indent=2, sort_keys=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".smolquint-receipt-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(serialized)
        tmp_path.replace(path)
    except OSError as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        msg = f"Failed to write receipt to {path}: {exc}"
        raise ReceiptError(msg) from exc
    return path


def _read_regular_file_utf8(path: Path, *, follow_symlinks: bool = True) -> str:
    """Read a regular UTF-8 receipt file non-blockingly so FIFOs and directories fail fast."""
    data = _read_regular_file_bytes(
        path,
        error_cls=ReceiptError,
        label="Receipt",
        follow_symlinks=follow_symlinks,
    )
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"Receipt {path} is not valid UTF-8: {exc}"
        raise ReceiptError(msg) from exc


def _reject_json_constant(token: str) -> object:
    """Reject non-standard JSON constants such as `NaN`, `Infinity`, and `-Infinity`."""
    msg = f"Unsupported JSON constant {token!r}"
    raise ValueError(msg)


def _require_exact_keys(
    obj: dict[str, object],
    *,
    expected: frozenset[str],
    label: str,
) -> None:
    """Ensure `obj` has the exact set of keys `expected`."""
    actual = set(obj)
    missing = sorted(expected - actual)
    unknown = sorted(actual - expected)
    if missing or unknown:
        parts: list[str] = []
        if missing:
            parts.append(f"missing keys: {', '.join(missing)}")
        if unknown:
            parts.append(f"unknown keys: {', '.join(unknown)}")
        msg = f"Invalid {label}: {'; '.join(parts)}."
        raise ReceiptError(msg)


def _require_non_empty_str(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        msg = f"Invalid {label}: expected a non-empty string."
        raise ReceiptError(msg)
    return value


def _require_optional_str(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"Invalid {label}: expected a string or null."
        raise ReceiptError(msg)
    return value


def _require_int(value: object, *, label: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"Invalid {label}: expected an integer."
        raise ReceiptError(msg)
    if minimum is not None and value < minimum:
        msg = f"Invalid {label}: expected an integer >= {minimum}."
        raise ReceiptError(msg)
    return value


def _require_optional_int(value: object, *, label: str) -> int | None:
    if value is None:
        return None
    return _require_int(value, label=label)


def _require_optional_bool(value: object, *, label: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        msg = f"Invalid {label}: expected a boolean or null."
        raise ReceiptError(msg)
    return value


def _require_optional_duration(value: object, *, label: str) -> float | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        msg = f"Invalid {label}: expected a non-negative finite number or null."
        raise ReceiptError(msg)
    return float(value)


def _require_sha256(value: object, *, label: str) -> str:
    if not isinstance(value, str) or _SHA256_HEX_RE.fullmatch(value) is None:
        msg = f"Invalid {label}: expected a 64-character lowercase SHA-256 hex digest."
        raise ReceiptError(msg)
    return value


def _parse_receipt_part(raw: object, *, path: Path) -> VerifyPart:
    if not isinstance(raw, dict):
        msg = f"Invalid `part` in receipt {path}: expected a JSON object."
        raise ReceiptError(msg)
    _require_exact_keys(raw, expected=_PART_KEYS, label=f"`part` in receipt {path}")
    index = _require_int(raw["index"], label=f"`part.index` in receipt {path}", minimum=1)
    total = _require_int(raw["total"], label=f"`part.total` in receipt {path}", minimum=1)
    if total > _MAX_PART_VALUE or index > total:
        msg = f"Invalid `part` in receipt {path}: {index}/{total} out of range."
        raise ReceiptError(msg)
    return VerifyPart(index=index, total=total)


def _parse_receipt_pin_set(raw: object, *, path: Path) -> PinSetSummary:
    if not isinstance(raw, dict):
        msg = f"Invalid `pin_set` in receipt {path}: expected a JSON object."
        raise ReceiptError(msg)
    _require_exact_keys(raw, expected=_PIN_SET_KEYS, label=f"`pin_set` in receipt {path}")
    return PinSetSummary(
        quint_version=_require_non_empty_str(
            raw["quint_version"], label=f"`pin_set.quint_version` in receipt {path}"
        ),
        evaluator_version=_require_non_empty_str(
            raw["evaluator_version"], label=f"`pin_set.evaluator_version` in receipt {path}"
        ),
        jre_version=_require_non_empty_str(
            raw["jre_version"], label=f"`pin_set.jre_version` in receipt {path}"
        ),
        apalache_version=_require_non_empty_str(
            raw["apalache_version"], label=f"`pin_set.apalache_version` in receipt {path}"
        ),
    )


_EXIT_ZERO_STATUSES = frozenset({QuintVerifyStatus.OK, QuintVerifyStatus.OBSERVED})
_EXIT_ONE_STATUSES = frozenset(
    {QuintVerifyStatus.VIOLATION, QuintVerifyStatus.DEADLOCK, QuintVerifyStatus.NOT_OBSERVED}
)


def _validate_raw_check_fields(
    check: VerifyCheckResult,
    *,
    raw_status: QuintVerifyStatus,
    path: Path,
) -> None:
    """Validate raw Quint fields (`returncode`, `has_trace`, `witness_reached`, `target`)."""
    if raw_status in _EXIT_ZERO_STATUSES and check.returncode != 0:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"raw_status={raw_status.value!r} requires returncode=0, got {check.returncode}."
        )
        raise ReceiptError(msg)
    if raw_status in _EXIT_ONE_STATUSES and check.returncode != 1:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"raw_status={raw_status.value!r} requires returncode=1, got {check.returncode}."
        )
        raise ReceiptError(msg)
    if raw_status is QuintVerifyStatus.VIOLATION and not check.has_trace:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            "raw_status='violation' requires has_trace=True."
        )
        raise ReceiptError(msg)
    _validate_kind_specific_raw_fields(check, raw_status=raw_status, path=path)


def _validate_kind_specific_raw_fields(
    check: VerifyCheckResult,
    *,
    raw_status: QuintVerifyStatus,
    path: Path,
) -> None:
    """Validate kind-dependent `witness_reached` and `target` raw fields."""
    if check.kind is VerifyCheckKind.WITNESS:
        if check.witness_reached is None:
            msg = (
                f"Inconsistent check {check.check_id!r} in receipt {path}: "
                "witness check requires boolean `witness_reached`."
            )
            raise ReceiptError(msg)
        if check.witness_reached and raw_status is not QuintVerifyStatus.OBSERVED:
            msg = (
                f"Inconsistent check {check.check_id!r} in receipt {path}: "
                f"witness_reached=True conflicts with raw_status={raw_status.value!r}."
            )
            raise ReceiptError(msg)
    elif check.witness_reached is not None:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"non-witness kind={check.kind.value!r} must have witness_reached=None."
        )
        raise ReceiptError(msg)

    needs_target = check.kind in {VerifyCheckKind.CANARY, VerifyCheckKind.WITNESS} or (
        check.kind is VerifyCheckKind.MUTANT and raw_status is not QuintVerifyStatus.TOOL_ERROR
    )
    if needs_target and check.target is None:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"kind={check.kind.value!r} with raw_status={raw_status.value!r} "
            "requires a target property."
        )
        raise ReceiptError(msg)


def _validate_skipped_check_shape(check: VerifyCheckResult, *, path: Path) -> None:
    """Reject any skipped check whose fields deviate from the exact skipped-pass contract."""
    rules: tuple[tuple[bool, str], ...] = (
        (check.kind is not VerifyCheckKind.INSTANCE, "kind must be 'instance'"),
        (check.raw_status is not None, "raw_status must be null"),
        (check.target is not None, "target must be null"),
        (check.returncode is not None, "returncode must be null"),
        (check.port is not None, "port must be null"),
        (check.attempts != 0, "attempts must be 0"),
        (check.has_trace, "has_trace must be false"),
        (check.witness_reached is not None, "witness_reached must be null"),
        (check.duration_seconds is not None, "duration_seconds must be null"),
        (check.detail is None or not check.detail.strip(), "detail must be a non-empty string"),
    )
    problems = [reason for invalid, reason in rules if invalid]
    if problems:
        msg = (
            f"Inconsistent skipped check {check.check_id!r} in receipt {path}: "
            f"{'; '.join(problems)}."
        )
        raise ReceiptError(msg)


def _derive_check_outcome(
    check: VerifyCheckResult,
    *,
    raw_status: QuintVerifyStatus,
) -> VerifyOutcome:
    """Re-derive `VerifyOutcome` from recorded raw fields via the verify/mutant classifiers."""
    reached = (
        (check.target,)
        if (
            check.kind is VerifyCheckKind.WITNESS
            and check.witness_reached is True
            and check.target is not None
        )
        else ()
    )
    parsed = ParsedQuintVerify(
        status=raw_status,
        detail=check.detail,
        reached=reached,
        has_trace=check.has_trace,
    )
    if check.kind is VerifyCheckKind.INSTANCE:
        return classify_instance_outcome(parsed)[0]
    if check.kind is VerifyCheckKind.CANARY:
        return classify_canary_outcome(parsed, canary=check.target or "")[0]
    if check.kind is VerifyCheckKind.WITNESS:
        return classify_witness_outcome(parsed, witness=check.target or "")[0]
    return classify_mutant_outcome(
        raw_status,
        has_trace=check.has_trace,
        property_name=check.target or "",
        raw_detail=check.detail,
    )[0]


def _validate_check_consistency(check: VerifyCheckResult, *, path: Path) -> None:
    """Reject any receipt check whose recorded outcome disagrees with its raw fields."""
    if check.outcome is VerifyOutcome.SKIPPED:
        _validate_skipped_check_shape(check, path=path)
        return
    if check.raw_status is None:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"outcome={check.outcome.value!r} requires a non-null raw_status."
        )
        raise ReceiptError(msg)
    if check.duration_seconds is None:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"outcome={check.outcome.value!r} requires a non-null duration_seconds."
        )
        raise ReceiptError(msg)
    _validate_raw_check_fields(check, raw_status=check.raw_status, path=path)
    derived = _derive_check_outcome(check, raw_status=check.raw_status)
    if check.outcome is not derived:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"recorded outcome={check.outcome.value!r} disagrees with derived "
            f"outcome={derived.value!r} for kind={check.kind.value!r}, "
            f"raw_status={check.raw_status.value!r}, has_trace={check.has_trace}, "
            f"witness_reached={check.witness_reached}."
        )
        raise ReceiptError(msg)


_EnumT = TypeVar("_EnumT", Platform, VerifyCheckKind, VerifyOutcome, QuintVerifyStatus)


def _parse_enum(
    enum_cls: type[_EnumT],
    value: object,
    *,
    label: str,
) -> _EnumT:
    if not isinstance(value, str):
        msg = f"Invalid {label}: expected a string."
        raise ReceiptError(msg)
    try:
        return enum_cls(value)
    except ValueError as exc:
        msg = f"Invalid {label}: unexpected value {value!r}."
        raise ReceiptError(msg) from exc


def _parse_receipt_check(raw: object, *, index: int, path: Path) -> VerifyCheckResult:
    label = f"`checks[{index}]` in receipt {path}"
    if not isinstance(raw, dict):
        msg = f"Invalid {label}: expected a JSON object."
        raise ReceiptError(msg)
    _require_exact_keys(raw, expected=_CHECK_KEYS, label=label)

    check_id = _require_non_empty_str(raw["check_id"], label=f"{label}.check_id")
    kind = _parse_enum(VerifyCheckKind, raw["kind"], label=f"{label}.kind")
    instance = _require_non_empty_str(raw["instance"], label=f"{label}.instance")
    spec_str = _require_non_empty_str(raw["spec"], label=f"{label}.spec")
    main = _require_non_empty_str(raw["main"], label=f"{label}.main")
    outcome = _parse_enum(VerifyOutcome, raw["outcome"], label=f"{label}.outcome")
    raw_status_value = raw["raw_status"]
    raw_status = (
        None
        if raw_status_value is None
        else _parse_enum(QuintVerifyStatus, raw_status_value, label=f"{label}.raw_status")
    )
    target = _require_optional_str(raw["target"], label=f"{label}.target")

    raw_invariants = raw["invariants"]
    if not isinstance(raw_invariants, list) or not all(
        isinstance(item, str) for item in raw_invariants
    ):
        msg = f"Invalid {label}.invariants: expected a list of strings."
        raise ReceiptError(msg)

    detail = _require_optional_str(raw["detail"], label=f"{label}.detail")
    returncode = _require_optional_int(raw["returncode"], label=f"{label}.returncode")
    port = _require_optional_int(raw["port"], label=f"{label}.port")
    min_attempts = 0 if outcome is VerifyOutcome.SKIPPED else 1
    attempts = _require_int(raw["attempts"], label=f"{label}.attempts", minimum=min_attempts)
    raw_has_trace = raw["has_trace"]
    if not isinstance(raw_has_trace, bool):
        msg = f"Invalid {label}.has_trace: expected a boolean."
        raise ReceiptError(msg)
    witness_reached = _require_optional_bool(
        raw["witness_reached"],
        label=f"{label}.witness_reached",
    )
    duration_seconds = _require_optional_duration(
        raw["duration_seconds"],
        label=f"{label}.duration_seconds",
    )

    result = VerifyCheckResult(
        check_id=check_id,
        kind=kind,
        instance=instance,
        spec=Path(spec_str),
        main=main,
        outcome=outcome,
        raw_status=raw_status,
        target=target,
        invariants=tuple(raw_invariants),
        detail=detail,
        returncode=returncode,
        port=port,
        attempts=attempts,
        has_trace=raw_has_trace,
        witness_reached=witness_reached,
        duration_seconds=duration_seconds,
    )
    _validate_check_consistency(result, path=path)
    return result


def _load_verify_receipt(
    path: Path,
    *,
    follow_symlinks: bool,
    allowed_schema_versions: frozenset[int],
) -> VerifyReceipt:
    """Load and validate a JSON verification receipt whose schema_version is allowed."""
    raw_text = _read_regular_file_utf8(path, follow_symlinks=follow_symlinks)
    try:
        parsed: object = json.loads(raw_text, parse_constant=_reject_json_constant)
    except (RecursionError, ValueError) as exc:
        msg = f"Receipt {path} is not valid JSON: {exc}"
        raise ReceiptError(msg) from exc

    if not isinstance(parsed, dict):
        msg = f"Receipt {path} must contain a JSON object."
        raise ReceiptError(msg)
    _require_exact_keys(parsed, expected=_RECEIPT_TOP_KEYS, label=f"receipt {path}")

    receipt_format = _require_non_empty_str(parsed["format"], label=f"`format` in {path}")
    if receipt_format != RECEIPT_FORMAT:
        msg = (
            f"Unsupported receipt format {receipt_format!r} in {path}: "
            f"expected {RECEIPT_FORMAT!r}."
        )
        raise ReceiptError(msg)

    schema_version = _require_int(parsed["schema_version"], label=f"`schema_version` in {path}")
    if schema_version not in allowed_schema_versions:
        msg = (
            f"Unsupported receipt schema_version {schema_version} in {path}: "
            f"expected {RECEIPT_SCHEMA_VERSION}."
        )
        raise ReceiptError(msg)

    smolquint_version = _require_non_empty_str(
        parsed["smolquint_version"], label=f"`smolquint_version` in {path}"
    )
    part = _parse_receipt_part(parsed["part"], path=path)
    platform = _parse_enum(Platform, parsed["platform"], label=f"`platform` in {path}")
    config_hash = _require_sha256(parsed["config_hash"], label=f"`config_hash` in {path}")
    pin_set_hash = _require_sha256(parsed["pin_set_hash"], label=f"`pin_set_hash` in {path}")
    pin_set = _parse_receipt_pin_set(parsed["pin_set"], path=path)
    outcome = _parse_enum(VerifyOutcome, parsed["outcome"], label=f"`outcome` in {path}")

    raw_checks = parsed["checks"]
    if not isinstance(raw_checks, list):
        msg = f"Invalid `checks` in receipt {path}: expected a JSON list."
        raise ReceiptError(msg)
    checks = tuple(
        _parse_receipt_check(entry, index=idx, path=path) for idx, entry in enumerate(raw_checks)
    )

    computed_outcome = VerifyReport(checks=checks).outcome
    if outcome is not computed_outcome:
        msg = (
            f"Inconsistent receipt outcome in {path}: receipt declares {outcome.value!r}, "
            f"but checks compute {computed_outcome.value!r}."
        )
        raise ReceiptError(msg)

    return VerifyReceipt(
        schema_version=schema_version,
        smolquint_version=smolquint_version,
        part=part,
        platform=platform,
        config_hash=config_hash,
        pin_set_hash=pin_set_hash,
        pin_set=pin_set,
        outcome=outcome,
        checks=checks,
    )


def load_verify_receipt(path: Path, *, follow_symlinks: bool = True) -> VerifyReceipt:
    """Load and strictly validate a JSON verification receipt from `path`."""
    return _load_verify_receipt(
        path,
        follow_symlinks=follow_symlinks,
        allowed_schema_versions=frozenset({RECEIPT_SCHEMA_VERSION}),
    )


def _expected_mutant_properties(config: ProjectConfig) -> dict[str, str | None]:
    """Read each configured mutant patch's `# property:` header via `parse_mutant_header`."""
    properties: dict[str, str | None] = {}
    for mutant in config.verify.mutants:
        check_id = mutant_check_id(mutant.instance, mutant.name)
        patch_file = config.root / mutant.patch
        try:
            patch_text = patch_file.read_text(encoding="utf-8")
            properties[check_id] = parse_mutant_header(patch_text, patch_path=mutant.patch)
        except (OSError, UnicodeDecodeError, MutantHeaderError):
            properties[check_id] = None
    return properties


def _mutant_metadata_valid(
    check: VerifyCheckResult,
    inst: VerifyInstanceConfig,
    expected_property: str | None,
) -> bool:
    """Return True iff mutant `target` and `invariants` match its current patch header property."""
    if expected_property is None:
        return (
            check.outcome is VerifyOutcome.TOOL_ERROR
            and check.target is None
            and check.invariants == ()
        )
    if check.target != expected_property or check.invariants != (expected_property,):
        return False
    if expected_property not in inst.invariants:
        return check.outcome is VerifyOutcome.TOOL_ERROR
    return True


def _kind_metadata_valid(
    check: VerifyCheckResult,
    planned: PlannedVerifyCheck,
    *,
    expected_mutant_property: str | None,
) -> bool:
    """Return True if kind-specific `target` and `invariants` match `planned`."""
    inst = planned.instance
    if planned.kind is VerifyCheckKind.INSTANCE:
        return (
            check.target is None
            and len(check.invariants) == len(planned.invariants)
            and set(check.invariants) == set(planned.invariants)
        )
    if planned.kind is VerifyCheckKind.CANARY:
        return check.target == planned.target and check.invariants == (planned.target,)
    if planned.kind is VerifyCheckKind.WITNESS:
        return check.target == planned.target and check.invariants == ()
    return _mutant_metadata_valid(check, inst, expected_mutant_property)


def _check_metadata_matches_plan(
    check: VerifyCheckResult,
    planned: PlannedVerifyCheck,
    *,
    path: Path,
    expected_mutant_property: str | None,
) -> str | None:
    """Return an error message if a receipt check's metadata disagrees with the config plan."""
    inst = planned.instance
    base_ok = (
        check.kind is planned.kind
        and check.instance == inst.name
        and check.spec.as_posix() == inst.spec.as_posix()
        and check.main == inst.main
    )
    if not base_ok or not _kind_metadata_valid(
        check,
        planned,
        expected_mutant_property=expected_mutant_property,
    ):
        return f"Check {check.check_id} in {path} has metadata disagreeing with current config."
    return None


def _validate_receipt_identities(
    loaded: Sequence[tuple[Path, VerifyReceipt]],
    *,
    expected: ReceiptIdentity,
) -> list[str]:
    """Validate smolquint version, config hash, and pin-set identity across all loaded receipts."""
    issues: list[str] = []
    for path, receipt in loaded:
        if receipt.smolquint_version != expected.smolquint_version:
            issues.append(
                f"smolquint version mismatch in {path}: receipt version "
                f"{receipt.smolquint_version!r} does not match current smolquint "
                f"{expected.smolquint_version!r}."
            )
        if receipt.config_hash != expected.config_hash:
            issues.append(
                f"Config mismatch in {path}: receipt config_hash {receipt.config_hash[:12]} "
                f"does not match current config {expected.config_hash[:12]}."
            )
        if receipt.pin_set_hash != expected.pin_set_hash:
            issues.append(
                f"Pin set mismatch in {path}: receipt pin_set_hash {receipt.pin_set_hash[:12]} "
                f"does not match current pin set {expected.pin_set_hash[:12]}."
            )
        elif receipt.pin_set != expected.pin_set:
            issues.append(
                f"Pin set metadata mismatch in {path}: receipt tool versions disagree with "
                "the current pin set."
            )
    if len({receipt.smolquint_version for _, receipt in loaded}) > 1:
        issues.append("Receipts were produced by different smolquint versions.")
    if len({receipt.config_hash for _, receipt in loaded}) > 1:
        issues.append("Receipts were produced from different effective configurations.")
    if len({receipt.pin_set_hash for _, receipt in loaded}) > 1:
        issues.append("Receipts were produced from different tool pin sets.")
    return issues


def _find_wrong_part_checks(
    loaded: Sequence[tuple[Path, VerifyReceipt]],
    *,
    planned: tuple[PlannedVerifyCheck, ...],
    expected_by_id: Mapping[str, PlannedVerifyCheck],
    expected_config_hash: str,
) -> list[str]:
    """Report any expected check placed into a part other than its deterministic slice."""
    issues: list[str] = []
    for path, receipt in loaded:
        if receipt.config_hash != expected_config_hash:
            continue
        assigned = {check.check_id for check in select_verify_part(planned, receipt.part)}
        issues.extend(
            f"Check {check.check_id} in {path} (part {receipt.part.label}) "
            "was not assigned to that part."
            for check in receipt.checks
            if check.check_id in expected_by_id and check.check_id not in assigned
        )
    return issues


def _validate_receipt_parts(
    loaded: Sequence[tuple[Path, VerifyReceipt]],
    *,
    planned: tuple[PlannedVerifyCheck, ...],
    expected_by_id: Mapping[str, PlannedVerifyCheck],
    expected_config_hash: str,
) -> list[str]:
    """Validate part totals, missing/duplicate part indices, and part-to-check assignment."""
    if not loaded:
        return []
    totals = sorted({receipt.part.total for _, receipt in loaded})
    if len(totals) > 1:
        joined = ", ".join(str(total) for total in totals)
        return [f"Receipts disagree on total part count: {joined}."]

    total_parts = totals[0]
    by_part: dict[int, list[Path]] = {}
    for path, receipt in loaded:
        by_part.setdefault(receipt.part.index, []).append(path)

    issues = [
        f"Duplicate receipt for part {idx}/{total_parts}: {', '.join(str(p) for p in paths)}."
        for idx, paths in sorted(by_part.items())
        if len(paths) > 1
    ]
    missing_parts = [idx for idx in range(1, total_parts + 1) if idx not in by_part]
    if missing_parts:
        joined_missing = ", ".join(f"{idx}/{total_parts}" for idx in missing_parts)
        issues.append(f"Missing receipt(s) for part(s): {joined_missing}.")

    issues.extend(
        _find_wrong_part_checks(
            loaded,
            planned=planned,
            expected_by_id=expected_by_id,
            expected_config_hash=expected_config_hash,
        )
    )
    return issues


def _order_joined_checks(
    seen: Mapping[str, Sequence[tuple[Path, VerifyCheckResult]]],
    *,
    planned: tuple[PlannedVerifyCheck, ...],
    expected_by_id: Mapping[str, PlannedVerifyCheck],
) -> tuple[VerifyCheckResult, ...]:
    """Return observed checks ordered canonically by plan, followed by any unexpected checks."""
    ordered = [
        check for planned_check in planned for _path, check in seen.get(planned_check.check_id, ())
    ]
    ordered.extend(
        check for cid in sorted(seen) if cid not in expected_by_id for _path, check in seen[cid]
    )
    return tuple(ordered)


def _validate_check_coverage(
    loaded: Sequence[tuple[Path, VerifyReceipt]],
    *,
    planned: tuple[PlannedVerifyCheck, ...],
    expected_by_id: Mapping[str, PlannedVerifyCheck],
    mutant_properties: Mapping[str, str | None],
) -> tuple[list[str], tuple[VerifyCheckResult, ...]]:
    """Validate every expected check ran once with valid metadata and return ordered results."""
    issues: list[str] = []
    seen: dict[str, list[tuple[Path, VerifyCheckResult]]] = {}
    for path, receipt in loaded:
        for check in receipt.checks:
            seen.setdefault(check.check_id, []).append((path, check))
            planned_check = expected_by_id.get(check.check_id)
            if planned_check is not None:
                meta_err = _check_metadata_matches_plan(
                    check,
                    planned_check,
                    path=path,
                    expected_mutant_property=mutant_properties.get(check.check_id),
                )
                if meta_err is not None:
                    issues.append(meta_err)

    issues.extend(
        f"Missing check: {planned_check.check_id}"
        for planned_check in planned
        if planned_check.check_id not in seen
    )
    for cid, entries in sorted(seen.items()):
        if len(entries) > 1:
            sources = ", ".join(str(p) for p, _ in entries)
            issues.append(f"Duplicate check: {cid} (seen {len(entries)} times in {sources})")
        if cid not in expected_by_id:
            sources = ", ".join(str(p) for p, _ in entries)
            issues.append(f"Unexpected check not in current config: {cid} (in {sources})")

    ordered = _order_joined_checks(seen, planned=planned, expected_by_id=expected_by_id)
    return issues, ordered


def _validate_skipped_checks(loaded: Sequence[tuple[Path, VerifyReceipt]]) -> list[str]:
    """Ensure every skipped instance check pairs with a failed canary in the same receipt."""
    issues: list[str] = []
    for path, receipt in loaded:
        canaries_by_instance = {
            check.instance: check
            for check in receipt.checks
            if check.kind is VerifyCheckKind.CANARY
        }
        for check in receipt.checks:
            if check.outcome is not VerifyOutcome.SKIPPED:
                continue
            canary = canaries_by_instance.get(check.instance)
            if canary is None:
                issues.append(
                    f"Check {check.check_id} in {path} was skipped without a failed canary "
                    f"for instance {check.instance!r} in the same receipt."
                )
            elif canary.outcome is VerifyOutcome.HELD:
                issues.append(
                    f"Check {check.check_id} in {path} was skipped even though canary "
                    f"{canary.check_id} held."
                )
    return issues


def join_verify_receipts(
    project_dir: Path,
    receipt_paths: Sequence[Path],
    *,
    pins: PinSet = SHIPPED_PINS,
    smolquint_version: str | None = None,
) -> VerifyJoinReport:
    """Validate receipt files against the project's config and pin set offline."""
    config = load_config(project_dir)
    if not config.verify.instances:
        msg = (
            f"No verify instances configured in {config.config_path}: "
            "add one or more `[[verify.instances]]` tables."
        )
        raise ConfigError(msg)
    if not receipt_paths:
        msg = "At least one verification receipt path is required."
        raise ReceiptError(msg)

    expected = ReceiptIdentity.capture(
        config,
        pins=pins,
        smolquint_version=smolquint_version,
    )
    planned = plan_verify_checks(config)
    expected_by_id = {check.check_id: check for check in planned}
    mutant_properties = _expected_mutant_properties(config)

    issues: list[str] = []
    loaded: list[tuple[Path, VerifyReceipt]] = []
    for path in receipt_paths:
        try:
            loaded.append((path, load_verify_receipt(path)))
        except ReceiptError as exc:
            issues.append(str(exc))

    issues.extend(_validate_receipt_identities(loaded, expected=expected))
    issues.extend(
        _validate_receipt_parts(
            loaded,
            planned=planned,
            expected_by_id=expected_by_id,
            expected_config_hash=expected.config_hash,
        )
    )
    issues.extend(_validate_skipped_checks(loaded))
    coverage_issues, ordered_checks = _validate_check_coverage(
        loaded,
        planned=planned,
        expected_by_id=expected_by_id,
        mutant_properties=mutant_properties,
    )
    issues.extend(coverage_issues)

    return VerifyJoinReport(
        receipts=tuple(loaded),
        checks=ordered_checks,
        issues=tuple(issues),
        expected_check_count=len(planned),
        config_hash=expected.config_hash,
        pin_set_hash=expected.pin_set_hash,
    )
