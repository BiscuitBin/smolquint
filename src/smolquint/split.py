# Copyright 2026 Steven Cutting
"""Deterministic split-verify partitioning, JSON receipts, and offline join (decision 0023)."""

import contextlib
import hashlib
import json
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
from smolquint.errors import ConfigError, ReceiptError
from smolquint.mutants import mutant_check_id
from smolquint.pins import SHIPPED_PINS, ArtifactPin, PinSet, Platform
from smolquint.process import defer_cancellation
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyReport,
    canary_check_id,
    instance_check_id,
    witness_check_id,
)

RECEIPT_SCHEMA_VERSION = 1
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


def compute_config_hash(config: ProjectConfig) -> str:
    """Compute the cross-machine SHA-256 hash of a project's effective verify configuration."""
    payload: dict[str, object] = {
        "schema_version": config.schema_version,
        "specs": sorted(spec.as_posix() for spec in config.specs),
        "verify": {
            "timeout_seconds": config.verify.timeout_seconds,
            "instances": [
                {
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
        checks.append(
            PlannedVerifyCheck(
                check_id=instance_check_id(inst.name),
                kind=VerifyCheckKind.INSTANCE,
                instance=inst,
            )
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


def build_verify_receipt(  # noqa: PLR0913  Explicit keyword-only receipt constructor fields.
    *,
    config: ProjectConfig,
    pins: PinSet,
    platform: Platform,
    part: VerifyPart,
    report: VerifyReport,
    smolquint_version: str | None = None,
) -> VerifyReceipt:
    """Build a `VerifyReceipt` from a completed verify run's config, pin set, and report."""
    return VerifyReceipt(
        schema_version=RECEIPT_SCHEMA_VERSION,
        smolquint_version=(
            smolquint.__version__ if smolquint_version is None else smolquint_version
        ),
        part=part,
        platform=platform,
        config_hash=compute_config_hash(config),
        pin_set_hash=compute_pin_set_hash(pins),
        pin_set=PinSetSummary.from_pin_set(pins),
        outcome=report.outcome,
        checks=report.checks,
    )


def validate_receipt_output_path(path: Path) -> None:
    """Validate that `path` is a safe destination for writing a JSON receipt."""
    raw = str(path)
    if "\x00" in raw:
        msg = f"Receipt path {raw!r} contains a NUL character."
        raise ReceiptError(msg)
    if path.is_symlink():
        msg = f"Refusing to write receipt through symlink: {path}"
        raise ReceiptError(msg)
    if path.is_dir():
        msg = f"Receipt path is a directory: {path}"
        raise ReceiptError(msg)
    parent = path.parent
    if parent.exists() and not parent.is_dir():
        msg = f"Receipt parent path is not a directory: {parent}"
        raise ReceiptError(msg)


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
    with defer_cancellation():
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


def _read_regular_file_utf8(path: Path) -> str:
    """Read a regular UTF-8 file non-blockingly so FIFOs and directories fail immediately."""
    raw_str = str(path)
    if "\x00" in raw_str:
        msg = f"Receipt path {raw_str!r} contains a NUL character."
        raise ReceiptError(msg)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        msg = f"Unable to open receipt {path}: {exc}"
        raise ReceiptError(msg) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            msg = f"Receipt path {path} is not a regular file."
            raise ReceiptError(msg)
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read()
    except OSError as exc:
        msg = f"Unable to read receipt {path}: {exc}"
        raise ReceiptError(msg) from exc
    finally:
        os.close(fd)

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"Receipt {path} is not valid UTF-8: {exc}"
        raise ReceiptError(msg) from exc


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


def _validate_held_check_consistency(check: VerifyCheckResult, *, path: Path) -> None:
    """Reject a receipt check claiming `held` with an incompatible `raw_status` or trace."""
    if check.outcome is not VerifyOutcome.HELD:
        return
    valid = (
        (check.kind is VerifyCheckKind.INSTANCE and check.raw_status is QuintVerifyStatus.OK)
        or (
            check.kind is VerifyCheckKind.CANARY
            and check.raw_status is QuintVerifyStatus.VIOLATION
            and check.has_trace
        )
        or (
            check.kind is VerifyCheckKind.WITNESS
            and check.raw_status is QuintVerifyStatus.OBSERVED
        )
        or (
            check.kind is VerifyCheckKind.MUTANT
            and check.raw_status is QuintVerifyStatus.VIOLATION
            and check.has_trace
        )
    )
    if not valid:
        msg = (
            f"Inconsistent check {check.check_id!r} in receipt {path}: "
            f"outcome='held' conflicts with kind={check.kind.value!r}, "
            f"raw_status={check.raw_status.value!r}, has_trace={check.has_trace}."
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
    raw_status = _parse_enum(QuintVerifyStatus, raw["raw_status"], label=f"{label}.raw_status")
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
    attempts = _require_int(raw["attempts"], label=f"{label}.attempts", minimum=1)
    raw_has_trace = raw["has_trace"]
    if not isinstance(raw_has_trace, bool):
        msg = f"Invalid {label}.has_trace: expected a boolean."
        raise ReceiptError(msg)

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
    )
    _validate_held_check_consistency(result, path=path)
    return result


def load_verify_receipt(path: Path) -> VerifyReceipt:
    """Load and strictly validate a JSON verification receipt from `path`."""
    raw_text = _read_regular_file_utf8(path)
    try:
        parsed: object = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        msg = f"Receipt {path} is not valid JSON: {exc}"
        raise ReceiptError(msg) from exc

    if not isinstance(parsed, dict):
        msg = f"Receipt {path} must contain a JSON object."
        raise ReceiptError(msg)
    _require_exact_keys(parsed, expected=_RECEIPT_TOP_KEYS, label=f"receipt {path}")

    schema_version = _require_int(parsed["schema_version"], label=f"`schema_version` in {path}")
    if schema_version != RECEIPT_SCHEMA_VERSION:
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


def _kind_metadata_valid(check: VerifyCheckResult, planned: PlannedVerifyCheck) -> bool:
    """Return True if kind-specific `target` and `invariants` match `planned`."""
    inst = planned.instance
    if planned.kind is VerifyCheckKind.INSTANCE:
        return check.target is None and set(check.invariants) == set(inst.invariants)
    if planned.kind is VerifyCheckKind.CANARY:
        return check.target == planned.target and check.invariants == (planned.target,)
    if planned.kind is VerifyCheckKind.WITNESS:
        return check.target == planned.target and check.invariants == ()
    expected_invs = () if check.target is None else (check.target,)
    return check.invariants == expected_invs and (
        check.outcome is VerifyOutcome.TOOL_ERROR or check.target in inst.invariants
    )


def _check_metadata_matches_plan(
    check: VerifyCheckResult,
    planned: PlannedVerifyCheck,
    *,
    path: Path,
) -> str | None:
    """Return an error message if a receipt check's metadata disagrees with the config plan."""
    inst = planned.instance
    base_ok = (
        check.kind is planned.kind
        and check.instance == inst.name
        and check.spec.as_posix() == inst.spec.as_posix()
        and check.main == inst.main
    )
    if not base_ok or not _kind_metadata_valid(check, planned):
        return f"Check {check.check_id} in {path} has metadata disagreeing with current config."
    return None


def _validate_receipt_identities(
    loaded: Sequence[tuple[Path, VerifyReceipt]],
    *,
    expected_config_hash: str,
    expected_pin_set_hash: str,
    expected_pin_set: PinSetSummary,
) -> list[str]:
    """Validate config hashes, pin-set hashes, and pin-set versions across all loaded receipts."""
    issues: list[str] = []
    for path, receipt in loaded:
        if receipt.config_hash != expected_config_hash:
            issues.append(
                f"Config mismatch in {path}: receipt config_hash {receipt.config_hash[:12]} "
                f"does not match current config {expected_config_hash[:12]}."
            )
        if receipt.pin_set_hash != expected_pin_set_hash:
            issues.append(
                f"Pin set mismatch in {path}: receipt pin_set_hash {receipt.pin_set_hash[:12]} "
                f"does not match current pin set {expected_pin_set_hash[:12]}."
            )
        elif receipt.pin_set != expected_pin_set:
            issues.append(
                f"Pin set metadata mismatch in {path}: receipt tool versions disagree with "
                "the current pin set."
            )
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
) -> tuple[list[str], tuple[VerifyCheckResult, ...]]:
    """Validate every expected check ran once with valid metadata and return ordered results."""
    issues: list[str] = []
    seen: dict[str, list[tuple[Path, VerifyCheckResult]]] = {}
    for path, receipt in loaded:
        for check in receipt.checks:
            seen.setdefault(check.check_id, []).append((path, check))
            planned_check = expected_by_id.get(check.check_id)
            if planned_check is not None:
                meta_err = _check_metadata_matches_plan(check, planned_check, path=path)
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


def join_verify_receipts(
    project_dir: Path,
    receipt_paths: Sequence[Path],
    *,
    pins: PinSet = SHIPPED_PINS,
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

    expected_config_hash = compute_config_hash(config)
    expected_pin_set_hash = compute_pin_set_hash(pins)
    expected_pin_set = PinSetSummary.from_pin_set(pins)
    planned = plan_verify_checks(config)
    expected_by_id = {check.check_id: check for check in planned}

    issues: list[str] = []
    loaded: list[tuple[Path, VerifyReceipt]] = []
    for path in receipt_paths:
        try:
            loaded.append((path, load_verify_receipt(path)))
        except ReceiptError as exc:
            issues.append(str(exc))

    issues.extend(
        _validate_receipt_identities(
            loaded,
            expected_config_hash=expected_config_hash,
            expected_pin_set_hash=expected_pin_set_hash,
            expected_pin_set=expected_pin_set,
        )
    )
    issues.extend(
        _validate_receipt_parts(
            loaded,
            planned=planned,
            expected_by_id=expected_by_id,
            expected_config_hash=expected_config_hash,
        )
    )
    coverage_issues, ordered_checks = _validate_check_coverage(
        loaded,
        planned=planned,
        expected_by_id=expected_by_id,
    )
    issues.extend(coverage_issues)

    return VerifyJoinReport(
        receipts=tuple(loaded),
        checks=ordered_checks,
        issues=tuple(issues),
        expected_check_count=len(planned),
        config_hash=expected_config_hash,
        pin_set_hash=expected_pin_set_hash,
    )
