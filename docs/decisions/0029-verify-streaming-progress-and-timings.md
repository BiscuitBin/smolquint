# 0029: Stream per-check verify progress, elapsed timings, and receipt durations

## Status

Accepted — amends [decision 0023](0023-split-verify-and-ci-receipts.md) and [decision 0028](0028-canary-before-instance-pass.md)

## Context

`smolquint verify` previously buffered every `VerifyCheckResult` until the entire command finished and emitted no elapsed timings. On large models such as `pachinko_walk` (`docs/examples/pachinko/README.md`), operators saw zero output for over two hours and could not track progress or identify slow checks, nor see which checks had already finished when interrupting a run with `SIGINT` or `SIGTERM`.

Streaming output and reporting durations required explicit contracts for:

1. Per-check line and summary formatting (including duration precision and unit thresholds).
2. Whether the summary reports total wall-clock time or the sum of per-check durations.
3. How `SKIPPED` checks (from [decision 0028](0028-canary-before-instance-pass.md)) appear in CLI output, `VerifyCheckResult.to_dict()`, and split receipts.
4. Whether per-check durations belong in split receipts (`smolquint.split`), whether `RECEIPT_SCHEMA_VERSION` changes, and what `smolquint verify join` displays.

## Decision

- **Streaming per-check output and interruption behaviour:**
  - `run_verify` (both unsplit and `--part N/M`) and `verify_instance_checks` accept a synchronous `on_check_complete` callback invoked once per check immediately upon completion, before the next check starts. Printing stays synchronous in the CLI (`typer.echo`, which flushes on every call), and the event loop is still entered only through `run_command` ([decision 0024](0024-structured-concurrency-on-anyio.md)).
  - Split runs (`--part N/M --receipt PATH`) stream check lines in the exact same way as unsplit runs, printing `Wrote receipt <path>` between the last check line and the summary line.
  - Stdout/stderr routing and exit codes (`0` held, `1` violated, `2` usage, `3` tool/config/install/receipt/interruption error) stay unchanged: `HELD` lines go to stdout, and `VIOLATED`, `TOOL_ERROR`, and `SKIPPED` lines plus indented details go to stderr.
  - On `SIGINT` or `SIGTERM` (and `SIGHUP`), every check that completed before the signal arrived has already been printed before the existing `Error: Verification interrupted by <SIG>[ during <check>].` message prints to stderr; the command exits `3`, writes no receipt, emits no summary, and prints nothing extra during cancellation.
- **Check line format, `SKIPPED` display, and shared duration formatter:**
  - Append `in <dur>` (preceded by a space) after the check label for `HELD`, `VIOLATED`, and `TOOL_ERROR`, keeping the line prefix and indented detail lines unchanged (for example `HELD instance:counter_non_negative (specs/counter.qnt :: counter) in 4.2s`).
  - Leave `SKIPPED` lines unchanged with no time appended (`SKIPPED <check_id> (<spec> :: <main>)`).
  - Use one shared duration formatter (`format_duration`) for both check lines and `verify` summaries:
    - Under 60 s: one decimal place (`4.2s`, `0.0s`, `59.9s`). Values that round to `60.0` at one decimal roll over into the `>= 60 s` format (`1m 00s`).
    - From 60 s to under 1 h: rounded whole seconds with zero-padded seconds (`1m 05s`, `19m 36s`). Values that round to `3600` roll over into the `>= 1 h` format (`1h 00m 00s`).
    - From 1 h: zero-padded minutes and seconds (`2h 02m 22s`).
- **Wall-clock summary and per-check monotonic measurement:**
  - Measure each executed check (`instance`, `canary`, `witness`, `mutant`) with a monotonic clock (`time.monotonic`, injectable on `Runtime` for deterministic offline tests) and record `duration_seconds` rounded to 3 decimal places on `VerifyCheckResult` and in `VerifyCheckResult.to_dict()`.
  - Record `duration_seconds = None` (`null` in `to_dict()` and JSON receipts) on `SKIPPED` checks.
  - Measure total wall-clock elapsed time of the entire `run_verify` invocation (including toolchain installation) on `VerifyReport.duration_seconds`, and place it after the check count in the summary line while leaving the counts tail and conditional `, N skipped` suffix unchanged:
    - Unsplit: `Verified 3 check(s) in 1m 05s: 3 held, 0 violated, 0 tool error(s).`
    - Split: `Verified part 1/2 (2 check(s)) in 41.3s: 2 held, 0 violated, 0 tool error(s).`
- **Split receipts (schema version 2, no bump) and `verify join`:**
  - Add `"duration_seconds"` (non-negative finite float rounded to 3 decimals, or `null` on skipped checks) to `_CHECK_KEYS` in `smolquint.split` while keeping `RECEIPT_SCHEMA_VERSION = 2` (no schema bump, since `smolquint` is unreleased).
  - Do not add fallback/tolerance code for older unreleased receipts; only current `schema_version = 2` receipts matching the current shape (including `duration_seconds`) are replaced by `--receipt` preflight. Stale receipts from earlier builds (`schema_version = 1` or pre-change `schema_version = 2` missing `duration_seconds`) are refused with exit `3` and left untouched (superseding [decision 0028](0028-canary-before-instance-pass.md)'s schema-1 cleanup rule), and `verify join` continues to reject unknown keys and unsupported schema versions.
  - Enforce `duration_seconds is None` in the skipped-check shape validator (`_validate_skipped_check_shape`) and require a non-null non-negative finite number on every non-skipped receipt check.
  - `smolquint verify join` prints each non-skipped check's recorded time from the receipt (appending `in <dur>` after the check label) and omits the time on `SKIPPED` lines; the `verify join` summary line remains unchanged with no total elapsed time.

## Consequences

- Operators and CI logs see real-time per-check verdicts and timings as checks complete, including partial progress before a `SIGINT`/`SIGTERM` cancellation.
- The `verify` summary reflects full wall-clock cost (including cold-cache tool installation), while per-check lines isolate individual Apalache run times.
- Split CI jobs preserve per-check timings in receipts so `smolquint verify join` surfaces slow checks across parts without changing the join summary or bumping the receipt schema before release.
- Any stale receipt from an earlier unreleased build (`schema_version = 1` or pre-change `schema_version = 2` without `duration_seconds`) is refused and left untouched rather than accepted or replaced; remove such files manually if reusing an old path.
