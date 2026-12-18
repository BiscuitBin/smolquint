# 19: Stream per-check progress and elapsed timings during `smolquint verify`

**What to build:** Emit each verification check's result and elapsed duration as soon as it completes during `smolquint verify` (and include total elapsed duration in the summary line), rather than buffering every result until the entire command finishes. In the pachinko acceptance run (ticket 11), `smolquint verify` produced zero stdout/stderr output for over two hours until all 30 checks finished, making it hard to track progress or identify slow checks, whereas pachinko's `verify-quint.sh` streams one timed line per check as it completes.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 07 (Verify one instance with Apalache), 08 (Canary and witness checks), 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** done

- [x] `VerifyCheckResult` records each check's elapsed duration in seconds and includes it in `to_dict()`
- [x] `smolquint verify` streams each `HELD` / `VIOLATED` / `TOOL_ERROR` line with its elapsed time as soon as that check completes, followed by the summary with total elapsed time
- [x] On `SIGINT` or `SIGTERM`, already-completed checks have been reported before the cancellation message prints and the command exits `3`
- [x] Split-verify receipts (ticket 10, decision 0023) handle the new duration field: either bump the receipt `schema_version` or keep durations out of receipts, and `verify join` still rejects unknown fields; a split-run and join round-trip test covers it
- [x] Offline CLI and unit tests verify streaming output, duration reporting, and unchanged exit codes (`0`, `1`, `3`)

## Hand-back

**What changed:** `smolquint verify` prints each check's line as soon as that check finishes. `run_verify` calls a small synchronous callback per result, in both unsplit runs and `--part` runs. `HELD`, `VIOLATED` and `TOOL_ERROR` lines end with `in <time>`; the line start, the detail lines and the stdout/stderr routing are unchanged. The summary shows the wall-clock time of the whole run after the count, for example `Verified 3 check(s) in 7.9s: ...` and `Verified part 1/2 (2 check(s)) in 6.3s: ...`. `VerifyCheckResult.duration_seconds` is measured with a monotonic clock, rounded to 3 decimals and included in `to_dict()`, and is `null` for skipped checks. Receipt schema 2 now requires `duration_seconds` on every check, with no schema bump. `verify join` prints each check's time from its receipt, keeps its summary unchanged, and still rejects unknown fields. A receipt left at the `--receipt` path by an earlier build (schema 1, or schema 2 without the field) is now refused with exit 3 instead of being replaced. Recorded in [decision 0029](../../../docs/decisions/0029-verify-streaming-progress-and-timings.md) (amends 0023 and 0028), the Allium spec, `README.md`, `docs/split-verify-ci.md` and the pachinko example README.

**Maintainer rulings (2026-12-17):**

- Check lines end with `in 4.2s`, so the line start and greps such as `^HELD instance:` are unchanged. `SKIPPED` lines show no time.
- One time format for lines and summary: one decimal under a minute (`4.2s`), then whole seconds (`1m 05s`, `19m 36s`, `2h 02m 22s`).
- The summary total is the wall clock of the whole run, including tool install, placed after the count. The `verify join` summary gets no total.
- `duration_seconds` goes into schema 2 receipts without a bump, because schema 2 was never released. There is no tolerance code for older receipts that lack the field; refusing them is an accepted cost.
- Split parts stream the same way, and `Wrote receipt <path>` stays between the last check line and the summary.
- On `SIGINT` or `SIGTERM`, nothing new prints during cancellation and there is no summary.

**Evidence (real tools, `smolquint init` starter project, output piped as in CI):**

- Unsplit run, each line time-stamped as it arrived: canary at 22:06:05.56 (`in 2.9s`), instance at 22:06:07.66 (`in 2.3s`), witness at 22:06:10.00 (`in 2.3s`), then `Verified 3 check(s) in 7.9s: 3 held, 0 violated, 0 tool error(s).` Exit 0.
- `SIGINT` sent 0.5 s after the first line: `HELD canary:counter_non_negative:canary_counter_moves (specs/counter.qnt :: counter) in 2.6s` on stdout, then `Error: Verification interrupted by SIGINT during instance:counter_non_negative.` on stderr. Exit 3, and no Quint or Apalache process was left running.
- `--part 1/2` and `--part 2/2` with `--receipt` streamed their lines, printed `Wrote receipt rN.json`, then `Verified part 1/2 (2 check(s)) in 6.3s: ...` and `Verified part 2/2 (1 check(s)) in 3.0s: ...`. Each receipt check carries `duration_seconds` (for example `3.108`). `verify join r1.json r2.json` printed the three lines with their receipt times, then `Joined 2 receipt(s), 3/3 check(s): 3 held, 0 violated, 0 tool error(s), 0 join error(s).` Exit 0.

**Review:** one Codex `gpt-6-astra` read and one `/code-review` (medium), then a scoped Astra re-read of each fix commit.

- Both, fixed: a receipt whose `duration_seconds` was a huge JSON integer raised `OverflowError`, crashing `verify join` (exit 1) and `--receipt` preflight; it is now a receipt error (join exit 3), with a test.
- Both, fixed: once `duration_seconds` became a required key, a real schema 1 receipt could no longer be parsed. The schema 1 cleanup was dead code, but decisions 0023 and 0028, `docs/split-verify-ci.md` and a test still claimed it worked. The dead path is removed, the docs and decision statuses say stale receipts are refused, and the test now checks that a real schema 1 receipt is refused and left untouched.
- Re-reads of both fix commits: confirmed, no new findings.
- Left as is (out of date since ticket 20, outside this ticket): the schema 1 mentions in `CHANGELOG.md`, decision 0027 and a comment in `tests/test_pass_sharding.py`.
