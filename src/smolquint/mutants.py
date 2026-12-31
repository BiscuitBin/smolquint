# Copyright 2026 Steven Cutting
"""Mutant checks, static preflight, and unified-diff patch seam (decisions 0022, 0026, 0030)."""

import contextlib
import os
import re
import tempfile
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, cast

import anyio

from smolquint.command import CommandContext
from smolquint.config import (
    DEFAULT_VERIFY_PASS_SHARDS,
    VerifyInstanceConfig,
    VerifyMutantConfig,
    is_valid_quint_identifier,
)
from smolquint.errors import MutantHeaderError, PatchApplyError
from smolquint.process import PortAllocator, ProcessRunner
from smolquint.quint import (
    DEFAULT_TYPECHECK_TIMEOUT_SECONDS,
    QuintToolchain,
    TypecheckIrResult,
    typecheck_spec_ir,
)
from smolquint.verify import (
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyToolchain,
    instance_check_spec,
    run_verify_check,
)

DEFAULT_PREFLIGHT_CONCURRENCY = 4
_PROPERTY_HEADER_RE = re.compile(r"^(?:#\s*)?property\s*:\s*(.*)$", re.IGNORECASE)
_DIFF_BODY_PREFIXES = ("diff ", "--- ", "+++ ", "Index: ", "=== ")
_FILE_METADATA_PREFIXES = ("diff ", "index ", "old mode ", "new mode ", "Index: ", "=== ")
_UNSUPPORTED_DIFF_PREFIXES = (
    "GIT binary patch",
    "Binary files ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "new file mode ",
    "deleted file mode ",
)
_HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?: .*)?$"
)
_MAX_HUNK_NUMBER = 10_000_000
_MAX_HUNK_DIGITS = 8
_QUINT_COMMENT_OR_STRING_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*[^*]*(?:\*(?!/)[^*]*)*\*/'
)
_QUINT_IMPORT_FROM_RE = re.compile(r'\b(?:import|export)\b[^;{}"]*\bfrom\s+"([^"\x00\n]+)"')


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

    def apply(
        self,
        *,
        patch_text: str,
        target_root: Path,
        patch_path: Path,
        allowed_targets: frozenset[Path] | None = None,
    ) -> None:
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
    header: str,
    patch_path: Path,
) -> tuple[bool, bool]:
    r"""Update trailing-newline flags from a `\ No newline at end of file` diff marker."""
    if last_side is None:
        msg = f"Unexpected no-newline marker in {patch_path.as_posix()!r} hunk {header!r}."
        raise PatchApplyError(msg)
    return (
        old_no_newline or last_side in {"old", "both"},
        new_no_newline or last_side in {"new", "both"},
    )


def _parse_hunk_int(raw: str, *, header: str, patch_path: Path) -> int:
    """Parse a bounded non-negative hunk-header integer without overflowing Python's int limit."""
    if len(raw) > _MAX_HUNK_DIGITS:
        msg = f"Hunk header number out of range in {patch_path.as_posix()!r}: {header!r}."
        raise PatchApplyError(msg)
    value = int(raw)
    if value > _MAX_HUNK_NUMBER:
        msg = f"Hunk header number out of range in {patch_path.as_posix()!r}: {header!r}."
        raise PatchApplyError(msg)
    return value


def _parse_hunk_header(header: str, *, patch_path: Path) -> tuple[int, int, int, int]:
    """Parse `@@ -old_start[,old_count] +new_start[,new_count] @@` into four bounded integers."""
    match = _HUNK_HEADER_RE.match(header)
    if match is None:
        msg = f"Malformed hunk header in {patch_path.as_posix()!r}: {header!r}."
        raise PatchApplyError(msg)
    old_start = _parse_hunk_int(match.group("old_start"), header=header, patch_path=patch_path)
    raw_old_count = match.group("old_count")
    old_count = (
        1
        if raw_old_count is None
        else _parse_hunk_int(raw_old_count, header=header, patch_path=patch_path)
    )
    new_start = _parse_hunk_int(match.group("new_start"), header=header, patch_path=patch_path)
    raw_new_count = match.group("new_count")
    new_count = (
        1
        if raw_new_count is None
        else _parse_hunk_int(raw_new_count, header=header, patch_path=patch_path)
    )
    if (old_count > 0 and old_start == 0) or (new_count > 0 and new_start == 0):
        msg = f"Malformed hunk header range in {patch_path.as_posix()!r}: {header!r}."
        raise PatchApplyError(msg)
    return old_start, old_count, new_start, new_count


@dataclass
class _HunkBuilder:
    """Mutable state while parsing the body lines of one unified-diff hunk."""

    header: str
    patch_path: Path
    old_lines: list[str]
    new_lines: list[str]
    old_no_newline: bool = False
    new_no_newline: bool = False
    last_side: str | None = None

    def consume_line(self, line: str) -> None:
        """Validate and append one body line (context, removal, addition, or no-newline marker)."""
        if line.startswith(" ") or line == "":
            if self.old_no_newline or self.new_no_newline:
                msg = (
                    f"Unexpected line after no-newline marker in {self.patch_path.as_posix()!r} "
                    f"hunk {self.header!r}."
                )
                raise PatchApplyError(msg)
            text = line[1:] if line else ""
            self.old_lines.append(text)
            self.new_lines.append(text)
            self.last_side = "both"
            return
        if line.startswith("-"):
            if self.old_no_newline:
                msg = (
                    f"Unexpected line after no-newline marker in {self.patch_path.as_posix()!r} "
                    f"hunk {self.header!r}."
                )
                raise PatchApplyError(msg)
            self.old_lines.append(line[1:])
            self.last_side = "old"
            return
        if line.startswith("+"):
            if self.new_no_newline:
                msg = (
                    f"Unexpected line after no-newline marker in {self.patch_path.as_posix()!r} "
                    f"hunk {self.header!r}."
                )
                raise PatchApplyError(msg)
            self.new_lines.append(line[1:])
            self.last_side = "new"
            return
        if line.startswith("\\ "):
            self.old_no_newline, self.new_no_newline = _record_no_newline(
                self.last_side,
                old_no_newline=self.old_no_newline,
                new_no_newline=self.new_no_newline,
                header=self.header,
                patch_path=self.patch_path,
            )
            return
        msg = f"Unexpected diff line in {self.patch_path.as_posix()!r}: {line!r}."
        raise PatchApplyError(msg)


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
    builder = _HunkBuilder(header=header, patch_path=patch_path, old_lines=[], new_lines=[])

    idx = start_idx + 1
    while len(builder.old_lines) < old_count or len(builder.new_lines) < new_count:
        if idx >= len(lines):
            msg = f"Hunk {header!r} in {patch_path.as_posix()!r} is truncated."
            raise PatchApplyError(msg)
        builder.consume_line(lines[idx])
        idx += 1

    if idx < len(lines) and lines[idx].startswith("\\ "):
        builder.consume_line(lines[idx])
        idx += 1

    if len(builder.old_lines) != old_count or len(builder.new_lines) != new_count:
        msg = f"Hunk {header!r} in {patch_path.as_posix()!r} line count mismatch."
        raise PatchApplyError(msg)

    return (
        _ParsedHunk(
            old_start=old_start,
            old_count=old_count,
            new_start=new_start,
            new_count=new_count,
            old_lines=tuple(builder.old_lines),
            new_lines=tuple(builder.new_lines),
            old_no_newline=builder.old_no_newline,
            new_no_newline=builder.new_no_newline,
        ),
        idx,
    )


def _parse_unified_diff(patch_text: str, *, patch_path: Path) -> tuple[_ParsedFileDiff, ...]:
    """Parse and strictly validate the full diff body after the leading patch header."""
    lines = patch_text.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].startswith(_DIFF_BODY_PREFIXES):
        idx += 1

    file_diffs: list[_ParsedFileDiff] = []
    while idx < len(lines):
        line = lines[idx]
        if line.startswith(_UNSUPPORTED_DIFF_PREFIXES):
            msg = f"Unsupported diff header in {patch_path.as_posix()!r}: {line!r}."
            raise PatchApplyError(msg)
        if line.startswith(_FILE_METADATA_PREFIXES):
            idx += 1
            continue
        if not line.startswith("--- "):
            msg = f"Unexpected or surplus diff line in {patch_path.as_posix()!r}: {line!r}."
            raise PatchApplyError(msg)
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


def _validate_target_file(
    target_root: Path,
    rel_path: Path,
    *,
    patch_path: Path,
    allowed_targets: frozenset[Path] | None,
) -> Path:
    """Confirm `target_root / rel_path` is an allowed, contained regular file (never a symlink)."""
    if allowed_targets is not None and rel_path not in allowed_targets:
        msg = (
            f"Mutant patch {patch_path.as_posix()!r} target {rel_path.as_posix()!r} "
            "is not an allowed spec target."
        )
        raise PatchApplyError(msg)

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


def _validate_eof_newline(
    hunk: _ParsedHunk,
    *,
    is_final_eof: bool,
    has_trailing_nl: bool,
    hunk_label: str,
) -> None:
    """Validate that EOF no-newline markers match the source file and occur only at EOF."""
    if (hunk.old_no_newline or hunk.new_no_newline) and not is_final_eof:
        msg = f"{hunk_label} has a no-newline marker that is not at EOF."
        raise PatchApplyError(msg)
    if is_final_eof and hunk.old_count > 0:
        if hunk.old_no_newline and has_trailing_nl:
            msg = (
                f"{hunk_label} expects no trailing newline at EOF, "
                "but the source file ends with a trailing newline."
            )
            raise PatchApplyError(msg)
        if not hunk.old_no_newline and not has_trailing_nl:
            msg = (
                f"{hunk_label} expects a trailing newline at EOF, "
                "but the source file has no trailing newline."
            )
            raise PatchApplyError(msg)


def _find_hunk_start(
    content_lines: list[str],
    hunk: _ParsedHunk,
    *,
    declared_start_idx: int | None,
    min_start_idx: int,
    hunk_label: str,
) -> int:
    """Locate where `hunk` applies: declared line until a hunk moves, then unique search."""
    old_lines = list(hunk.old_lines)
    max_start_idx = len(content_lines) - hunk.old_count
    if (
        declared_start_idx is not None
        and min_start_idx <= declared_start_idx <= max_start_idx
        and content_lines[declared_start_idx : declared_start_idx + hunk.old_count] == old_lines
    ):
        return declared_start_idx

    if not old_lines:
        msg = (
            f"{hunk_label} has no context lines and cannot be applied after an earlier hunk moved."
            if declared_start_idx is None
            else f"{hunk_label} is out of range."
        )
        raise PatchApplyError(msg)

    first_line = old_lines[0]
    matches = [
        idx
        for idx in range(min_start_idx, max_start_idx + 1)
        if content_lines[idx] == first_line
        and content_lines[idx : idx + hunk.old_count] == old_lines
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        msg = f"{hunk_label} is ambiguous: matches {len(matches)} positions in the spec file."
        raise PatchApplyError(msg)
    if declared_start_idx is not None and declared_start_idx > max_start_idx:
        msg = f"{hunk_label} is out of range and does not match the spec file."
        raise PatchApplyError(msg)
    msg = f"{hunk_label} does not match the spec file."
    raise PatchApplyError(msg)


def _apply_hunks_to_text(
    original_text: str,
    file_diff: _ParsedFileDiff,
    *,
    patch_path: Path,
) -> str:
    """Apply all hunks in `file_diff` with zero-fuzz exact-context line-offset matching."""
    has_trailing_nl = original_text.endswith("\n")
    content_lines = original_text.splitlines()
    prev_old_end = 0
    prev_applied_end = 0
    delta = 0
    has_shifted = False

    for hunk_num, hunk in enumerate(file_diff.hunks, start=1):
        hunk_label = (
            f"Hunk #{hunk_num} for {file_diff.rel_path.as_posix()!r} in {patch_path.as_posix()!r}"
        )
        old_start_idx = hunk.old_start - 1 if hunk.old_count > 0 else hunk.old_start
        if old_start_idx < prev_old_end:
            msg = f"{hunk_label} overlaps or is out of order with a previous hunk."
            raise PatchApplyError(msg)

        declared_start_idx = old_start_idx + delta
        expected_new_start = declared_start_idx + 1 if hunk.new_count > 0 else declared_start_idx
        if hunk.new_start != expected_new_start:
            msg = (
                f"{hunk_label} has mismatched new-side range +{hunk.new_start},{hunk.new_count} "
                f"(expected start line {expected_new_start})."
            )
            raise PatchApplyError(msg)

        start_idx = _find_hunk_start(
            content_lines,
            hunk,
            declared_start_idx=None if has_shifted else declared_start_idx,
            min_start_idx=prev_applied_end,
            hunk_label=hunk_label,
        )
        has_shifted = has_shifted or start_idx != declared_start_idx
        end_idx = start_idx + hunk.old_count

        is_final_eof = (hunk_num == len(file_diff.hunks)) and (end_idx == len(content_lines))
        _validate_eof_newline(
            hunk,
            is_final_eof=is_final_eof,
            has_trailing_nl=has_trailing_nl,
            hunk_label=hunk_label,
        )

        content_lines[start_idx:end_idx] = list(hunk.new_lines)
        prev_old_end = old_start_idx + hunk.old_count
        prev_applied_end = start_idx + len(hunk.new_lines)
        delta += len(hunk.new_lines) - hunk.old_count

        if is_final_eof:
            has_trailing_nl = (
                not hunk.new_no_newline if hunk.new_count > 0 else len(content_lines) > 0
            )

    if not content_lines:
        return ""
    joined = "\n".join(content_lines)
    return f"{joined}\n" if has_trailing_nl else joined


class UnifiedDiffPatchApplier:
    """Stdlib-only unified diff applier with strict zero-fuzz matching and containment checks."""

    def apply(
        self,
        *,
        patch_text: str,
        target_root: Path,
        patch_path: Path,
        allowed_targets: frozenset[Path] | None = None,
    ) -> None:
        """Validate and apply all hunks in `patch_text` inside `target_root`."""
        file_diffs = _parse_unified_diff(patch_text, patch_path=patch_path)
        pending_writes: list[tuple[Path, str]] = []
        for file_diff in file_diffs:
            target_file = _validate_target_file(
                target_root,
                file_diff.rel_path,
                patch_path=patch_path,
                allowed_targets=allowed_targets,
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


class _CopyCleanupError(Exception):
    """Internal error raised when temporary spec-copy cleanup leaves the directory behind."""


@dataclass(frozen=True)
class _MutantSnapshot:
    """Isolated temporary spec snapshot with its canonical entry path and target allowlist."""

    copy_root: Path
    canonical_entry: Path
    allowed_targets: frozenset[Path]
    original_texts: tuple[tuple[Path, str], ...] = ()


def _strip_quint_comments(source_text: str) -> str:
    """Strip Quint `//` and `/* ... */` comments only outside double-quoted string literals."""
    return _QUINT_COMMENT_OR_STRING_RE.sub(
        lambda match: match.group(0) if match.group(0).startswith('"') else " ",
        source_text,
    )


def _extract_quint_import_paths(source_text: str) -> tuple[str, ...]:
    """Extract relative `from "..."` paths from Quint `import`/`export` statements."""
    stripped = _strip_quint_comments(source_text)
    return tuple(_QUINT_IMPORT_FROM_RE.findall(stripped))


def _resolve_contained_file(
    candidate: Path,
    *,
    resolved_project: Path,
) -> tuple[Path, Path | None] | None:
    """Resolve `candidate` inside `resolved_project` to `(canonical_rel, logical_rel)`."""
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if not resolved.is_relative_to(resolved_project) or not resolved.is_file():
        return None
    canonical_rel = resolved.relative_to(resolved_project)
    normalized = Path(os.path.normpath(candidate))
    logical_rel = (
        normalized.relative_to(resolved_project)
        if normalized.is_relative_to(resolved_project)
        else None
    )
    return canonical_rel, logical_rel


def _resolve_import_candidate(
    current_file: Path,
    raw_import: str,
    *,
    resolved_project: Path,
) -> tuple[Path, Path | None] | None:
    """Resolve one Quint `from "..."` import inside `resolved_project`."""
    imp_path = Path(raw_import)
    if imp_path.is_absolute():
        return None
    candidates = [current_file.parent / imp_path]
    if imp_path.suffix != ".qnt":
        candidates.append(current_file.parent / f"{raw_import}.qnt")
    for candidate in candidates:
        resolved = _resolve_contained_file(candidate, resolved_project=resolved_project)
        if resolved is not None:
            return resolved
    return None


def _enqueue_spec_path(
    resolved_entry: tuple[Path, Path | None],
    *,
    visited: set[Path],
    discovered: set[Path],
    queue: deque[Path],
    include_logical_aliases: bool,
) -> None:
    """Record a canonical spec path (and optional logical alias) and enqueue unvisited files."""
    canonical_rel, logical_rel = resolved_entry
    if canonical_rel not in visited:
        visited.add(canonical_rel)
        discovered.add(canonical_rel)
        queue.append(canonical_rel)
    if include_logical_aliases and logical_rel is not None:
        discovered.add(logical_rel)


def discover_spec_files(
    resolved_project: Path,
    *,
    seed_specs: Sequence[Path],
    include_logical_aliases: bool = False,
) -> frozenset[Path]:
    """Return project-relative paths of `seed_specs` and all transitive Quint imports."""
    visited: set[Path] = set()
    discovered: set[Path] = set()
    queue: deque[Path] = deque()

    for spec in seed_specs:
        resolved_seed = _resolve_contained_file(
            resolved_project / spec,
            resolved_project=resolved_project,
        )
        if resolved_seed is not None:
            _enqueue_spec_path(
                resolved_seed,
                visited=visited,
                discovered=discovered,
                queue=queue,
                include_logical_aliases=include_logical_aliases,
            )

    while queue:
        current_rel = queue.popleft()
        current_file = resolved_project / current_rel
        try:
            source_text = current_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for raw_import in _extract_quint_import_paths(source_text):
            resolved_imp = _resolve_import_candidate(
                current_file,
                raw_import,
                resolved_project=resolved_project,
            )
            if resolved_imp is not None:
                _enqueue_spec_path(
                    resolved_imp,
                    visited=visited,
                    discovered=discovered,
                    queue=queue,
                    include_logical_aliases=include_logical_aliases,
                )

    return frozenset(discovered)


def _discover_allowed_specs(
    resolved_project: Path,
    *,
    entry_spec: Path,
    configured_specs: tuple[Path, ...],
) -> tuple[Path, frozenset[Path]]:
    """Compute canonical entry path and allowlist of configured specs + transitive imports."""
    try:
        resolved_entry = (resolved_project / entry_spec).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        msg = f"Invalid verify spec path {entry_spec.as_posix()!r}: {exc}"
        raise _CopySetupError(msg) from exc
    if not resolved_entry.is_relative_to(resolved_project) or not resolved_entry.is_file():
        msg = f"Verify spec {entry_spec.as_posix()!r} is not a contained project file."
        raise _CopySetupError(msg)
    canonical_entry = resolved_entry.relative_to(resolved_project)
    allowed = discover_spec_files(
        resolved_project,
        seed_specs=(canonical_entry, *configured_specs),
    )
    return canonical_entry, allowed


def _copy_allowed_specs(
    resolved_project: Path,
    resolved_copy: Path,
    *,
    allowed_targets: frozenset[Path],
) -> tuple[tuple[Path, str], ...]:
    """Copy each allowed spec into `resolved_copy` and return `(rel_path, lf_text)` pairs."""
    original_texts: list[tuple[Path, str]] = []
    for canonical_rel in sorted(allowed_targets):
        if canonical_rel.is_absolute() or ".." in canonical_rel.parts:
            msg = f"Canonical spec path {canonical_rel.as_posix()!r} escapes temporary copy root."
            raise _CopySetupError(msg)
        dst = resolved_copy / canonical_rel
        resolved_dst = dst.resolve()
        if not resolved_dst.is_relative_to(resolved_copy):
            msg = f"Destination path {dst} escapes temporary copy root {resolved_copy}."
            raise _CopySetupError(msg)
        dst.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = (resolved_project / canonical_rel).read_bytes()
        dst.write_bytes(raw_bytes)
        normalized = raw_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        original_texts.append((canonical_rel, normalized))
    return tuple(original_texts)


def _snapshot_changed(snapshot: _MutantSnapshot) -> bool:
    """Return True iff applying the mutant patch changed at least one copied spec's text."""
    try:
        return any(
            (snapshot.copy_root / rel).read_text(encoding="utf-8") != original_text
            for rel, original_text in snapshot.original_texts
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise _CopySetupError(str(exc)) from exc


def _ensure_copy_outside_project(resolved_copy: Path, resolved_project: Path) -> None:
    """Raise `_CopySetupError` if `resolved_copy` resolves inside `resolved_project`."""
    if resolved_copy.is_relative_to(resolved_project):
        msg = (
            f"Temporary mutant directory {resolved_copy} must live outside the project "
            f"directory {resolved_project}."
        )
        raise _CopySetupError(msg)


@contextlib.contextmanager
def _mutant_spec_copy(
    project_root: Path,
    *,
    entry_spec: Path,
    configured_specs: tuple[Path, ...],
) -> Iterator[_MutantSnapshot]:
    """Create a temporary spec copy outside `project_root` and clean it up synchronously."""
    resolved_project = project_root.resolve()
    canonical_entry, allowed_targets = _discover_allowed_specs(
        resolved_project,
        entry_spec=entry_spec,
        configured_specs=configured_specs,
    )

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    in_exception = False
    try:
        try:
            temp_dir = tempfile.TemporaryDirectory(prefix="smolquint-mutant-")
        except OSError as exc:
            raise _CopySetupError(str(exc)) from exc

        resolved_copy = Path(temp_dir.name).resolve()
        _ensure_copy_outside_project(resolved_copy, resolved_project)
        try:
            original_texts = _copy_allowed_specs(
                resolved_project,
                resolved_copy,
                allowed_targets=allowed_targets,
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise _CopySetupError(str(exc)) from exc
        yield _MutantSnapshot(
            copy_root=resolved_copy,
            canonical_entry=canonical_entry,
            allowed_targets=allowed_targets,
            original_texts=original_texts,
        )
    except BaseException:
        in_exception = True
        raise
    finally:
        if temp_dir is not None:
            cleanup_error: OSError | None = None
            try:
                temp_dir.cleanup()
            except OSError as exc:
                if Path(temp_dir.name).exists():
                    cleanup_error = exc
            if cleanup_error is not None and not in_exception:
                msg = (
                    f"Failed to remove temporary mutant directory {temp_dir.name}: {cleanup_error}"
                )
                raise _CopyCleanupError(msg) from cleanup_error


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


def _read_and_validate_mutant_patch(
    *,
    project_root: Path,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
) -> tuple[str, str] | VerifyCheckResult:
    """Read `mutant.patch`, parse its header, and confirm the property is in `instance`."""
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
    return patch_text, property_name


def _apply_patch_to_snapshot(  # noqa: PLR0913  Explicit mutant, snapshot, and applier seam.
    *,
    patch_applier: PatchApplier,
    patch_text: str,
    snapshot: _MutantSnapshot,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
    property_name: str,
) -> VerifyCheckResult | None:
    """Apply `patch_text` inside `snapshot`, returning a `TOOL_ERROR` result on failure."""
    try:
        patch_applier.apply(
            patch_text=patch_text,
            target_root=snapshot.copy_root,
            patch_path=mutant.patch,
            allowed_targets=snapshot.allowed_targets,
        )
    except PatchApplyError as exc:
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            target=property_name,
            detail=f"mutant patch failed to apply ({mutant.patch.as_posix()}): {exc}",
        )
    return None


_PROPERTY_DECL_KINDS = frozenset({"def", "var", "const"})
_IGNORED_IR_KEYS = frozenset({"id", "doc"})
_PROBE_NAME_PREFIX = "smolquint_probe_"
_TUPLED_LAMBDA_PARAM_RE = re.compile(r"quintTupledLambdaParam\d+")


@dataclass(frozen=True)
class _TopLevelDecl:
    """One top-level `def`, `var`, or `const` declaration from Quint `typecheck --out` JSON."""

    module: str
    name: str
    kind: str
    decl_id: int
    decl: dict[str, object]


@dataclass(frozen=True)
class _IndexedTypecheckIr:
    """Indexed non-probe declarations, resolved probes, and `table` from `--out` JSON."""

    defs_by_id: dict[int, _TopLevelDecl]
    defs_by_key: dict[tuple[str, str], _TopLevelDecl]
    probe_targets: dict[tuple[str, str], _TopLevelDecl]
    table: dict[str, dict[str, object]]


def _find_module_brace_offset(source_text: str, main_module: str) -> int | None:
    """Return offset after `module <main_module> {` outside comments and single-line strings."""
    masked = _QUINT_COMMENT_OR_STRING_RE.sub(lambda m: " " * len(m.group(0)), source_text)
    match = re.search(rf"(?<![A-Za-z0-9_:])module\s+{re.escape(main_module)}\s*\{{", masked)
    return None if match is None else match.end()


def _inject_probes_into_snapshot(
    snapshot: _MutantSnapshot,
    probes: Sequence[tuple[str, str]],
    *,
    display_subject: str,
) -> tuple[dict[tuple[str, str], str], dict[str, str]]:
    """Inject numbered probes after `module <main> {`, returning probe map and missing modules."""
    by_module: dict[str, list[tuple[str, str]]] = {}
    for idx, (main_mod, prop_name) in enumerate(probes):
        by_module.setdefault(main_mod, []).append((f"{_PROBE_NAME_PREFIX}{idx}", prop_name))

    reachable = discover_spec_files(snapshot.copy_root, seed_specs=(snapshot.canonical_entry,))
    search_files = (snapshot.canonical_entry, *sorted(reachable - {snapshot.canonical_entry}))
    probe_map: dict[tuple[str, str], str] = {}
    missing_modules: dict[str, str] = {}

    for main_mod, mod_probes in by_module.items():
        snippet = "".join(f" def {name} = {prop}" for name, prop in mod_probes) + " "
        for rel in search_files:
            target = snapshot.copy_root / rel
            try:
                source = target.read_bytes().decode("utf-8")
                offset = _find_module_brace_offset(source, main_mod)
                if offset is None:
                    continue
                target.write_bytes(f"{source[:offset]}{snippet}{source[offset:]}".encode())
            except (OSError, UnicodeDecodeError) as exc:
                raise _CopySetupError(str(exc)) from exc
            for name, prop in mod_probes:
                probe_map[(main_mod, name)] = prop
            break
        else:
            missing_modules[main_mod] = (
                f"module {main_mod!r} was not found in {display_subject} or its imported files"
            )

    return probe_map, missing_modules


def _index_typecheck_ir(
    data: dict[str, object],
    probe_map: Mapping[tuple[str, str], str],
) -> _IndexedTypecheckIr:
    """Index top-level declarations, resolve injected probes via `table`, and exclude only them."""
    decls_by_id: dict[int, _TopLevelDecl] = {}
    defs_by_id: dict[int, _TopLevelDecl] = {}
    defs_by_key: dict[tuple[str, str], _TopLevelDecl] = {}
    probe_expr_ids: list[tuple[str, str, int]] = []

    for module in cast("list[dict[str, object]]", data["modules"]):
        mod_name = cast("str", module["name"])
        for decl in cast("list[dict[str, object]]", module["declarations"]):
            kind = decl.get("kind")
            if kind not in _PROPERTY_DECL_KINDS:
                continue
            decl_name = cast("str", decl["name"])
            prop_name = probe_map.get((mod_name, decl_name))
            if prop_name is not None:
                expr = cast("dict[str, object]", decl["expr"])
                probe_expr_ids.append((mod_name, prop_name, cast("int", expr["id"])))
                continue
            decl_id = cast("int", decl["id"])
            entry = _TopLevelDecl(mod_name, decl_name, kind, decl_id, decl)
            decls_by_id[decl_id] = entry
            if kind == "def":
                defs_by_id[decl_id] = entry
                defs_by_key[(mod_name, decl_name)] = entry

    table = cast("dict[str, dict[str, object]]", data["table"])
    probe_targets: dict[tuple[str, str], _TopLevelDecl] = {}
    for mod_name, prop_name, expr_id in probe_expr_ids:
        resolved = table.get(str(expr_id))
        target = decls_by_id.get(cast("int", resolved["id"])) if resolved is not None else None
        if target is not None:
            probe_targets[(mod_name, prop_name)] = target

    return _IndexedTypecheckIr(defs_by_id, defs_by_key, probe_targets, table)


def _normalize_ir_node(node: object) -> object:
    """Copy a Quint IR subtree without `"id"`/`"doc"` keys or tuple-lambda param id suffixes."""
    if isinstance(node, dict):
        normalized = {
            key: _normalize_ir_node(val)
            for key, val in node.items()
            if key not in _IGNORED_IR_KEYS
        }
        # Quint writes generated names under "name"; string literals sit under "value".
        name = normalized.get("name")
        if isinstance(name, str) and _TUPLED_LAMBDA_PARAM_RE.fullmatch(name):
            normalized["name"] = "quintTupledLambdaParam"
        return normalized
    if isinstance(node, list):
        return [_normalize_ir_node(item) for item in node]
    return node


def _iter_top_level_def_refs(node: object, ir: _IndexedTypecheckIr) -> Iterator[_TopLevelDecl]:
    """Yield top-level `val`/`def` targets referenced inside `node`, strictly via `ir.table`."""
    if isinstance(node, dict):
        node_id = node.get("id")
        entry = ir.table.get(str(node_id)) if isinstance(node_id, int) else None
        target = (
            ir.defs_by_id.get(cast("int", entry["id"]))
            if entry is not None and entry.get("kind") == "def" and entry.get("depth") in (None, 0)
            else None
        )
        if target is not None:
            yield target
        for key in sorted(node):
            yield from _iter_top_level_def_refs(node[key], ir)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_top_level_def_refs(item, ir)


def _top_level_def_changed(
    orig_def: _TopLevelDecl,
    orig_ir: _IndexedTypecheckIr,
    mut_def: _TopLevelDecl,
    mut_ir: _IndexedTypecheckIr,
) -> bool:
    """Return True if `mut_def` changed AST structure or any resolved top-level def binding."""
    if _normalize_ir_node(orig_def.decl) != _normalize_ir_node(mut_def.decl):
        return True
    orig_refs = tuple((d.module, d.name) for d in _iter_top_level_def_refs(orig_def.decl, orig_ir))
    mut_refs = tuple((d.module, d.name) for d in _iter_top_level_def_refs(mut_def.decl, mut_ir))
    return orig_refs != mut_refs


def _check_property_integrity(  # noqa: PLR0913  Explicit original/mutant IR and naming context.
    *,
    orig_ir: _IndexedTypecheckIr,
    mut_ir: _IndexedTypecheckIr,
    main_module: str,
    property_name: str,
    original_spec: Path,
    patch_path: Path,
) -> str | None:
    """Return an error detail if the patch alters `property_name` or any top-level def it uses."""
    orig_prop = orig_ir.probe_targets.get((main_module, property_name))
    if orig_prop is None:
        return (
            f"property {property_name!r} could not be resolved in module {main_module!r} "
            f"of original spec {original_spec.as_posix()!r}"
        )

    mut_prop = mut_ir.probe_targets.get((main_module, property_name))
    if (
        mut_prop is None
        or (mut_prop.module, mut_prop.name, mut_prop.kind)
        != (orig_prop.module, orig_prop.name, orig_prop.kind)
        or (
            orig_prop.kind == "def"
            and _top_level_def_changed(orig_prop, orig_ir, mut_prop, mut_ir)
        )
    ):
        return (
            f"mutant patch {patch_path.as_posix()!r} changes the property it names: "
            f"{property_name!r}"
        )
    if orig_prop.kind != "def":
        return None

    visited_ids: set[int] = {orig_prop.decl_id}
    queue: deque[_TopLevelDecl] = deque([orig_prop])
    while queue:
        current = queue.popleft()
        for dep in _iter_top_level_def_refs(current.decl, orig_ir):
            if dep.decl_id in visited_ids:
                continue
            visited_ids.add(dep.decl_id)
            mut_dep = mut_ir.defs_by_key.get((dep.module, dep.name))
            if mut_dep is None or _top_level_def_changed(dep, orig_ir, mut_dep, mut_ir):
                return (
                    f"mutant patch {patch_path.as_posix()!r} changes {dep.name!r}, "
                    f"which property {property_name!r} uses"
                )
            queue.append(dep)
    return None


def _is_probe_resolution_error(error_text: str | None, probe_props: Sequence[str]) -> bool:
    """Return True if a Quint typecheck error came from resolving an injected property probe."""
    return bool(
        error_text
        and (
            _PROBE_NAME_PREFIX in error_text
            or any(f"Name '{prop}' not found" in error_text for prop in probe_props)
        )
    )


def _format_typecheck_failure(subject: str, tc_result: TypecheckIrResult) -> str:
    """Format a user-facing typecheck error message without losing multi-line explanations."""
    detail = tc_result.error or f"exit {tc_result.returncode}"
    separator = "\n" if "\n" in detail else " "
    return f"{subject} failed quint typecheck:{separator}{detail}"


@dataclass(frozen=True)
class MutantPreflightResult:
    """Outcome of static preflight validation for one configured mutant."""

    check_id: str
    instance: VerifyInstanceConfig
    mutant: VerifyMutantConfig
    property_name: str | None = None
    error: VerifyCheckResult | None = None

    @property
    def passed(self) -> bool:
        """Return True iff the mutant passed static preflight."""
        return self.error is None


@dataclass(frozen=True)
class _PreparedMutant:
    """Header-validated mutant ready for Step 2 with its canonical original spec key."""

    index: int
    instance: VerifyInstanceConfig
    mutant: VerifyMutantConfig
    patch_text: str
    property_name: str
    spec_key: Path


@dataclass(frozen=True)
class _OriginalSpecTarget:
    """One distinct original instance spec and the `(main, property)` probes it needs."""

    spec_key: Path
    display_spec: Path
    timeout_seconds: float
    probes: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _OriginalSpecOutcome:
    """Result of probing and typechecking one distinct original instance spec."""

    ir: _IndexedTypecheckIr | None = None
    error_detail: str | None = None
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    missing_modules: Mapping[str, str] = field(default_factory=dict)


def _finish_preflight_result(
    *,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
    property_name: str | None,
    error: VerifyCheckResult | None,
    elapsed: float,
) -> MutantPreflightResult:
    """Attach `elapsed` duration to a failed preflight result and wrap it."""
    timed_error = None if error is None else replace(error, duration_seconds=elapsed)
    return MutantPreflightResult(
        check_id=mutant_check_id(instance.name, mutant.name),
        instance=instance,
        mutant=mutant,
        property_name=property_name,
        error=timed_error,
    )


def _prepare_preflight_plan(
    project_root: Path,
    instances: Mapping[str, VerifyInstanceConfig],
    mutants: Sequence[VerifyMutantConfig],
    *,
    clock: Callable[[], float],
) -> tuple[
    Path,
    list[MutantPreflightResult | None],
    tuple[_OriginalSpecTarget, ...],
    tuple[_PreparedMutant, ...],
]:
    """Validate mutant headers/membership and build distinct original-spec probe targets."""
    resolved_project = project_root.resolve()
    results: list[MutantPreflightResult | None] = [None] * len(mutants)
    spec_info: dict[Path, tuple[Path, float]] = {}
    spec_probes: dict[Path, dict[tuple[str, str], None]] = {}
    prepared: list[_PreparedMutant] = []

    for idx, mutant in enumerate(mutants):
        instance = instances[mutant.instance]
        started_at = clock()
        loaded = _read_and_validate_mutant_patch(
            project_root=project_root,
            instance=instance,
            mutant=mutant,
        )
        if isinstance(loaded, VerifyCheckResult):
            results[idx] = _finish_preflight_result(
                instance=instance,
                mutant=mutant,
                property_name=loaded.target,
                error=loaded,
                elapsed=round(max(0.0, clock() - started_at), 3),
            )
            continue
        patch_text, property_name = loaded

        resolved_spec = (resolved_project / instance.spec).resolve()
        spec_key = (
            resolved_spec.relative_to(resolved_project)
            if resolved_spec.is_relative_to(resolved_project) and resolved_spec.is_file()
            else instance.spec
        )
        tc_timeout = min(mutant.timeout_seconds, DEFAULT_TYPECHECK_TIMEOUT_SECONDS)
        prev = spec_info.get(spec_key)
        spec_info[spec_key] = (
            (instance.spec, tc_timeout) if prev is None else (prev[0], max(prev[1], tc_timeout))
        )
        spec_probes.setdefault(spec_key, {})[(instance.main, property_name)] = None
        prepared.append(
            _PreparedMutant(idx, instance, mutant, patch_text, property_name, spec_key)
        )

    orig_targets = tuple(
        _OriginalSpecTarget(spec_key, display_spec, timeout, tuple(spec_probes[spec_key]))
        for spec_key, (display_spec, timeout) in spec_info.items()
    )
    return resolved_project, results, orig_targets, tuple(prepared)


async def _typecheck_original_spec(
    target: _OriginalSpecTarget,
    *,
    toolchain: QuintToolchain,
    resolved_project: Path,
    configured_specs: tuple[Path, ...],
    runner: ProcessRunner,
) -> _OriginalSpecOutcome:
    """Typecheck one distinct original spec in a probed disposable copy."""
    try:
        with _mutant_spec_copy(
            resolved_project,
            entry_spec=target.spec_key,
            configured_specs=configured_specs,
        ) as snapshot:
            probe_map, missing_modules = _inject_probes_into_snapshot(
                snapshot,
                target.probes,
                display_subject=f"original spec {target.display_spec.as_posix()!r}",
            )
            if not probe_map:
                return _OriginalSpecOutcome(missing_modules=missing_modules)
            tc_result = await typecheck_spec_ir(
                toolchain=toolchain,
                project_root=snapshot.copy_root,
                spec_relpath=snapshot.canonical_entry,
                runner=runner,
                timeout_seconds=target.timeout_seconds,
            )
    except _CopySetupError as exc:
        return _OriginalSpecOutcome(
            error_detail=f"tool error: temporary spec copy setup failed: {exc}",
        )
    except _CopyCleanupError as exc:
        return _OriginalSpecOutcome(error_detail=f"tool error: {exc}")

    if tc_result.passed and tc_result.data is not None:
        return _OriginalSpecOutcome(
            ir=_index_typecheck_ir(tc_result.data, probe_map),
            missing_modules=missing_modules,
        )
    subject = (
        f"property lookup in original spec {target.display_spec.as_posix()!r}"
        if _is_probe_resolution_error(tc_result.error, tuple(probe_map.values()))
        else f"original spec {target.display_spec.as_posix()!r}"
    )
    return _OriginalSpecOutcome(
        error_detail=_format_typecheck_failure(subject, tc_result),
        returncode=tc_result.returncode,
        stdout=tc_result.stdout,
        stderr=tc_result.stderr,
        missing_modules=missing_modules,
    )


def _evaluate_mutant_ir(
    *,
    prep: _PreparedMutant,
    orig_ir: _IndexedTypecheckIr,
    mut_probe_map: Mapping[tuple[str, str], str],
    tc_result: TypecheckIrResult,
) -> VerifyCheckResult | None:
    """Classify mutant typecheck failure or AST property-integrity violation."""
    if not tc_result.passed or tc_result.data is None:
        return replace(
            _make_mutant_error(
                instance=prep.instance,
                mutant=prep.mutant,
                target=prep.property_name,
                detail=_format_typecheck_failure(
                    f"mutant patch {prep.mutant.patch.as_posix()!r}",
                    tc_result,
                ),
            ),
            returncode=tc_result.returncode,
            stdout=tc_result.stdout,
            stderr=tc_result.stderr,
        )
    try:
        integrity_error = _check_property_integrity(
            orig_ir=orig_ir,
            mut_ir=_index_typecheck_ir(tc_result.data, mut_probe_map),
            main_module=prep.instance.main,
            property_name=prep.property_name,
            original_spec=prep.instance.spec,
            patch_path=prep.mutant.patch,
        )
    except RecursionError:
        integrity_error = (
            f"tool error: property {prep.property_name!r}, or a definition it uses, is nested "
            f"too deeply to compare with mutant patch {prep.mutant.patch.as_posix()!r}"
        )
    if integrity_error is not None:
        return _make_mutant_error(
            instance=prep.instance,
            mutant=prep.mutant,
            target=prep.property_name,
            detail=integrity_error,
        )
    return None


def _original_failure_for_mutant(
    prep: _PreparedMutant,
    original: _OriginalSpecOutcome,
) -> VerifyCheckResult | None:
    """Return a `TOOL_ERROR` result if Step 1 failed for `prep`'s original spec or main module."""
    missing = original.missing_modules.get(prep.instance.main)
    detail = missing or original.error_detail
    if detail is None:
        return None
    err = _make_mutant_error(
        instance=prep.instance,
        mutant=prep.mutant,
        target=prep.property_name,
        detail=detail,
    )
    if missing is not None:
        return err
    return replace(
        err,
        returncode=original.returncode,
        stdout=original.stdout,
        stderr=original.stderr,
    )


async def _preflight_one_mutant(  # noqa: PLR0913  Explicit seams, original outcome, and clock.
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    prep: _PreparedMutant,
    runner: ProcessRunner,
    patch_applier: PatchApplier,
    configured_specs: tuple[Path, ...],
    original: _OriginalSpecOutcome,
    clock: Callable[[], float],
) -> MutantPreflightResult:
    """Run one mutant's preflight inside its limiter slot without entering `check_context`."""
    started_at = clock()

    def _err(detail: str) -> VerifyCheckResult:
        return _make_mutant_error(
            instance=prep.instance,
            mutant=prep.mutant,
            target=prep.property_name,
            detail=detail,
        )

    orig_err = _original_failure_for_mutant(prep, original)
    if orig_err is not None:
        return _finish_preflight_result(
            instance=prep.instance,
            mutant=prep.mutant,
            property_name=prep.property_name,
            error=orig_err,
            elapsed=round(max(0.0, clock() - started_at), 3),
        )

    error: VerifyCheckResult | None = None
    tc_result: TypecheckIrResult | None = None
    probe_map: dict[tuple[str, str], str] = {}
    try:
        with _mutant_spec_copy(
            project_root,
            entry_spec=prep.instance.spec,
            configured_specs=configured_specs,
        ) as snapshot:
            error = _apply_patch_to_snapshot(
                patch_applier=patch_applier,
                patch_text=prep.patch_text,
                snapshot=snapshot,
                instance=prep.instance,
                mutant=prep.mutant,
                property_name=prep.property_name,
            )
            if error is None and not _snapshot_changed(snapshot):
                error = _err(
                    f"mutant patch {prep.mutant.patch.as_posix()!r} made no changes "
                    "to the copied spec files (no-op patch)"
                )
            if error is None:
                probe_map, missing_mut = _inject_probes_into_snapshot(
                    snapshot,
                    ((prep.instance.main, prep.property_name),),
                    display_subject=(
                        f"patched copy for mutant patch {prep.mutant.patch.as_posix()!r}"
                    ),
                )
                if prep.instance.main in missing_mut:
                    error = _err(missing_mut[prep.instance.main])
            if error is None:
                tc_result = await typecheck_spec_ir(
                    toolchain=toolchain,
                    project_root=snapshot.copy_root,
                    spec_relpath=snapshot.canonical_entry,
                    runner=runner,
                    timeout_seconds=min(
                        prep.mutant.timeout_seconds,
                        DEFAULT_TYPECHECK_TIMEOUT_SECONDS,
                    ),
                )
    except _CopySetupError as exc:
        error = _err(f"tool error: temporary spec copy setup failed: {exc}")
    except _CopyCleanupError as exc:
        error = _err(f"tool error: {exc}")

    if error is None:
        assert original.ir is not None  # noqa: S101  Original succeeded when `error_detail` is None.
        assert tc_result is not None  # noqa: S101  Mutant typecheck runs whenever copy/apply ok.
        error = _evaluate_mutant_ir(
            prep=prep,
            orig_ir=original.ir,
            mut_probe_map=probe_map,
            tc_result=tc_result,
        )

    return _finish_preflight_result(
        instance=prep.instance,
        mutant=prep.mutant,
        property_name=prep.property_name,
        error=error,
        elapsed=round(max(0.0, clock() - started_at), 3),
    )


async def preflight_mutants(  # noqa: PLR0913  Explicit injected seams and concurrency cap.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instances: Mapping[str, VerifyInstanceConfig],
    mutants: Sequence[VerifyMutantConfig],
    runner: ProcessRunner,
    patch_applier: PatchApplier,
    configured_specs: tuple[Path, ...] = (),
    clock: Callable[[], float] = time.monotonic,
    max_concurrency: int = DEFAULT_PREFLIGHT_CONCURRENCY,
) -> tuple[MutantPreflightResult, ...]:
    """Run static preflight over all configured mutants, returning results in config order."""
    if not mutants:
        return ()

    quint_toolchain = QuintToolchain(
        binary=toolchain.quint_binary,
        quint_home=toolchain.quint_home,
    )
    resolved_project, results, orig_targets, prepared = _prepare_preflight_plan(
        project_root,
        instances,
        mutants,
        clock=clock,
    )
    limiter = anyio.CapacityLimiter(max_concurrency)
    orig_outcomes: dict[Path, _OriginalSpecOutcome] = {}

    async def _run_original(target: _OriginalSpecTarget) -> None:
        async with limiter:
            orig_outcomes[target.spec_key] = await _typecheck_original_spec(
                target,
                toolchain=quint_toolchain,
                resolved_project=resolved_project,
                configured_specs=configured_specs,
                runner=runner,
            )

    async with anyio.create_task_group() as tg:
        for target in orig_targets:
            tg.start_soon(_run_original, target)

    async def _run_mutant(prep: _PreparedMutant) -> None:
        async with limiter:
            results[prep.index] = await _preflight_one_mutant(
                toolchain=quint_toolchain,
                project_root=project_root,
                prep=prep,
                runner=runner,
                patch_applier=patch_applier,
                configured_specs=configured_specs,
                original=orig_outcomes[prep.spec_key],
                clock=clock,
            )

    async with anyio.create_task_group() as tg:
        for prep in prepared:
            tg.start_soon(_run_mutant, prep)

    return tuple(res for res in results if res is not None)


async def _verify_mutant_body(  # noqa: PLR0913  Explicit injected seams match `verify_mutant`.
    *,
    check_id: str,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
    runner: ProcessRunner,
    port_allocator: PortAllocator,
    patch_applier: PatchApplier,
    configured_specs: tuple[Path, ...],
    command_ctx: CommandContext | None,
    clock: Callable[[], float],
) -> VerifyCheckResult:
    """Execute mutant patch loading, temp snapshot, verification, and outcome classification."""
    loaded = _read_and_validate_mutant_patch(
        project_root=project_root,
        instance=instance,
        mutant=mutant,
    )
    if isinstance(loaded, VerifyCheckResult):
        return loaded
    patch_text, property_name = loaded

    try:
        with _mutant_spec_copy(
            project_root,
            entry_spec=instance.spec,
            configured_specs=configured_specs,
        ) as snapshot:
            apply_error = _apply_patch_to_snapshot(
                patch_applier=patch_applier,
                patch_text=patch_text,
                snapshot=snapshot,
                instance=instance,
                mutant=mutant,
                property_name=property_name,
            )
            if apply_error is not None:
                return apply_error

            single_prop_instance = replace(
                instance,
                spec=snapshot.canonical_entry,
                invariants=(property_name,),
                timeout_seconds=mutant.timeout_seconds,
                pass_shards=DEFAULT_VERIFY_PASS_SHARDS,
            )
            raw_result = await run_verify_check(
                toolchain=toolchain,
                project_root=snapshot.copy_root,
                check=instance_check_spec(single_prop_instance, check_id=check_id),
                runner=runner,
                port_allocator=port_allocator,
                command_ctx=command_ctx,
                clock=clock,
            )
    except _CopySetupError as exc:
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            target=property_name,
            detail=f"tool error: temporary spec copy setup failed: {exc}",
        )
    except _CopyCleanupError as exc:
        return _make_mutant_error(
            instance=instance,
            mutant=mutant,
            target=property_name,
            detail=f"tool error: {exc}",
        )

    assert raw_result.raw_status is not None  # noqa: S101  Executed mutant check sets raw_status.
    outcome, detail = classify_mutant_outcome(
        raw_result.raw_status,
        has_trace=raw_result.has_trace,
        property_name=property_name,
        raw_detail=raw_result.detail,
    )
    return VerifyCheckResult(
        check_id=check_id,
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


async def verify_mutant(  # noqa: PLR0913  Explicit injected seams match `verify_instance`.
    *,
    toolchain: VerifyToolchain,
    project_root: Path,
    instance: VerifyInstanceConfig,
    mutant: VerifyMutantConfig,
    runner: ProcessRunner,
    port_allocator: PortAllocator,
    patch_applier: PatchApplier,
    configured_specs: tuple[Path, ...] = (),
    command_ctx: CommandContext | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> VerifyCheckResult:
    """Verify one configured mutant patch on a disposable copy of the project specs."""
    check_id = mutant_check_id(instance.name, mutant.name)
    ctx_cm = (
        command_ctx.check_context(check_id)
        if command_ctx is not None
        else contextlib.nullcontext()
    )
    with ctx_cm:
        started_at = clock()
        result = await _verify_mutant_body(
            check_id=check_id,
            toolchain=toolchain,
            project_root=project_root,
            instance=instance,
            mutant=mutant,
            runner=runner,
            port_allocator=port_allocator,
            patch_applier=patch_applier,
            configured_specs=configured_specs,
            command_ctx=command_ctx,
            clock=clock,
        )
        return replace(result, duration_seconds=round(max(0.0, clock() - started_at), 3))
