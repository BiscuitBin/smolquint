# 0028: Run each instance's canary before its invariant pass

## Status

Accepted — amends [decision 0021](0021-canary-and-witness-checks.md) and [decision 0023](0023-split-verify-and-ci-receipts.md); amended by [decision 0029](0029-verify-streaming-progress-and-timings.md): executed check lines and `verify` summaries include elapsed durations, skipped checks record `duration_seconds = null` in `to_dict()` and schema-2 receipts with no time on `SKIPPED` lines, and the preflight rule removing stale `schema_version = 1` receipts is superseded (only current schema-2 receipts are replaced)

## Context

In [decision 0021](0021-canary-and-witness-checks.md), `smolquint verify` executed each configured `[[verify.instances]]` entry in the order: instance invariant pass (expanded into `pass_shards` shard checks under [decision 0027](0027-instance-pass-sharding.md)), then canary, then witnesses.

During the pachinko acceptance run (`docs/examples/pachinko/README.md`), the unsharded `instance:pachinko_walk` invariant pass ran for two hours before `canary:pachinko_walk:Canary` ran (~50 s). When an `init` action is vacuous or a transition relation is broken, running the fast canary after a multi-hour invariant pass wastes hours of wall time before surfacing an obvious modeling defect.

Three design questions follow from putting canaries first:

1. **Skipping on a failed canary:** Whether a failed canary (`violated` or `tool_error`) skips that instance's invariant pass and pass shards (and whether witnesses or mutants are affected).
2. **Skipped-check representation and receipts:** How a skipped pass appears in `VerifyReport`, CLI output, exit codes, split receipts, and `smolquint verify join`.
3. **Split-run ordering:** Whether `--part N/M` gets canary-first ordering by changing `plan_verify_checks` (moving checks between parts) or only by reordering execution within each part.

## Decision

- **Canary-first execution and failed-canary skipping (R1):**
  - For each `[[verify.instances]]` entry in an unsplit run (`verify_instance_checks`), `smolquint verify` executes `canary:<instance>:<canary>` before `instance:<instance>` (and before every pass shard `instance:<instance>:shard-<k>-of-<n>` when `pass_shards > 1`), keeping configured `witness:<instance>:<witness>` checks after them and `[[verify.mutants]]` unchanged.
  - When an instance's canary outcome is not `held` (`violated` or `tool_error`), `smolquint` skips that instance's invariant pass and every pass shard of that instance that would run later in the same process (an unsplit run, or the same `--part N/M` invocation) without starting Apalache or Quint. Witnesses and mutants still run.
- **Skipped-check record, CLI output, and exit codes (R2):**
  - Add `VerifyOutcome.SKIPPED = "skipped"` and allow `VerifyCheckResult.raw_status` to be `None` only for skipped checks.
  - Record each skipped pass or shard as `kind = "instance"` with its normal `check_id` and `invariants`, `outcome = "skipped"`, `raw_status = null`, `target = null`, `returncode = null`, `port = null`, `attempts = 0`, `has_trace = false`, `witness_reached = null`, and a non-empty `detail` naming the canary and its outcome (for example `skipped: canary 'X' did not hold (violated)`).
  - Skipped checks contribute nothing to overall `outcome` or `exit_code` in `VerifyReport` and `VerifyJoinReport`: a violated canary still exits `1`, a tool-errored canary still exits `3`, and a passing config exits `0`.
  - CLI output prints `SKIPPED <label>` to stderr with the indented `detail` underneath (never falling through to `TOOL_ERROR`). Both verify and join summary lines append `, N skipped` only when `N > 0`, so passing configs keep the exact same summary line, check IDs, part assignments, and exit codes (while per-check lines follow the new canary-first execution order, printing `HELD canary:...` before `HELD instance:...` in unsplit runs and within each part).
- **Receipt schema version 2 and offline join validation (R2):**
  - Bump `RECEIPT_SCHEMA_VERSION` from `1` to `2` because receipts can now carry `outcome = "skipped"`, `raw_status = null`, and `attempts = 0`. Preflight (`prepare_receipt_output_path`) still recognizes and removes an existing regular `schema_version = 1` receipt at `--receipt PATH` so upgrading `smolquint` does not break reruns reusing the same path, while `load_verify_receipt` and `smolquint verify join` require `schema_version = 2`.
  - Receipt loading (`load_verify_receipt`) allows `attempts = 0` and `raw_status = null` **only** on skipped checks and accepts a skipped check only when `kind = "instance"`, `raw_status = null`, `target = null`, `returncode = null`, `port = null`, `attempts = 0`, `has_trace = false`, `witness_reached = null`, and `detail` is a non-empty string.
  - Offline join (`smolquint verify join`) adds a `JOIN_ERROR` (exit `3`) for any skipped check unless its `kind` is `"instance"` **and** the same receipt holds that instance's canary **and** that canary's outcome is not `"held"`.
  - `smolquint verify join` continues to print joined checks in canonical plan order (`_KIND_RANK` has `instance` before `canary`), so a joined report lists a `SKIPPED` instance pass above its failed canary. This is intentional and recorded rather than changed.
- **Split-run ordering without moving checks between parts (R3):**
  - Keep `plan_verify_checks`, `_KIND_RANK`, and `select_verify_part` unchanged so no check moves between parts across releases.
  - Inside `run_verify`, each `--part N/M` invocation executes its selected `canary` checks before its selected `instance` passes while keeping `witness` and `mutant` checks in their relative order. `smolquint verify join` continues to verify part membership rather than execution order.
  - Because a canary and its instance pass (or pass shards) may land in different parts running concurrently across CI jobs, both the canary-before-pass ordering guarantee and failed-canary skipping hold **only within one part**.

## Consequences

- Vacuous or broken models fail fast on the canary check in seconds instead of spending hours on the invariant pass or its shards before surfacing the defect.
- Passing configs keep identical check IDs, part assignments, `config_hash` values, strict classification, summary lines, and exit codes (`0`, `1`, `3`), while per-check lines follow the new canary-first execution order (`HELD canary:...` before `HELD instance:...` in unsplit runs and within each part).
- Bumping `RECEIPT_SCHEMA_VERSION` to `2` cleanly rejects schema-1 receipts from older releases rather than mixing incompatible validation rules across a split CI join.
- In split CI runs where an instance's canary and pass shards land in separate parts, those parts still run concurrently without cross-job coordination; revisit only if a workflow ever introduces a separate canary gate job ahead of the matrix.
