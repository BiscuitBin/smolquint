# 0026: Exact-context line-offset matching in `UnifiedDiffPatchApplier`

## Status

Accepted — amends the patch-application rules in [decision 0022](0022-mutant-checks-and-patch-seam.md)

## Context

[Decision 0022](0022-mutant-checks-and-patch-seam.md) introduced the pure-Python `UnifiedDiffPatchApplier` requiring every hunk to match at its literal declared `old_start` line number. In real projects, routine edits elsewhere in a Quint spec shift line numbers for existing mutant patches (for example by `-1` to `-33` lines, or pushing a tail hunk's declared `old_start` past the current end of file) even though every context and removed line in each hunk still matches verbatim at a unique position. Requiring exact line numbers forced maintainers to re-cut untouched mutant patches after unrelated edits.

At the same time, mutant checks must remain strict, pure-Python, cross-platform, and deterministic: we must never silently drop context lines (fuzz), apply an ambiguous hunk to the wrong copy of repeated code, or depend on external `patch` or `git` binaries.

## Decision

- **Declared position first before any move, zero carried offset:** For each hunk in a file diff before any hunk in that file has landed away from its declared position, first check its own declared position in the current text (`old_start_idx + delta`, where `delta` is the net line delta from earlier hunks in the same diff, with no offset carried between hunks). If that position is at or after the previous hunk's applied end, within bounds, and every old line (context and removed lines) matches verbatim, apply the hunk there — even if identical lines also appear elsewhere in the file.
- **Unique exact search once a hunk mismatches or moves:** When the declared position does not match (including when `old_start` is past the current EOF), search the remainder of the file from the end of where the previous hunk landed (`prev_applied_end`) to the end of the file, with no distance limit, for positions where all `old_lines` match verbatim (never dropping or ignoring context lines):
  - Exactly one candidate in `[prev_applied_end, len(lines) - old_count]`: apply the hunk at that position.
  - More than one candidate in that range: fail with `PatchApplyError` (`TOOL_ERROR`, exit `3`) rather than guessing the nearest match as `git apply` does. A duplicate copy earlier in the file (before `prev_applied_end`) is outside the monotonic search range and does not make a later hunk ambiguous.
  - Zero candidates: fail with `PatchApplyError` (`TOOL_ERROR`, exit `3`).
  - Once any hunk in a file lands away from its declared position (`start_idx != declared_start_idx`), every later hunk in that same file skips the declared-position shortcut and must have a unique match at or after `prev_applied_end`. This prevents a shifted file from letting a later hunk silently mutate a different identical block that moved onto its stale declared line.
- **Hunk ordering, declared ranges, zero-context insertions, and EOF validation:**
  - Keep declared hunk ordering (`old_start_idx >= prev_old_end`) and the declared new-side range check (`hunk.new_start == expected_new_start` from declared numbers and net `delta`) unchanged so malformed diff headers are still rejected.
  - Drive slice replacement, monotonic non-overlapping placement (`prev_applied_end = start_idx + len(new_lines)`), and EOF-newline validation (`is_final_eof`) from the actual position found.
  - Pure-insertion hunks with `old_count == 0` (such as `-U0` insertions) have no old lines to search for: they apply at their declared position within `[prev_applied_end, len(lines)]` before any hunk has moved, and fail with `PatchApplyError` if out of range or if any earlier hunk in the file has already moved.

## Consequences

- Mutant patches survive unrelated line insertions and deletions earlier in a spec file without re-cutting, including multi-hunk patches with independent per-hunk shifts and hunks whose declared `old_start` now lies past EOF.
- Zero context fuzz, post-move uniqueness enforcement, and ambiguity refusal preserve safety: edited context, overlapping or reordered hunks, zero-context insertions after a move, and duplicated blocks after the previous hunk still fail loudly as `TOOL_ERROR` (exit `3`).
- Unlike `git apply`, ambiguous shifted hunks are refused instead of picking the nearest candidate; if a spec legitimately repeats an identical hunk context after a prior hunk and shifts, the maintainer must re-cut that patch with more context or updated line numbers.
- **Known limit (EOF no-newline marker):** A shifted hunk carrying the old-side `\ No newline at end of file` marker is refused as ambiguous when its old lines also occur earlier at or after the previous hunk, even though `git apply` would apply it at EOF because only the EOF occurrence lacks a trailing newline.
