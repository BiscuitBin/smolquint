# 19: Stream per-check progress and elapsed timings during `smolquint verify`

**What to build:** Emit each verification check's result and elapsed duration as soon as it completes during `smolquint verify` (and include total elapsed duration in the summary line), rather than buffering every result until the entire command finishes. In the pachinko acceptance run (ticket 11), `smolquint verify` produced zero stdout/stderr output for over two hours until all 30 checks finished, making it hard to track progress or identify slow checks, whereas pachinko's `verify-quint.sh` streams one timed line per check as it completes.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 07 (Verify one instance with Apalache), 08 (Canary and witness checks), 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [ ] `VerifyCheckResult` records each check's elapsed duration in seconds and includes it in `to_dict()`
- [ ] `smolquint verify` streams each `HELD` / `VIOLATED` / `TOOL_ERROR` line with its elapsed time as soon as that check completes, followed by the summary with total elapsed time
- [ ] On `SIGINT` or `SIGTERM`, already-completed checks have been reported before the cancellation message prints and the command exits `3`
- [ ] Split-verify receipts (ticket 10, decision 0023) handle the new duration field: either bump the receipt `schema_version` or keep durations out of receipts, and `verify join` still rejects unknown fields; a split-run and join round-trip test covers it
- [ ] Offline CLI and unit tests verify streaming output, duration reporting, and unchanged exit codes (`0`, `1`, `3`)
