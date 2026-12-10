# Copyright 2026 Steven Cutting
"""Mutant check runner, patch header parser, and unified-diff patch seam (decision 0022)."""

import contextlib
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from smolquint.config import (
    VerifyInstanceConfig,
    VerifyMutantConfig,
    is_valid_quint_identifier,
)
from smolquint.errors import MutantHeaderError, PatchApplyError
from smolquint.process import PortAllocator, ProcessRunner, defer_cancellation
from smolquint.verify import (
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyToolchain,
    verify_instance,
)

_PROPERTY_HEADER_RE = re.compile(r"^(?:#\s*)?property\s*:\s*(.*)$", re.IGNORECASE)
_DIFF_BODY_PREFIXES = ("diff ", "--- ", "+++ ", "Index: ", "=== ")
_HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?: .*)?$"
)
_SKIPPED_COPY_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", "ai_tmp"})


def mutant_check_id(instance_name: str, mutant_name: str) -> str:
    """Build the stable deterministic check identifier for a mutant check."""
    return f"{VerifyCheckKind.MUTANT.value}:{instance_name}:{mutant_name}"


def parse_mutant_header(patch_text: str, *, patch_path: Path) -> str:
    """Parse and validate the single property name from a mutant patch's leading header."""
    if "\x00" in patch_text:
        msg = f"Mutant patch {patch_path.as_posix()!r} contains a NUL character."
        raise MutantHeaderError(msg)

    properties: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith(_DIFF_BODY_PREFIXES):
            break
        match = _PROPERTY_HEADER_RE.match(line.strip())
        if match is None:
            continue
        raw_prop = match.group(1).strip()
        if not raw_prop:
            msg = (
                f"Mutant patch {patch_path.as_posix()!r} header declares an empty property "
                "(expected `# property: <name>`)."
            )
            raise MutantHeaderError(msg)
        properties.append(raw_prop)

    if not properties:
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} header must name one property "
            "(for example `# property: <invariant>` before the diff)."
        )
        raise MutantHeaderError(msg)
    if len(properties) > 1:
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} header must name exactly one property, "
            f"found multiple ({', '.join(properties)})."
        )
        raise MutantHeaderError(msg)

    prop = properties[0]
    if not is_valid_quint_identifier(prop):
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} header property {prop!r} "
            "must be a single valid Quint identifier."
        )
        raise MutantHeaderError(msg)
    return prop


class PatchApplier(Protocol):
    """Seam for applying a mutant unified diff patch to a temporary copy of project specs."""

    def apply(self, *, patch_text: str, target_root: Path, patch_path: Path) -> None:
        """Apply `patch_text` inside `target_root`, raising `PatchApplyError` on failure."""


@dataclass(frozen=True)
class _ParsedHunk:
    """One parsed unified-diff hunk."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]
    old_no_newline: bool
    new_no_newline: bool


@dataclass(frozen=True)
class _ParsedFileDiff:
    """All hunks targeting one relative file inside the temporary spec copy."""

    rel_path: Path
    hunks: tuple[_ParsedHunk, ...]


def _extract_diff_path(header_line: str, prefix: str) -> str:
    """Extract the file path token from a `--- ` or `+++ ` unified-diff header line."""
    return header_line.removeprefix(prefix).split("\t", 1)[0]


def _resolve_diff_relpath(old_raw: str, new_raw: str, *, patch_path: Path) -> Path:
    """Normalize and validate the relative target path from `---`/`+++` diff headers."""
    if old_raw == "/dev/null" or new_raw == "/dev/null":
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} must modify existing spec files "
            "(cannot create or delete files via /dev/null)."
        )
        raise PatchApplyError(msg)

    if old_raw.startswith("a/") and new_raw.startswith("b/"):
        old_clean = old_raw.removeprefix("a/")
        new_clean = new_raw.removeprefix("b/")
    else:
        old_clean = old_raw
        new_clean = new_raw

    if old_clean != new_clean:
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} old/new file paths must match "
            f"({old_clean!r} vs {new_clean!r})."
        )
        raise PatchApplyError(msg)

    if not old_clean or "\x00" in old_clean:
        msg = f"Mutant patch {patch_path.as_posix()!r} has an invalid target path {old_clean!r}."
        raise PatchApplyError(msg)

    rel = Path(old_clean)
    if rel.is_absolute():
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} target path {old_clean!r} "
            "must be relative to the project root."
        )
        raise PatchApplyError(msg)
    if ".." in rel.parts:
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} target path {old_clean!r} "
            "escapes the temporary spec directory."
        )
        raise PatchApplyError(msg)
    return rel


def _record_no_newline(
    last_side: str | None,
    *,
    old_no_newline: bool,
    new_no_newline: bool,
) -> tuple[bool, bool]:
    r"""Update trailing-newline flags from a `\ No newline at end of file` diff marker."""
    return (
        old_no_newline or last_side in {"old", "both"},
        new_no_newline or last_side in {"new", "both"},
    )


def _parse_hunk_header(header: str, *, patch_path: Path) -> tuple[int, int, int, int]:
    """Parse `@@ -old_start[,old_count] +new_start[,new_count] @@` into four integers."""
    match = _HUNK_HEADER_RE.match(header)
    if match is None:
        msg = f"Malformed hunk header in {patch_path.as_posix()!r}: {header!r}."
        raise PatchApplyError(msg)
    old_start = int(match.group("old_start"))
    old_count = 1 if match.group("old_count") is None else int(match.group("old_count"))
    new_start = int(match.group("new_start"))
    new_count = 1 if match.group("new_count") is None else int(match.group("new_count"))
    return old_start, old_count, new_start, new_count


def _parse_single_hunk(
    lines: list[str],
    start_idx: int,
    *,
    patch_path: Path,
) -> tuple[_ParsedHunk, int]:
    """Parse one `@@ ... @@` hunk starting at `start_idx` and return `(hunk, next_idx)`."""
    header = lines[start_idx]
    old_start, old_count, new_start, new_count = _parse_hunk_header(
        header,
        patch_path=patch_path,
    )

    old_lines: list[str] = []
    new_lines: list[str] = []
    old_no_newline = False
    new_no_newline = False
    last_side: str | None = None

    idx = start_idx + 1
    while len(old_lines) < old_count or len(new_lines) < new_count:
        if idx >= len(lines):
            msg = f"Hunk {header!r} in {patch_path.as_posix()!r} is truncated."
            raise PatchApplyError(msg)
        line = lines[idx]
        idx += 1
        if line.startswith(" ") or line == "":
            # Accept empty context lines when trailing whitespace has been stripped.
            text = line[1:] if line else ""
            old_lines.append(text)
            new_lines.append(text)
            last_side = "both"
        elif line.startswith("-"):
            old_lines.append(line[1:])
            last_side = "old"
        elif line.startswith("+"):
            new_lines.append(line[1:])
            last_side = "new"
        elif line.startswith("\\ "):
            old_no_newline, new_no_newline = _record_no_newline(
                last_side,
                old_no_newline=old_no_newline,
                new_no_newline=new_no_newline,
            )
        else:
            msg = f"Unexpected diff line in {patch_path.as_posix()!r}: {line!r}."
            raise PatchApplyError(msg)

    if idx < len(lines) and lines[idx].startswith("\\ "):
        old_no_newline, new_no_newline = _record_no_newline(
            last_side,
            old_no_newline=old_no_newline,
            new_no_newline=new_no_newline,
        )
        idx += 1

    if len(old_lines) != old_count or len(new_lines) != new_count:
        msg = f"Hunk {header!r} in {patch_path.as_posix()!r} line count mismatch."
        raise PatchApplyError(msg)

    return (
        _ParsedHunk(
            old_start=old_start,
            old_count=old_count,
            new_start=new_start,
            new_count=new_count,
            old_lines=tuple(old_lines),
            new_lines=tuple(new_lines),
            old_no_newline=old_no_newline,
            new_no_newline=new_no_newline,
        ),
        idx,
    )


def _parse_unified_diff(patch_text: str, *, patch_path: Path) -> tuple[_ParsedFileDiff, ...]:
    """Parse all file diffs and hunks from a unified diff string."""
    lines = patch_text.splitlines()
    file_diffs: list[_ParsedFileDiff] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.startswith("--- "):
            idx += 1
            continue
        if idx + 1 >= len(lines) or not lines[idx + 1].startswith("+++ "):
            msg = f"Malformed diff in {patch_path.as_posix()!r}: missing '+++' header."
            raise PatchApplyError(msg)
        old_raw = _extract_diff_path(line, "--- ")
        new_raw = _extract_diff_path(lines[idx + 1], "+++ ")
        rel_path = _resolve_diff_relpath(old_raw, new_raw, patch_path=patch_path)
        idx += 2

        hunks: list[_ParsedHunk] = []
        while idx < len(lines) and lines[idx].startswith("@@"):
            hunk, idx = _parse_single_hunk(lines, idx, patch_path=patch_path)
            hunks.append(hunk)

        if not hunks:
            msg = (
                f"File diff for {rel_path.as_posix()!r} in {patch_path.as_posix()!r} "
                "contains no hunks."
            )
            raise PatchApplyError(msg)
        file_diffs.append(_ParsedFileDiff(rel_path=rel_path, hunks=tuple(hunks)))

    if not file_diffs:
        msg = f"Mutant patch {patch_path.as_posix()!r} contains no unified diff hunks."
        raise PatchApplyError(msg)
    return tuple(file_diffs)


def _validate_target_file(target_root: Path, rel_path: Path, *, patch_path: Path) -> Path:
    """Confirm `target_root / rel_path` is a contained regular file (never a symlink)."""
    root_resolved = target_root.resolve()
    candidate = target_root / rel_path
    cur = target_root
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            msg = (
                f"Mutant patch {patch_path.as_posix()!r} target {rel_path.as_posix()!r} "
                "must be a regular file, not a symlink."
            )
            raise PatchApplyError(msg)
    if not candidate.exists():
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} target {rel_path.as_posix()!r} "
            "does not exist in the temporary spec copy."
        )
        raise PatchApplyError(msg)
    if not candidate.is_file():
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} target {rel_path.as_posix()!r} "
            "must be a regular file."
        )
        raise PatchApplyError(msg)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} target {rel_path.as_posix()!r} "
            "escapes the temporary spec directory."
        )
        raise PatchApplyError(msg)
    return resolved


def _apply_hunks_to_text(
    original_text: str,
    file_diff: _ParsedFileDiff,
    *,
    patch_path: Path,
) -> str:
    """Apply all hunks in `file_diff` strictly (zero fuzz) to `original_text`."""
    has_trailing_nl = original_text.endswith("\n")
    content_lines = original_text.splitlines()
    delta = 0

    for hunk_num, hunk in enumerate(file_diff.hunks, start=1):
        base_idx = hunk.old_start - 1 if hunk.old_count > 0 else hunk.old_start
        start_idx = base_idx + delta
        end_idx = start_idx + hunk.old_count
        if start_idx < 0 or end_idx > len(content_lines):
            msg = (
                f"Hunk #{hunk_num} for {file_diff.rel_path.as_posix()!r} "
                f"in {patch_path.as_posix()!r} is out of range."
            )
            raise PatchApplyError(msg)

        actual_slice = tuple(content_lines[start_idx:end_idx])
        if actual_slice != hunk.old_lines:
            msg = (
                f"Hunk #{hunk_num} for {file_diff.rel_path.as_posix()!r} "
                f"in {patch_path.as_posix()!r} does not match the spec file."
            )
            raise PatchApplyError(msg)

        at_eof = end_idx == len(content_lines)
        content_lines[start_idx:end_idx] = list(hunk.new_lines)
        delta += len(hunk.new_lines) - hunk.old_count

        if at_eof:
            if hunk.new_no_newline:
                has_trailing_nl = False
            elif hunk.old_no_newline:
                has_trailing_nl = True

    if not content_lines:
        return ""
    joined = "\n".join(content_lines)
    return f"{joined}\n" if has_trailing_nl else joined


class UnifiedDiffPatchApplier:
    """Stdlib-only unified diff applier with strict zero-fuzz matching and containment checks."""

    def apply(self, *, patch_text: str, target_root: Path, patch_path: Path) -> None:
        """Validate and apply all hunks in `patch_text` inside `target_root`."""
        file_diffs = _parse_unified_diff(patch_text, patch_path=patch_path)
        pending_writes: list[tuple[Path, str]] = []
        for file_diff in file_diffs:
            target_file = _validate_target_file(
                target_root,
                file_diff.rel_path,
                patch_path=patch_path,
            )
            try:
                original = target_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                msg = (
                    f"Unable to read target {file_diff.rel_path.as_posix()!r} "
                    f"for mutant patch {patch_path.as_posix()!r}: {exc}"
                )
                raise PatchApplyError(msg) from exc
            updated = _apply_hunks_to_text(original, file_diff, patch_path=patch_path)
            pending_writes.append((target_file, updated))

        for target_file, updated in pending_writes:
            try:
                target_file.write_text(updated, encoding="utf-8")
            except OSError as exc:
                msg = (
                    f"Unable to write patched file {target_file.name!r} "
                    f"for mutant patch {patch_path.as_posix()!r}: {exc}"
                )
                raise PatchApplyError(msg) from exc


def classify_mutant_outcome(
    raw_status: QuintVerifyStatus,
    *,
    has_trace: bool,
    property_name: str,
    raw_detail: str | None,
) -> tuple[VerifyOutcome, str | None]:
    """Classify a mutant verification run: only verified VIOLATION with trace counts as caught."""
    if raw_status is QuintVerifyStatus.VIOLATION:
        if has_trace:
            return VerifyOutcome.HELD, f"mutant caught by property {property_name!r}"
        return (
            VerifyOutcome.TOOL_ERROR,
            "quint verify reported a counterexample without a non-empty trace",
        )
    if raw_status is QuintVerifyStatus.OK:
        return (
            VerifyOutcome.VIOLATED,
            f"mutant survived: property {property_name!r} was not violated",
        )
    if raw_status is QuintVerifyStatus.DEADLOCK:
        return (
            VerifyOutcome.VIOLATED,
            f"mutant reached a deadlock instead of violating property {property_name!r}",
        )
    if raw_status in {QuintVerifyStatus.OBSERVED, QuintVerifyStatus.NOT_OBSERVED}:
        return (
            VerifyOutcome.TOOL_ERROR,
            f"unexpected verify status {raw_status.value!r} for a mutant check",
        )
    return VerifyOutcome.TOOL_ERROR, raw_detail or "mutant verification hit a tool error"


class _CopySetupError(Exception):
    """Internal error for temporary spec-copy creation or project-isolation failures."""


def _copy_project_specs(
    project_root: Path,
    copy_root: Path,
    *,
    required_specs: tuple[Path, ...],
) -> None:
    """Copy project `.qnt` files and required specs as plain regular files into `copy_root`."""
    resolved_project = project_root.resolve()
    copied: set[Path] = set()

    def _copy_one(rel: Path, src: Path) -> None:
        if rel in copied:
            return
        resolved_src = src.resolve()
        if not resolved_src.is_relative_to(resolved_project) or not resolved_src.is_file():
            return
        dst = copy_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resolved_src, dst)
        copied.add(rel)

    for dirpath, dirnames, filenames in os.walk(resolved_project, followlinks=False):
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if name not in _SKIPPED_COPY_DIRS and not (Path(dirpath) / name).is_symlink()
        ]
        for filename in sorted(filenames):
            if not filename.endswith(".qnt"):
                continue
            src = Path(dirpath) / filename
            rel = src.relative_to(resolved_project)
            _copy_one(rel, src)

    for rel_spec in required_specs:
        _copy_one(rel_spec, resolved_project / rel_spec)


@contextlib.contextmanager
def _mutant_spec_copy(
    project_root: Path,
    *,
    required_specs: tuple[Path, ...],
) -> Iterator[Path]:
    """Create a temporary spec copy outside `project_root` and always remove it on exit."""
    resolved_project = project_root.resolve()
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="smolquint-mutant-")
    except OSError as exc:
        raise _CopySetupError(str(exc)) from exc

    copy_root = Path(temp_dir.name)
    try:
        resolved_copy = copy_root.resolve()
        if resolved_copy.is_relative_to(resolved_project):
            msg = (
                f"Temporary mutant directory {resolved_copy} must live outside the project "
                f"directory {resolved_project}."
            )
            raise _CopySetupError(msg)
        try:
            _copy_project_specs(
                resolved_project,
                resolved_copy,
                required_specs=required_specs,
            )
        except OSError as exc:
            raise _CopySetupError(str(exc)) from exc
        yield resolved_copy
    finally:
        with defer_cancellation(), contextlib.suppress(OSError):
            temp_dir.cleanup()


def _make_mutant_error(
    *,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
    detail: str,
    target: str | None = None,
) -> VerifyCheckResult:
    """Build a `TOOL_ERROR` `VerifyCheckResult` for a mutant setup, header, or patch failure."""
    return VerifyCheckResult(
        check_id=mutant_check_id(instance.name, mutant.name),
        kind=VerifyCheckKind.MUTANT,
        instance=instance.name,
        spec=instance.spec,
        main=instance.main,
        outcome=VerifyOutcome.TOOL_ERROR,
        raw_status=QuintVerifyStatus.TOOL_ERROR,
        target=target,
        invariants=() if target is None else (target,),
        detail=detail,
    )


def verify_mutant(  # noqa: PLR0913  Explicit injected seams match `verify_instance`.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
    runner: ProcessRunner,
    port_allocator: PortAllocator,
    patch_applier: PatchApplier,
) -> VerifyCheckResult:
    """Verify one configured mutant patch on a disposable copy of the project specs."""
    patch_file = project_root / mutant.patch
    try:
        patch_text = patch_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            detail=f"mutant patch error ({mutant.patch.as_posix()}): {exc}",
        )

    try:
        property_name = parse_mutant_header(patch_text, patch_path=mutant.patch)
    except MutantHeaderError as exc:
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            detail=str(exc),
        )

    if property_name not in instance.invariants:
        declared = ", ".join(instance.invariants)
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            target=property_name,
            detail=(
                f"mutant patch {mutant.patch.as_posix()!r} names property {property_name!r}, "
                f"which is not in instance {instance.name!r} invariants ({declared})"
            ),
        )

    try:
        with _mutant_spec_copy(project_root, required_specs=(instance.spec,)) as copy_root:
            try:
                patch_applier.apply(
                    patch_text=patch_text,
                    target_root=copy_root,
                    patch_path=mutant.patch,
                )
            except PatchApplyError as exc:
                return _make_mutant_error(
                    instance=instance,
                    mutant=mutant,
                    target=property_name,
                    detail=f"mutant patch failed to apply ({mutant.patch.as_posix()}): {exc}",
                )

            single_prop_instance = replace(
                instance,
                invariants=(property_name,),
                timeout_seconds=mutant.timeout_seconds,
            )
            raw_result = verify_instance(
                toolchain=toolchain,
                project_root=copy_root,
                instance=single_prop_instance,
                runner=runner,
                port_allocator=port_allocator,
            )
    except _CopySetupError as exc:
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            target=property_name,
            detail=f"tool error: temporary spec copy setup failed: {exc}",
        )

    outcome, detail = classify_mutant_outcome(
        raw_result.raw_status,
        has_trace=raw_result.has_trace,
        property_name=property_name,
        raw_detail=raw_result.detail,
    )
    return VerifyCheckResult(
        check_id=mutant_check_id(instance.name, mutant.name),
        kind=VerifyCheckKind.MUTANT,
        instance=instance.name,
        spec=instance.spec,
        main=instance.main,
        outcome=outcome,
        raw_status=raw_result.raw_status,
        target=property_name,
        invariants=(property_name,),
        detail=detail,
        returncode=raw_result.returncode,
        port=raw_result.port,
        attempts=raw_result.attempts,
        stdout=raw_result.stdout,
        stderr=raw_result.stderr,
        has_trace=raw_result.has_trace,
    )
