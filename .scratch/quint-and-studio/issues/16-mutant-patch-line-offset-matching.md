# 16: Support line-offset matching in unified diff mutant patch applier

**What to build:** Allow `UnifiedDiffPatchApplier` to apply exact-context unified diff hunks at shifted line numbers (matching `git apply` with zero context fuzz), instead of requiring every hunk to match at its literal `old_start` line number. In the pachinko acceptance run (ticket 11), 12 of 18 real mutant patches failed with `PatchApplyError` (`TOOL_ERROR`) because earlier model edits shifted lines by `-1` to `-33` (including `qm05-zero-pull-batch.patch`, whose hunk header starts past EOF) even though every hunk's context lines matched verbatim at a unique position.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Keep zero context fuzz (never drop or ignore context lines) and keep patch application pure-Python behind the `PatchApplier` seam.

**Blocked by:** 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** done

- [x] Exact-context hunks at shifted line offsets (positive, negative, and `old_start` past current EOF) apply cleanly when a unique monotonic non-overlapping match exists
- [x] A hunk whose context matches at its declared `old_start` still applies there, even if the same context also occurs elsewhere (today's behaviour). The offset search runs only when the declared line does not match, and fails with `PatchApplyError` (`TOOL_ERROR`) if it finds more than one candidate position
- [x] Modified or missing context lines, and overlapping or out-of-order hunks, still fail with `PatchApplyError` (`TOOL_ERROR`)
- [x] All 18 mutant patches from pachinko's `quint-spec` branch apply cleanly without re-cutting
- [x] Offline tests cover positive offsets, negative offsets, past-EOF `old_start`, multi-hunk shifted diffs, ambiguity rejection, and zero-fuzz rejection

## Hand-back

**What changed:** `UnifiedDiffPatchApplier` tries each hunk at its declared line first, and otherwise searches the rest of the file, from the end of the previous hunk, for exactly one position where every old line matches. It refuses ambiguity and never drops context. Once a hunk in a file has moved, later hunks in that file must match uniquely, and a zero-context insertion after a move is refused. The new-side range check still uses the declared numbers. Recorded in [decision 0026](../../../docs/decisions/0026-mutant-patch-line-offset-matching.md), which amends 0022, and in the Allium spec.

**Acceptance probe:** pachinko `quint-spec` at `fe3f5d378c5200324b102e98a1e2d71d56858283` (ticket 11's pin; the branch has since moved on and re-cut its patches).

- Before (`main`, before this branch): 6 of 18 applied. 12 failed with `PatchApplyError` (11 "does not match the spec file", `qm05-zero-pull-batch` "is out of range").
- After: all 18 apply, and each patched file is byte-identical to what `git apply` (zero fuzz) produces at the pin. The shifts were `-1`, `-10`, `-30`, `-32` and `-33`; `qm05-zero-pull-batch` declares line 1615 in a 1591-line file and lands at 1585. Apalache was not rerun on the 12 mutants.

**Maintainer rulings (2026-12-17):**

- Ambiguity counts only candidates at or after the end of the previous hunk in the same file.
- The search has no distance limit.
- After a review finding: once a hunk moves, later hunks in that file lose the declared-line shortcut, and zero-context insertions are refused. Without this, a later hunk could silently mutate a different identical block that had moved onto its stale declared line; `git apply` has the same gap.
- A shifted hunk with the old-side `\ No newline at end of file` marker is refused as ambiguous when its old lines also occur earlier. This is recorded as a known limit in decision 0026, not fixed.

**Review:** one Codex `gpt-6-astra` read and one `/code-review` (medium), then a scoped Astra re-read of the fix commit, which found nothing.

- Fixed, by the ruling above: wrong copy of a repeated block after an earlier hunk moved; zero-context insertion after a move landing at its stale line; a zero-context insertion after a shifted final-line hunk skipping the EOF-newline check.
- Rebutted: a zero-context insertion declared past EOF is refused, which fails closed.
- Known limits: the no-newline-marker ambiguity above. On `main` and on this branch, an unshifted zero-context insertion after a hunk that ends on an unterminated last line skips the EOF-newline check. That predates this ticket and needs hand-written `-U0` patches.
