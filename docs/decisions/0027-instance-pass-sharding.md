# 0027: Instance pass sharding (`pass_shards`)

## Status

Accepted — extends [decision 0019](0019-explicit-verify-config.md) and [decision 0023](0023-split-verify-and-ci-receipts.md)

## Context

`smolquint verify` checks an instance's entire `invariants` list in one Apalache run, which can exceed single-job time budgets on large models (such as `pachinko_walk` with 36 invariants at `max_steps = 5`) even under `--part N/M` splitting. Duplicating `[[verify.instances]]` tables by hand would repeat configuration, rerun canaries and witnesses, and break `[[verify.mutants]]` attachment ([decision 0022](0022-mutant-checks-and-patch-seam.md)).

## Decision

- **Config key:** Add optional integer `pass_shards` on `[[verify.instances]]` (default `1`); reject booleans, non-integers, values `< 1`, and values `> len(invariants)` at config load time (`ConfigError`).
- **Round-robin partitioning:** Assign invariants in configured order so 1-based position `j` goes to shard `((j - 1) mod n) + 1`, i.e. shard `k` checks `invariants[k - 1 :: n]` (disjoint, non-empty, matching `pachinko`).
- **Check IDs:** Keep `instance:<name>` when `pass_shards` is absent or `1`. For `n > 1`, use `instance:<name>:shard-<k>-of-<n>` with `k` zero-padded to `len(str(n))` (e.g. `shard-1-of-4`, `shard-01-of-10` .. `shard-10-of-10`). Including `n` mirrors `pachinko`'s `pass-3of10` and makes shard-count changes explicit, while zero-padding keeps `plan_verify_checks`'s string sort in numeric order (`shard-02-of-10` before `shard-10-of-10`).
- **Receipts and `config_hash`:** Keep `RECEIPT_SCHEMA_VERSION = 1` with no schema change. In `compute_config_hash`, add nothing when `pass_shards` is absent or `1` (keeping `sorted(invariants)` so unsharded hashes do not move); when `pass_shards > 1`, include `pass_shards` and the ordered `invariants` list so changing shard count or invariant order invalidates stale receipts.
- **Offline join:** Carry each shard's `invariants` on `PlannedVerifyCheck`, and validate `VerifyCheckKind.INSTANCE` receipt entries against their planned shard invariants rather than the full list.
- **Mutants:** Keep `[[verify.mutants]]` referencing the logical instance name and validating `# property:` against the instance's full `invariants` list, resetting `pass_shards = 1` on the single-property mutant execution copy.
- **Unsplit runs:** Run the same shard checks and shard IDs in unsplit `smolquint verify` (`verify_instance_checks`) as in `--part N/M`, so unsplit `--receipt` runs join cleanly and unsharded configs stay unchanged.

## Consequences

- Large invariant suites split across parallel CI parts via one config key without duplicating instance definitions or breaking mutant attachment.
- Unsharded configs (`pass_shards` absent or `1`) keep identical check IDs, `config_hash`, receipts, and CLI output; on sharded instances, reordering `invariants` intentionally changes shard membership and `config_hash`.
- Each shard runs against its own short-lived Apalache server, keeping shards isolated and distributable across `--part N/M`.
