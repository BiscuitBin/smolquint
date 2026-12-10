# 17: Partition an instance's invariants across pass shards

**What to build:** Add optional property-level sharding (for example `pass_shards = N` on `[[verify.instances]]` in `smolquint.toml`) so a large invariant list can be deterministically split into multiple Apalache checks without duplicating instance definitions or breaking mutant attachment. In the pachinko acceptance run (ticket 11), `pachinko_walk` has 36 invariants at `max_steps = 5`; unsharded, `instance:pachinko_walk` timed out after `7200 s` on a 2-CPU Linux `x86_64` host, whereas pachinko's `verify.txt` sets `pass-shards=10` so each 3–4 invariant shard finishes in ~`1108 s` (~18.5 minutes) and distributes across CI jobs.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Keep configuration explicit in `smolquint.toml` (no naming-convention discovery).

**Blocked by:** 07 (Verify one instance with Apalache), 08 (Canary and witness checks), 10 (Split verify across CI jobs), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [ ] `[[verify.instances]]` accepts an optional integer `pass_shards` (default `1`; config validation rejects `< 1` or `> len(invariants)`)
- [ ] Configured invariants are partitioned deterministically into `pass_shards` disjoint non-empty checks with stable check IDs, so every invariant runs in exactly one shard
- [ ] `[[verify.mutants]]` continues to reference the logical instance name and validates its header property against the instance's full invariant list
- [ ] Split CI execution (`smolquint verify --part N/M` and join from ticket 10) distributes pass shards across CI jobs and proves every shard ran and held
- [ ] Offline tests cover sharding validation, deterministic partitioning, check IDs, mutant attachment, and receipt joining
