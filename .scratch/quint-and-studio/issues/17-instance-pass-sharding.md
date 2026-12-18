# 17: Partition an instance's invariants across pass shards

**What to build:** Add optional property-level sharding (for example `pass_shards = N` on `[[verify.instances]]` in `smolquint.toml`) so a large invariant list can be deterministically split into multiple Apalache checks without duplicating instance definitions or breaking mutant attachment. In the pachinko acceptance run (ticket 11), `pachinko_walk` has 36 invariants at `max_steps = 5`; unsharded, `instance:pachinko_walk` timed out after `7200 s` on a 2-CPU Linux `x86_64` host, whereas pachinko's `verify.txt` sets `pass-shards=10` so the pass is cut into ten 3–4 invariant shards that run as separate CI jobs. On the acceptance host only shard 1 was timed (`1108 s`); pachinko's joined CI run verified all ten shards (`verified in 5918 s: 1 instance, 36 properties, 10 witnesses, 18 mutants, 48 runs, 12 receipts`, recorded in pachinko's `.scratch/quint-model/QM18-ci-one-job-per-part.md`).

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Keep configuration explicit in `smolquint.toml` (no naming-convention discovery).

**Blocked by:** 07 (Verify one instance with Apalache), 08 (Canary and witness checks), 10 (Split verify across CI jobs), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** done

- [x] `[[verify.instances]]` accepts an optional integer `pass_shards` (default `1`; config validation rejects `< 1` or `> len(invariants)`)
- [x] Configured invariants are partitioned deterministically into `pass_shards` disjoint non-empty checks with stable check IDs, so every invariant runs in exactly one shard
- [x] `[[verify.mutants]]` continues to reference the logical instance name and validates its header property against the instance's full invariant list
- [x] Split CI execution (`smolquint verify --part N/M` and join from ticket 10) distributes pass shards across CI jobs and proves every shard ran and held
- [x] Offline tests cover sharding validation, deterministic partitioning, check IDs, mutant attachment, and receipt joining

## Hand-back

**What changed:** `[[verify.instances]]` takes an optional integer `pass_shards` (default 1; booleans, non-integers, values below 1 and values above the number of invariants are config errors). With `pass_shards = n > 1`, `plan_verify_checks` and the unsplit `verify` both run the instance pass as n checks, shard k checking `invariants[k-1::n]`, so split and unsplit receipts carry the same shard checks and both join. Without `pass_shards`, or with 1, the check ID, config hash, receipts and output are unchanged. The receipt schema is unchanged. When n > 1 the config hash adds `pass_shards` and the ordered invariant list, and `verify join` checks each shard check's recorded invariants against its planned shard. Mutants still name the logical instance, validate their property against the full list, and never shard. Recorded in [decision 0027](../../../docs/decisions/0027-instance-pass-sharding.md), the Allium spec, `docs/split-verify-ci.md` (where CI jobs are now called parts, not shards) and the pachinko example (`pass_shards = 10` on `pachinko_walk`).

**Acceptance comparison:** pachinko `quint-spec` at `fe3f5d378c5200324b102e98a1e2d71d56858283`. Its `quint/pachinko.qnt` was parsed with smolquint's pinned Quint, and pachinko's own `scripts/verify-quint-model.py` `lists` and `cut properties 10` cut its 36 properties. smolquint's ten planned shards for the example config (`instance:pachinko_walk:shard-01-of-10` to `shard-10-of-10`, sizes 4,4,4,4,4,4,3,3,3,3) are identical to that cut, shard for shard and in order. No Apalache run of a smolquint shard was made, by the maintainer's choice, so the pachinko README's results table still records the unsharded ticket 11 run.

**Maintainer rulings (2026-12-17):**

- Partition round-robin in configured order, as pachinko does. Contiguous chunks would not reproduce pachinko's shards.
- Shard check ID `instance:<name>:shard-<k>-of-<n>`, with k zero-padded to the width of n (`shard-1-of-4`, `shard-01-of-10`), and `instance:<name>` when `pass_shards` is absent or 1. Chosen after prior-art research by an independent agy (`gemini-4-carbon-high`) and separate reviews by Codex (`gpt-6-astra`) and Claude, which all recommended it: it carries the count, as pachinko's `pass-3of10` does, and the padding keeps the planner's string sort in numeric order.
- In `docs/split-verify-ci.md`, "shard" is reworded to "part" where it meant a CI `--part` job. Decision 0023 is unchanged.
- No real Apalache run of a shard.
- `verify join` now requires an instance check's recorded invariants to match its planned list by length as well as by set, for unsharded instances too. Only a hand-edited receipt that repeats an invariant name is affected (it joined on `main`; it is now a join error). The maintainer kept the stricter check.

**Review:** one Codex `gpt-6-astra` read and one `/code-review` (medium), then a scoped Astra re-read of the first fix commit; the manager checked the second, spec-only fix against the code and the spec gate.

- `/code-review`: no findings.
- Astra, fixed: the Allium spec's formal verify rules still created one `instance:<name>` result per instance. The re-read of that fix found the rules gave every shard the instance's single expected status, so a mix of held and violated shards could not be expressed. Each shard now has its own expected status. Both were spec-only; the code already behaved this way.
