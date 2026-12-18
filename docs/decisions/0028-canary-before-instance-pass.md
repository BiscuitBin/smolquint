# 0028: Run each instance's canary before its invariant pass

## Status

Draft (pending maintainer rulings on skip behaviour, skipped-pass reporting, and split ordering) — amends [decision 0021](0021-canary-and-witness-checks.md)

## Context

In [decision 0021](0021-canary-and-witness-checks.md), `smolquint verify` executed each configured `[[verify.instances]]` entry in the order: instance invariant pass (expanded into `pass_shards` shard checks under [decision 0027](0027-instance-pass-sharding.md)), then canary, then witnesses.

During the pachinko acceptance run (`docs/examples/pachinko/README.md`), the unsharded `instance:pachinko_walk` invariant pass ran for two hours before `canary:pachinko_walk:Canary` ran (~50 s). When an `init` action is vacuous or a transition relation is broken, running the fast canary after a multi-hour invariant pass wastes hours of wall time before surfacing an obvious modeling defect.

Three policy choices remain open for maintainer ruling before this record is finalized:

- **TODO (ruling 1 — skip behaviour):** Whether a failed canary (`VIOLATED` or `TOOL_ERROR`) skips that instance's invariant pass and pass shards (and whether witnesses are affected), or whether all configured checks still run.
- **TODO (ruling 2 — skipped-pass representation):** If skipping is ruled, how a skipped pass (or skipped shards) appears in `VerifyReport`, CLI output, exit codes, and split-verify receipts (and `smolquint verify join`).
- **TODO (ruling 3 — split-run ordering):** Whether `--part N/M` gets canary-before-pass order within a part by changing `plan_verify_checks`'s `_KIND_RANK` sort (which moves checks between parts) or only by running each part's assigned canaries before its assigned passes without changing part assignment.

## Decision

- **Unsplit execution order (`verify_instance_checks`):** For each `[[verify.instances]]` entry, `smolquint verify` runs `canary:<instance>:<canary>` first, before `instance:<instance>` (and before every pass shard `instance:<instance>:shard-<k>-of-<n>` when `pass_shards > 1`). Configured `witness:<instance>:<witness>` checks keep their place after the instance pass (or shards).
- **Strict classification and exit codes unchanged:** Canary, instance, witness, and mutant classification rules ([decision 0020](0020-verify-lifecycle-and-exit-codes.md), [decision 0021](0021-canary-and-witness-checks.md), [decision 0022](0022-mutant-checks-and-patch-seam.md)) and exit codes (`0` held, `1` violated with zero tool errors, `2` CLI usage, `3` tool/config/install/interruption error) remain unchanged.
- **Failed-canary skip behaviour:** **TODO (maintainer ruling 1 & 2):** Document whether a failed canary skips the instance pass/shards and, if so, the exact report, CLI, exit-code, and receipt contract.
- **Split-verify ordering scope:** Under `--part N/M`, an instance's canary and its invariant pass (or pass shards) may be assigned to different parts that execute concurrently across CI jobs; therefore the canary-before-pass ordering guarantee holds **only within a single part**. **TODO (maintainer ruling 3):** Record whether intra-part canary-first order comes from changing `_KIND_RANK` in `plan_verify_checks` or from reordering execution within each selected part.

## Consequences

- In unsplit runs, vacuous or broken instances fail fast on the canary check before spending time on the invariant pass or its shards.
- Existing check IDs, `config_hash` values, and strict pass/fail/tool-error classification for passing configs remain unchanged.
- **TODO (post-ruling):** Update consequences once maintainer rulings 1–3 are recorded.
