# 16: Support line-offset matching in unified diff mutant patch applier

**What to build:** Allow `UnifiedDiffPatchApplier` to apply exact-context unified diff hunks at shifted line numbers (matching `git apply` with zero context fuzz), instead of requiring every hunk to match at its literal `old_start` line number. In the pachinko acceptance run (ticket 11), 12 of 18 real mutant patches failed with `PatchApplyError` (`TOOL_ERROR`) because earlier model edits shifted lines by `-1` to `-33` (including `qm05-zero-pull-batch.patch`, whose hunk header starts past EOF) even though every hunk's context lines matched verbatim at a unique position.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Keep zero context fuzz (never drop or ignore context lines) and keep patch application pure-Python behind the `PatchApplier` seam.

**Blocked by:** 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [x] Exact-context hunks at shifted line offsets (positive, negative, and `old_start` past current EOF) apply cleanly when a unique monotonic non-overlapping match exists
- [x] A hunk whose context matches at its declared `old_start` still applies there, even if the same context also occurs elsewhere (today's behaviour). The offset search runs only when the declared line does not match, and fails with `PatchApplyError` (`TOOL_ERROR`) if it finds more than one candidate position
- [x] Modified or missing context lines, and overlapping or out-of-order hunks, still fail with `PatchApplyError` (`TOOL_ERROR`)
- [ ] All 18 mutant patches from pachinko's `quint-spec` branch apply cleanly without re-cutting (MANAGER TO RUN)
- [x] Offline tests cover positive offsets, negative offsets, past-EOF `old_start`, multi-hunk shifted diffs, ambiguity rejection, and zero-fuzz rejection
