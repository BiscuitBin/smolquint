# 0021: Canary and witness checks in `smolquint verify`

## Status

Accepted — amended by [decision 0028](0028-canary-before-instance-pass.md): each instance's canary now runs before its invariant pass (and pass shards) and skips them when the canary does not hold

## Context

Model checking with Apalache can pass vacuously: an unsatisfiable `init` action or overly constrained transition relation causes every invariant to report `status == "ok"` even though no real traces were explored, and invariants alone do not prove that key target states are ever reachable. Ticket 08 adds canary and witness checks to `smolquint verify` on top of the explicit config and result model from [decision 0019](0019-explicit-verify-config.md) and the directly owned Apalache server lifecycle and exit codes from [decision 0020](0020-verify-lifecycle-and-exit-codes.md).

Four design choices need an explicit contract:

1. **Configuration shape without naming conventions:** How `smolquint.toml` declares each instance's canary and optional witnesses without scanning Quint source files for symbol prefixes.
2. **Single-property Quint invocations:** How `quint verify` is invoked so Quint 0.35.0's `--out` JSON attributes a canary violation or witness observation to the exact property targeted ([decision 0011](0011-quint-java-apalache-toolchain.md)).
3. **Strict pass/fail/tool-error classification:** Preventing deadlocks, missing traces, unreached or mismatched `reached` lists, and tool/type/backend failures from ever counting as a passing canary or witness.
4. **Result model and execution lifecycle:** Extending `VerifyCheckResult` and `VerifyReport` without breaking ticket 09 (mutants) or ticket 10 (split CI receipts).

## Decision

- **Explicit `canary` (required) and `witnesses` (optional) on `[[verify.instances]]`:**
  - Every `[[verify.instances]]` entry in `smolquint.toml` (`schema_version = 1`) requires `canary = "<quint_identifier>"` and accepts an optional `witnesses = ["<quint_identifier>", ...]` list (defaulting to `[]`).
  - Both `canary` and each entry in `witnesses` use the same Quint identifier validator as `main`/`init`/`step`/`invariants` (simple or `::`-qualified identifiers only; literals such as `true`/`false`, keywords, expressions, wildcards, and flags are rejected).
  - Config validation rejects duplicate entries in `witnesses` and rejects declaring the same symbol in both `canary` and `invariants` (since an invariant must hold while a canary must fail).
  - `smolquint init` generates a starter `specs/counter.qnt` with `canary_counter_moves` (`count < 1`) and `reached_three` (`count == 3`) and wires both into the starter `[[verify.instances]]` entry so `init` followed by `verify` passes out of the box.
- **One property flag per canary and witness run, reusing the owned-server lifecycle:**
  - For each instance, `smolquint verify` executes the instance invariant check, then its canary check, then each configured witness check in declared order without aborting early on failure.
  - Each check runs independently through the shared `_run_verify_check` engine (its own directly owned pinned Apalache server, fresh loopback port with bounded single-deadline retries, TCP ownership supervision, isolated temporary workspace/`--out` path, and deferred-cancellation process-group teardown).
  - `run_verify` pre-installs and links **both** `rust-evaluator-<version>` (via `ensure_project_quint_home`) and `apalache-dist-<version>` into the project's managed `QUINT_HOME`, because Quint 0.35.0 invokes the Rust evaluator during `--observation` witness runs (and would otherwise attempt a runtime network download when `verify` runs before `check`).
  - Each canary runs with exactly one property flag: `--invariant=<canary>` (no other invariants, no `--observation`).
  - Each witness runs with `--no-invariant` and exactly one property flag: `--observation=<witness>` (matching [decision 0011](0011-quint-java-apalache-toolchain.md) `E5`).
- **Uniform check-kind result model and deterministic check IDs:**
  - Extend `VerifyCheckKind` with `CANARY = "canary"` and `WITNESS = "witness"` without reshaping `VerifyCheckResult` or `VerifyReport`.
  - Deterministic check IDs: `canary:<instance>:<canary>` (`target = <canary>`, `invariants = (<canary>,)`) and `witness:<instance>:<witness>` (`target = <witness>`, `invariants = ()`).
- **Strict outcome classification and reporting:**
  - **Canary (`classify_canary_outcome`):**
    - `HELD` (pass) **only** when `raw_status == VIOLATION` (exit `1`, `stage == "verifying"`, `status == "violation"`, `message == "found a counterexample"`) **and** `trace` is a non-empty list where every element is a valid non-empty state record (rejecting `[null]`, `[{}]`, or mixed valid/invalid trace lists as `TOOL_ERROR`).
    - `VIOLATED` (exit `1`) when `raw_status == OK` (canary held instead of failing; instance may be vacuous) or `raw_status == DEADLOCK` (deadlock never satisfies a canary).
    - `TOOL_ERROR` (exit `3`) on any invalid/missing/empty trace, unexpected status (`OBSERVED`/`NOT_OBSERVED`), type/argument error (such as an undefined canary symbol), Apalache backend failure, missing/malformed `--out`, timeout (including crossing the monotonic deadline during the final TCP ownership probe), signal, launch failure, or server failure.
  - **Witness (`classify_witness_outcome`):**
    - `HELD` (pass) **only** when `raw_status == OBSERVED` (exit `0`, `stage == "verifying"`, `status == "observed"`) **and** the witness's own name appears in `reached`.
    - `VIOLATED` (exit `1`) when `raw_status == NOT_OBSERVED` or `raw_status == DEADLOCK`.
    - `TOOL_ERROR` (exit `3`) when `raw_status == OBSERVED` omits the witness's own name from `reached`, on unexpected statuses (`OK`/`VIOLATION`), or on any tool/type/backend/server/timeout (including post-probe deadline expiry)/signal/setup failure.
  - CLI output names every failing check ID (`canary:<instance>:<canary>` or `witness:<instance>:<witness>`) and prints the specific reason why it failed, and cancellation carries both the active `check_id` and signal name through cleanup before printing them and exiting `3`, preserving exit `0` (all held), `1` (any violation, zero tool errors), `2` (CLI usage), and `3` (any tool/config/install/interruption error, taking precedence over violations).

## Consequences

- Vacuous verification instances cannot pass silently because every `[[verify.instances]]` entry must declare a canary that produces a verified counterexample with a non-empty trace.
- Reachability assumptions are checked explicitly via configured witnesses rather than naming conventions, and every failure names the exact canary or witness and its cause.
- Existing `smolquint.toml` files without `[verify]` (check-only projects) remain valid; projects with `[[verify.instances]]` must add an explicit `canary` field on each instance.
- Running each canary and witness against its own short-lived Apalache server adds JVM startup overhead per check in exchange for complete isolation, zero cross-check state leakage, and direct shardability for split CI receipts (ticket 10). Revisit server pooling within a single worker only if live verification latency becomes a bottleneck.
