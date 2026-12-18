# 0027: Instance pass sharding (`pass_shards`)

## Status

Accepted — extends [decision 0019](0019-explicit-verify-config.md) and [decision 0023](0023-split-verify-and-ci-receipts.md)

## Context

`smolquint verify` checks every invariant configured on a `[[verify.instances]]` entry in a single Apalache invocation ([decision 0019](0019-explicit-verify-config.md), [decision 0020](0020-verify-lifecycle-and-exit-codes.md)), and `smolquint verify --part N/M` distributes whole checks across CI jobs ([decision 0023](0023-split-verify-and-ci-receipts.md)). For large models with dozens of invariants (such as `pachinko_walk` with 36 invariants at `max_steps = 5`), checking all invariants in one Apalache run can exceed single-job time budgets even when split CI is enabled, because the entire instance pass is one indivisible check.

Duplicating `[[verify.instances]]` tables by hand to split an invariant list would duplicate `spec`/`main`/`init`/`step`/`max_steps`/`canary`/`witnesses`, run redundant canaries and witnesses, and break `[[verify.mutants]]` attachment (each mutant names one logical instance and validates its `# property:` header against that instance's full invariant list per [decision 0022](0022-mutant-checks-and-patch-seam.md)).

## Decision

- **Optional `pass_shards` key on `[[verify.instances]]`:**
  - Add an optional integer `pass_shards` to `[[verify.instances]]` in `smolquint.toml` (`schema_version = 1`), defaulting to `1`.
  - Validate strictly at config load time (`ConfigError`): reject booleans, non-integers (floats, strings, lists), values `< 1`, and values `> len(invariants)` so every shard is guaranteed non-empty.
- **Deterministic round-robin partitioning in configured order:**
  - Partition `instance.invariants` across `n = instance.pass_shards` shards by round-robin index in configured order: invariant at 1-based position `j` goes to 1-based shard `((j - 1) mod n) + 1`, so shard `k` receives `invariants[k - 1 :: n]`.
  - This produces `n` pairwise-disjoint, non-empty subsets whose sizes differ by at most one, preserves configured order within each shard, ensures every invariant runs in exactly one shard, and matches `pachinko`'s existing `pass-shards` split.
- **Check IDs (`TODO-ID`):**
  - When `pass_shards` is absent or `1`, keep the exact existing check ID `instance:<name>` (`VerifyCheckKind.INSTANCE`) and unchanged single-check behaviour, receipts, and CLI output.
  - When `pass_shards = n > 1`, emit `n` `VerifyCheckKind.INSTANCE` checks with stable check IDs built by a single helper (`instance_shard_check_id` in `smolquint.verify`) of the form `instance:<name>:<TODO-ID>` with the 1-based shard index zero-padded to the decimal width of `n`, so lexicographical sorting in `plan_verify_checks` preserves numeric shard order when `n >= 10`. (`TODO-ID`: finalize the exact shard segment text once the maintainer ruling lands.)
- **Receipts (`schema_version = 1`), `config_hash`, and offline join:**
  - Keep `RECEIPT_SCHEMA_VERSION = 1` with no receipt schema change: every `VerifyCheckResult` already records `check_id`, `kind = "instance"`, `instance = <logical name>`, and its checked `invariants` list.
  - In `compute_config_hash`:
    - When `pass_shards` is absent or `1`, add nothing to the instance hash payload and keep `sorted(inst.invariants)`, so existing unsharded `config_hash` values do not move and remain invariant-order-independent.
    - When `pass_shards > 1`, include `"pass_shards": inst.pass_shards` and replace `"invariants"` with the ordered `list(inst.invariants)` in that instance's hash payload, so changing `pass_shards` or reordering invariants (which changes shard membership) invalidates stale receipts.
  - Carry each shard's `invariants` tuple on `PlannedVerifyCheck` and validate `VerifyCheckKind.INSTANCE` receipt entries in `verify join` against `planned.invariants` (rejecting wrong-shard, full-list, or duplicate invariant lists) rather than the instance's full list.
  - Run the same shard check IDs and shard invariant subsets in both split runs (`verify --part N/M --receipt`) and unsplit runs (`verify` / `verify --receipt`), so unsplit receipts also join cleanly offline.
- **Logical instance identity and mutants:**
  - `[[verify.mutants]]` continues to reference the logical instance name (`instance = "<name>"`) and validate `# property:` against the instance's full `invariants` list (both at runtime and during `verify join`).
  - When `verify_mutant` builds its single-property `VerifyInstanceConfig` copy for the temporary spec snapshot, it resets `pass_shards = 1` so mutant runs never inherit sharding or violate `pass_shards <= len(invariants)`.
  - Canary and witness checks run once per logical instance (not per shard), and CLI/join summaries continue reporting total `check(s)` rather than counting shards as separate instances.

## Consequences

- Large invariant suites split across parallel CI workers via a single `pass_shards = N` setting without duplicating instance config or breaking mutant attachment.
- Configs without `pass_shards` (or with `pass_shards = 1`) are completely unaffected: same check IDs, same `config_hash`, same `schema_version = 1` receipts, and same CLI output.
- Because round-robin partitioning depends on configured invariant order when `pass_shards > 1`, reordering `invariants` in `smolquint.toml` on a sharded instance intentionally changes shard membership and `config_hash`, while unsharded instances remain order-independent.
- Each pass shard runs against its own short-lived Apalache server (just like canaries, witnesses, and mutants), keeping every shard isolated and independently distributable across `--part N/M`.
