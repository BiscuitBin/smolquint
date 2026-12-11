# 08: Contract: delete the sync runner and signal machinery, and empty the allowlists

**What to build:** Finish the migration by deleting the old forms. Remove the synchronous `SubprocessRunner` and its fake, `CancellationError`'s signal-handler path, `_CANCELLATION`, `cancellation_scope`, `cancellation_check_context`, `defer_cancellation`, `is_cancellation_pending`, the main-thread guards, `_forward_signals_to_group`, and any remaining `to_thread` cache bridges. Rename the async runner to the plain seam name if that reads better, and say so in the PR. Empty the banned-API and AST-gate legacy allowlists. Mark decision 0015's status as amended by 0024 and 0025. Add the concurrency rules contributors must follow to AGENTS.md and CONTRIBUTING.md (short: cite decision 0024).

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record, using only the number reserved for this ticket: 0024 for 01, 0025 for 07, 0026 for 02, 0027 for 03, 0028 for 04, 0029 for 05, 0030 for 06 and 0031 for 08, because sibling tickets run in parallel.

**Blocked by:** 07 (Cache and downloads)

**Status:** ready-for-agent

- [ ] The synchronous runner, its fake, the global cancellation state and helpers, the main-thread guards and the `to_thread` cache bridges are deleted
- [ ] The banned-API legacy allowlist in `ruff.toml` and the AST gate's allowlist are empty, and `just check` passes
- [ ] Decision 0015's status names 0024 and 0025; AGENTS.md and CONTRIBUTING.md state the concurrency rules for contributors
- [ ] `just live` passes on Linux in this ticket's environment (the coordinator reruns it on macOS)
- [ ] The PR reports test count and coverage against the baseline of 626 tests at 97.91%, and the runtime of each CI gate leg per backend against the 56-70 s baseline per leg
- [ ] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [ ] The PR body maps every removed or rewritten test to the test that replaces it
