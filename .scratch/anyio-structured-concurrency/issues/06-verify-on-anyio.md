# 06: `verify` on anyio: owned Apalache server, supervision task group, canary, witness, mutants, split and join

**What to build:** Move `smolquint verify`, `verify --part N/M` and `verify join` onto the command boundary and the async runner. Making `run_verify_check` async forces the whole verify family async at once, so this is the largest ticket; you may run sub-workers inside it. Each attempt's Apalache server is an `async with` owned process group. The two supervision polling loops in `verify.py` become a task group under the check's deadline scope: the Quint waiter, the server-exit watcher and the periodic port re-check are sibling tasks, and the first to finish cancels the rest. Port-collision retry is kept. Canary, witness and mutant checks run through the same engine. On a signal the receiver task records the signal and the active check id, then cancels the command scope; exit 3 and the "interrupted by SIGx during check_id" message are unchanged. On cancellation the boundary removes a partial receipt, replacing `is_cancellation_pending`. Mutant restore stays synchronous so it cannot be interrupted. Tickets 04 and 05 run in parallel and also touch `cli.py`, the Allium spec and the allowlists: keep your edits to verify's parts.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record, using only the number reserved for this ticket: 0024 for 01, 0025 for 07, 0026 for 02, 0027 for 03, 0028 for 04, 0029 for 05, 0030 for 06 and 0031 for 08, because sibling tickets run in parallel.

**Blocked by:** 03 (Command boundary and check)

**Status:** ready-for-agent

- [x] `verify`, `verify --part` and `verify join` run async end to end through the command boundary
- [x] Each attempt's Apalache server is an `async with` owned group; the supervision loops are a task group under the check's deadline scope; port retry still works
- [x] Canary, witness and mutant checks run through the same async engine; mutant restore stays synchronous and is covered by a test that cancels mid-check
- [x] On cancellation the receipt is removed by the boundary, and exit 3 with the 'interrupted by SIGx during check_id' message is unchanged
- [x] A real signal delivered while the last check of a `--part` run is finishing (after the tool exits, before the receipt is written) leaves no receipt and exits 3; the command calls the boundary's `settle_signals()` (ticket 03) before the receipt write and renders inside the boundary
- [x] The real-signal verify, canary, mutant and split tests pass on both backends
- [x] `just live` passes on Linux in this ticket's environment (the coordinator reruns it on macOS)
- [x] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [x] The PR body maps every removed or rewritten test to the test that replaces it
