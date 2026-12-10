# Pachinko `verify` acceptance example

This example records the acceptance test of `smolquint verify` against [`BiscuitBin/pachinko`](https://github.com/BiscuitBin/pachinko) on branch `quint-spec` (commit `fe3f5d378c5200324b102e98a1e2d71d56858283`, 2026-12-09).

[smolquint.toml](smolquint.toml) declares every instance, invariant, canary, witness, and mutant checked by pachinko's `quint/verify.txt` (`pachinko_walk max-steps=5`, `pachinko_walk pass-shards=10`), `quint/pachinko.qnt` (1 instance, 36 properties, 1 canary, 10 witnesses), and `quint/mutants/*.patch` (18 mutants).

## Test environment

- **Host:** Linux `x86_64` (Ubuntu 24.04), **2 vCPUs** (`Intel(R) Xeon(R) CPU @ 2.30GHz`, 1 thread per core), 7.8 GiB RAM.
- **`smolquint` toolchain:** `smolquint` from `ticket/11-reproduce-pachinko-verify-results` (based on `1b897b4cab185f4734810b07c672b26a4bdfd91a`), Quint `0.35.0` standalone binary, Rust evaluator `v0.8.0`, Eclipse Temurin `jdk-21.0.13.1+2` JRE, Apalache `0.62.4`. Warm per-user cache (`~/.cache/smolquint`; initial cold-cache download + starter smoke took `38 s`).
- **`pachinko` toolchain:** `just verify-quint-part` (`scripts/verify-quint.sh` + `scripts/verify-quint-model.py`), Quint `0.34.0` on Node `24.22.3`, Rust evaluator `v0.8.0`, conda-forge OpenJDK `21.0.13.1`, Apalache `0.62.4` (pre-installed via `pixi install --frozen`, `just install-quint`, `just install-apalache`, `just install-quint-evaluator`).
- Runs were executed sequentially with zero competing workloads so timings are uncontested.

## Result comparison

`smolquint check` passed on `quint/pachinko.qnt` (`PASS quint/pachinko.qnt`, matching `just check-quint`).

`smolquint verify` ran all 30 configured checks and exited `3` (`17 held, 0 violated, 13 tool error(s)`). Every check that ran to completion matched pachinko; the 13 tool errors stem from two concrete gaps filed as follow-up tickets ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md) and [ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md)).

### Instance, canary, and witnesses

| Check | Target / scope | Pachinko (`verify-quint`) | `smolquint verify` | Match? | Notes |
| --- | --- | --- | --- | --- | --- |
| `instance:pachinko_walk` | 36 invariants, `max_steps=5` | Held across 10 shards (`pass-shards=10` in `verify.txt`; `pass-1of10` verified in `1108 s`) | `TOOL_ERROR` (timed out at `7200 s`) | Difference explained | Reached State 5, transition #9, invariant 24 of 35 before `7200 s`; `smolquint` lacks `pass_shards` ([ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md)). |
| `instance:pachinko_walk` (`pass-1of10` control) | 4 invariants (`LeasedHasOneActiveLease`, `UniquePocketPosition`, `effect_HoldRecord`, `ShedVersionIsQueued`) | Held (`1108 s` pass, `1180.82 s` with canary) | `HELD` (`1175.67 s` with canary) | Match | Control run proving `smolquint` produces identical `HELD` verdict and speed on a sharded subset. |
| `canary:pachinko_walk:Canary` | `Canary` | Violated (`68 s`, all 36 properties + `Canary`) | `HELD` (violated with trace) | Match | `smolquint` checks `--invariant=Canary` alone per [decision 0021](../../decisions/0021-canary-and-witness-checks.md) and runs it after the pass ([ticket 20](../../../.scratch/quint-and-studio/issues/20-run-canary-before-instance-pass.md)). |
| `witness:pachinko_walk:witness_PublishIntoNewPocket` | `witness_PublishIntoNewPocket` | Reached (`41 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_PublishNewKey` | `witness_PublishNewKey` | Reached (`42 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_Supersede` | `witness_Supersede` | Reached (`44 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_DropStalePublish` | `witness_DropStalePublish` | Reached (`44 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_PullWithinLease` | `witness_PullWithinLease` | Reached (`47 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_PullClaimsFrontPocket` | `witness_PullClaimsFrontPocket` | Reached (`45 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_HoldRecord` | `witness_HoldRecord` | Reached (`44 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_PullFindsNoPocket` | `witness_PullFindsNoPocket` | Reached (`42 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_ReleaseRequeuesPocket` | `witness_ReleaseRequeuesPocket` | Reached (`52 s`) | `HELD` (observed) | Match | |
| `witness:pachinko_walk:witness_RequeueUnsettledRecord` | `witness_RequeueUnsettledRecord` | Reached (`56 s`) | `HELD` (observed) | Match | |

### Mutants (18 patches in `quint/mutants/`)

| Mutant | Named property | Hunk line offset | Pachinko (`mutants-1of1`) | `smolquint verify` | Match? |
| --- | --- | ---: | --- | --- | --- |
| `qm03-claim-ignores-held-lease` | `OneActiveLeasePerConsumer` | `0` | Caught (`62 s`) | `HELD` (caught) | Match |
| `qm03-claim-leaves-pocket-queued` | `OneActiveLeasePerPocket` | `-33` | Caught (`43 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm04-equal-rank-publish-replaces-payload` | `UnansweredStepChangesNothing` | `0` | Caught (`42 s`) | `HELD` (caught) | Match |
| `qm04-higher-rank-on-leased-pocket-shed-as-stale` | `ShedVersionIsQueued` | `0, 0` | Caught (`42 s`) | `HELD` (caught) | Match |
| `qm04-identical-stale-publish-lost` | `effect_DropStalePublish` | `-1` | Caught (`44 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm04-new-key-reuses-position` | `UniqueRecordPosition` | `0` | Caught (`39 s`) | `HELD` (caught) | Match |
| `qm04-new-pocket-counter-short` | `RecordPositionsBelowNext` | `-1` | Caught (`37 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm04-stale-publish-dropped-silently` | `ShedVersionIsQueued` | `-1` | Caught (`39 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm04-supersede-moves-position` | `QueuedRecordKeepsPosition` | `0` | Caught (`39 s`) | `HELD` (caught) | Match |
| `qm05-batch-exceeds-cap` | `OldestFirst` | `-33, -33` | Caught (`70 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-batch-skips-oldest` | `OldestFirst` | `-33` | Caught (`48 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-empty-batch-not-answered` | `effect_PullWithinLease` | `-33` | Caught (`53 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-held-key-handed-again` | `OneVisitPerKeyPerLease` | `-33` | Caught (`43 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-lease-holder-told-no-pocket` | `LeaseHolderPullsWithinLease` | `0` | Caught (`40 s`) | `HELD` (caught) | Match |
| `qm05-release-leaves-record-held` | `OutstandingOnlyWhileLeased` | `-33` | Caught (`41 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-second-consumer-handed-leased-pocket` | `ExclusivePocket` | `-10, -32` | Caught (`42 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-stale-publish-requeues-held-record` | `HeldSetStableUntilLeaseEnds` | `-30` | Caught (`47 s`) | `TOOL_ERROR` (`PatchApplyError`) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |
| `qm05-zero-pull-batch` | `PullBatchPositive` | `-30` (past EOF) | Caught (`36 s`) | `TOOL_ERROR` (`PatchApplyError`: out of range) | Gap ([ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)) |

All 18 mutant patches have exact, unambiguous context matches under `git apply` with zero fuzz (`-c apply.whitespace=nowarn -c apply.ignoreWhitespace=no`); the 12 failures occur solely because `smolquint`'s `UnifiedDiffPatchApplier` checks only the literal `old_start` line number and does not search for shifted exact-context matches.

## Timing comparison (2 vCPUs, Linux `x86_64`)

Apalache runs single-threaded (~100% of 1 vCPU, ~1.3 GiB RSS on the 36-invariant pass). Per-check run time is virtually identical between `smolquint` and `pachinko`'s scripts because both run Apalache `0.62.4` on Java 21 with a fresh Apalache server per check:

| Workload | Pachinko (`just verify-quint-part`) | `smolquint verify` | Notes |
| --- | ---: | ---: | --- |
| `pass-1of10` (4 invariants + `Canary`) | `1180.82 s` (`68 s` canary + `1108 s` pass) | `1175.67 s` | Direct apples-to-apples control (`-0.4%`); both exited `0`. |
| `witnesses` (all 10 witnesses) | `464.75 s` (`41–56 s` each) | Included below | All 10 witnesses observed in both. |
| `mutants-1of1` (all 18 mutants) | `1008.25 s` (~`195 s` static checks + `813 s` Apalache runs, `36–70 s` each) | Included below (6 ran Apalache; 12 failed patch apply in `<1 s`) | In pachinko, the 6 zero-offset mutants summed to `264 s` of Apalache time. |
| Canary + 10 witnesses + 6 zero-offset mutants | `796.75 s` (`68 + 464.75 + 264`, excluding static checks for the other 12 patches) | `785.73 s` (`7985.73 - 7200.00`) | Within `1.4%` for identical checks. |
| Full `smolquint.toml` (all 30 checks, unsharded 36-invariant pass) | N/A (pachinko shards into 10 pass jobs in CI; `pass-1of10` = `1180.82 s`) | `7985.73 s` (`7200 s` timeout on `instance:pachinko_walk` + `785.73 s` for remaining 29 checks) | Exited `3` (17 held, 13 tool errors). |

## Gaps filed as follow-up tickets

Each gap discovered during this acceptance run has a dedicated follow-up ticket in `.scratch/quint-and-studio/issues/`:

- **[Ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md):** Support exact-context line-offset matching in `UnifiedDiffPatchApplier` (fixes 12 of 18 pachinko mutants).
- **[Ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md):** Partition an instance's invariants across `pass_shards` so large invariant suites fit within single-job time budgets and shard across CI jobs without breaking mutant attachment.
- **[Ticket 18](../../../.scratch/quint-and-studio/issues/18-mutant-static-preflight-and-property-integrity.md):** Run mutant header, patch-apply, non-empty diff, typecheck, and AST property-integrity checks up front before launching Apalache, rejecting mutants that edit the property they name or change nothing.
- **[Ticket 19](../../../.scratch/quint-and-studio/issues/19-verify-streaming-progress-and-timings.md):** Stream per-check results and elapsed durations as checks complete instead of buffering all output until `smolquint verify` finishes.
- **[Ticket 20](../../../.scratch/quint-and-studio/issues/20-run-canary-before-instance-pass.md):** Execute each instance's canary check before its invariant pass so vacuous specs fail in seconds rather than after a multi-hour pass.

### Differences intentionally not filed as new gaps

- **Split CI jobs and join receipts** (`verify-quint-part` + `verify-quint-join`): already tracked by [ticket 10](../../../.scratch/quint-and-studio/issues/10-split-verify-across-ci-jobs.md).
- **Explicit `smolquint.toml` configuration vs. naming-convention discovery:** intentional choice recorded in [decision 0019](../../decisions/0019-explicit-verify-config.md).
- **Single-property canary (`--invariant=Canary`) and `--out` JSON classification vs. prose scraping (`State 0: Checking <k> state invariants`):** intentional choices recorded in [decision 0011](../../decisions/0011-quint-java-apalache-toolchain.md) and [decision 0021](../../decisions/0021-canary-and-witness-checks.md).
