# 17: Partition an instance's invariants across pass shards

**What to build:** Add optional property-level sharding (for example `pass_shards = N` on `[[verify.instances]]` in `smolquint.toml`) so a large invariant list can be deterministically split into multiple Apalache checks without duplicating instance definitions or breaking mutant attachment. In the pachinko acceptance run (ticket 11), `pachinko_walk` has 36 invariants at `max_steps = 5`; unsharded, `instance:pachinko_walk` timed out after `7200 s` on a 2-CPU Linux `x86_64` host, whereas pachinko's `verify.txt` sets `pass-shards=10` so the pass is cut into ten 3–4 invariant shards that run as separate CI jobs. On the acceptance host only shard 1 was timed (`1108 s`); pachinko's joined CI run verified all ten shards (`verified in 5918 s: 1 instance, 36 properties, 10 witnesses, 18 mutants, 48 runs, 12 receipts`, recorded in pachinko's `.scratch/quint-model/QM18-ci-one-job-per-part.md`).

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Keep configuration explicit in `smolquint.toml` (no naming-convention discovery).

**Blocked by:** 07 (Verify one instance with Apalache), 08 (Canary and witness checks), 10 (Split verify across CI jobs), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [ ] `[[verify.instances]]` accepts an optional integer `pass_shards` (default `1`; config validation rejects `< 1` or `> len(invariants)`)
- [ ] Configured invariants are partitioned deterministically into `pass_shards` disjoint non-empty checks with stable check IDs, so every invariant runs in exactly one shard
- [ ] `[[verify.mutants]]` continues to reference the logical instance name and validates its header property against the instance's full invariant list
- [ ] Split CI execution (`smolquint verify --part N/M` and join from ticket 10) distributes pass shards across CI jobs and proves every shard ran and held
- [ ] Offline tests cover sharding validation, deterministic partitioning, check IDs, mutant attachment, and receipt joining
