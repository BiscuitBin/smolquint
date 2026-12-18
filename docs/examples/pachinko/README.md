# Pachinko `verify` acceptance example

This example records the acceptance test of `smolquint verify` against [`BiscuitBin/pachinko`](https://github.com/BiscuitBin/pachinko) on branch `quint-spec` (commit `fe3f5d378c5200324b102e98a1e2d71d56858283`, 2026-12-09).

[smolquint.toml](smolquint.toml) declares every instance, invariant, canary, witness, and mutant checked by pachinko's `quint/verify.txt` (`pachinko_walk max-steps=5`, `pachinko_walk pass-shards=10`), `quint/pachinko.qnt` (1 instance, 36 properties, 1 canary, 10 witnesses), and `quint/mutants/*.patch` (18 mutants).

To rerun it, check out pachinko at [that commit](https://github.com/BiscuitBin/pachinko/tree/fe3f5d378c5200324b102e98a1e2d71d56858283), copy [smolquint.toml](smolquint.toml) to the root of the checkout (the model and patches live there, not in this directory), and run `smolquint verify` from that root.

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
| `instance:pachinko_walk` | 36 invariants, `max_steps=5` | Held: pachinko's joined CI run verified all 10 shards (`verified in 5918 s: 1 instance, 36 properties, 10 witnesses, 18 mutants, 48 runs, 12 receipts`, from pachinko's `.scratch/quint-model/QM18-ci-one-job-per-part.md`). On this host only `pass-1of10` was timed (`1108 s`). | `TOOL_ERROR` (timed out at `7200 s`) | Difference explained | Reached State 5, transition #9, invariant 24 of 35 before `7200 s`; `smolquint` lacks `pass_shards` ([ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md)). |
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
| `qm03-claim-leaves-pocket-queued` | `OneActiveLeasePerPocket` | `-33` | Caught (`43 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm04-equal-rank-publish-replaces-payload` | `UnansweredStepChangesNothing` | `0` | Caught (`42 s`) | `HELD` (caught) | Match |
| `qm04-higher-rank-on-leased-pocket-shed-as-stale` | `ShedVersionIsQueued` | `0, 0` | Caught (`42 s`) | `HELD` (caught) | Match |
| `qm04-identical-stale-publish-lost` | `effect_DropStalePublish` | `-1` | Caught (`44 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm04-new-key-reuses-position` | `UniqueRecordPosition` | `0` | Caught (`39 s`) | `HELD` (caught) | Match |
| `qm04-new-pocket-counter-short` | `RecordPositionsBelowNext` | `-1` | Caught (`37 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm04-stale-publish-dropped-silently` | `ShedVersionIsQueued` | `-1` | Caught (`39 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm04-supersede-moves-position` | `QueuedRecordKeepsPosition` | `0` | Caught (`39 s`) | `HELD` (caught) | Match |
| `qm05-batch-exceeds-cap` | `OldestFirst` | `-33, -33` | Caught (`70 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-batch-skips-oldest` | `OldestFirst` | `-33` | Caught (`48 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-empty-batch-not-answered` | `effect_PullWithinLease` | `-33` | Caught (`53 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-held-key-handed-again` | `OneVisitPerKeyPerLease` | `-33` | Caught (`43 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-lease-holder-told-no-pocket` | `LeaseHolderPullsWithinLease` | `0` | Caught (`40 s`) | `HELD` (caught) | Match |
| `qm05-release-leaves-record-held` | `OutstandingOnlyWhileLeased` | `-33` | Caught (`41 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-second-consumer-handed-leased-pocket` | `ExclusivePocket` | `-10, -32` | Caught (`42 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-stale-publish-requeues-held-record` | `HeldSetStableUntilLeaseEnds` | `-30` | Caught (`47 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |
| `qm05-zero-pull-batch` | `PullBatchPositive` | `-30` (past EOF) | Caught (`36 s`) | Patch now applies (offset matched, [ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md)); Apalache not rerun | Patch applies (not rerun) |

In the ticket 11 run, the 12 shifted patches failed with `PatchApplyError` because `UnifiedDiffPatchApplier` checked only the literal `old_start` line number, even though all 18 mutant patches have exact, unambiguous context matches under `git apply` with zero fuzz (`-c apply.whitespace=nowarn -c apply.ignoreWhitespace=no`). [Ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md) ([decision 0026](../../decisions/0026-mutant-patch-line-offset-matching.md)) fixed this with exact-context line-offset matching: all 18 pinned patches now apply cleanly with `UnifiedDiffPatchApplier`, producing patched files byte-identical to `git apply` (including `qm05-zero-pull-batch`, whose declared `old_start` lies past EOF and lands at line 1585). Apalache was not rerun for those 12 mutants.

## Timing comparison (2 vCPUs, Linux `x86_64`)

Apalache runs single-threaded (~100% of 1 vCPU, ~1.3 GiB RSS on the 36-invariant pass). Both tools run Apalache `0.62.4` on Java 21 with a fresh Apalache server per check. The table compares aggregate wall time only; the workloads are not identical check for check (see the notes), so it does not show per-check parity:

| Workload | Pachinko (`just verify-quint-part`) | `smolquint verify` | Notes |
| --- | ---: | ---: | --- |
| `pass-1of10` (4 invariants + `Canary`) | `1180.82 s` (`68 s` canary + `1108 s` pass) | `1175.67 s` | Direct apples-to-apples control (`-0.4%`); both exited `0`. |
| `witnesses` (all 10 witnesses) | `464.75 s` (`41–56 s` each) | Included below | All 10 witnesses observed in both. |
| `mutants-1of1` (all 18 mutants) | `1008.25 s` (the 18 per-mutant Apalache times listed above sum to `807 s`; the remaining `201 s` covers pachinko's up-front static mutant checks and per-run setup) | Included below (6 ran Apalache; 12 failed patch apply in `<1 s`) | In pachinko, the 6 zero-offset mutants summed to `264 s` of Apalache time. |
| Canary + 10 witnesses + 6 zero-offset mutants | `796.75 s` (`68 + 464.75 + 264`, excluding static checks for the other 12 patches) | `785.73 s` (`7985.73 - 7200.00`) | Aggregate wall time within `1.4%`. Pachinko's canary run checks all 36 properties plus `Canary`, smolquint's checks `Canary` alone; smolquint's figure also includes 12 failed patch attempts and setup. |
| Full `smolquint.toml` (all 30 checks, unsharded 36-invariant pass) | N/A (pachinko shards into 10 pass jobs in CI; `pass-1of10` = `1180.82 s`) | `7985.73 s` (`7200 s` timeout on `instance:pachinko_walk` + `785.73 s` for remaining 29 checks) | Exited `3` (17 held, 13 tool errors). |

## Rerun on macOS arm64

The verdicts were reproduced on a second host: an Apple M5 Pro (18 cores, macOS arm64), with `smolquint` from this branch merged with ticket 10, against the same pachinko commit. Two runs went side by side, and both started with an empty tool cache, so their first check includes downloading and unpacking the toolchain:

- **Every check but the unsharded pass:** `smolquint verify --part k/30 --receipt rk.json` for `k` = 2 to 30. Part 1 is `instance:pachinko_walk` alone, so this skipped the unsharded pass and ran the other 29 checks one per invocation. Result: 17 held (`Canary`, all 10 witnesses, and the 6 zero-offset mutants) and 12 `TOOL_ERROR` (the same 12 mutants, each a `PatchApplyError` in under `1 s`), matching the Linux run check for check. Witnesses and caught mutants took `10–14 s` each; the `Canary` part took `420 s`, almost all of it the cold-cache toolchain setup.
- **`pass-1of10` control:** the four shard-1 invariants plus `Canary`, no witnesses or mutants. Both checks held; `679 s` wall time including the same cold-cache setup (the Apalache checks themselves took roughly `270 s`, estimated from process start times).

## Gaps filed as follow-up tickets

Since [ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md), [smolquint.toml](smolquint.toml) sets `pass_shards = 10` on `pachinko_walk`; `smolquint` plans ten shards (`instance:pachinko_walk:shard-01-of-10` to `instance:pachinko_walk:shard-10-of-10`) whose invariant lists are identical to pachinko's own cut of the same 36 properties at the pin (compared offline by the manager). No `smolquint` Apalache run of the sharded example was made, so the results table above still records the unsharded ticket 11 run.

Each gap discovered during this acceptance run has a dedicated follow-up ticket in `.scratch/quint-and-studio/issues/`:

- **[Ticket 16](../../../.scratch/quint-and-studio/issues/16-mutant-patch-line-offset-matching.md) (fixed):** Added exact-context line-offset matching to `UnifiedDiffPatchApplier` ([decision 0026](../../decisions/0026-mutant-patch-line-offset-matching.md)), so all 18 pinned pachinko mutant patches now apply cleanly (Apalache was not rerun for the 12 previously shifted patches).
- **[Ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md) (fixed):** Added optional `pass_shards` round-robin invariant sharding ([decision 0027](../../decisions/0027-instance-pass-sharding.md)), splitting `pachinko_walk` into ten shards (`instance:pachinko_walk:shard-01-of-10` to `shard-10-of-10`) without duplicating the instance or breaking mutant attachment.
- **[Ticket 18](../../../.scratch/quint-and-studio/issues/18-mutant-static-preflight-and-property-integrity.md) (fixed):** Runs static mutant preflight (header parsing, property membership, patch application, non-empty diff check, `quint typecheck --out` capped at 4 concurrent Quint runs, and AST-level property-integrity checks through Quint's `table`) over all configured mutants after toolchain setup and before launching Apalache in unsplit and non-empty `--part` runs ([decision 0030](../../decisions/0030-mutant-static-preflight-and-property-integrity.md)). With the real Quint `0.35.0` on an Apple Silicon Mac, all 18 pinned patches pass the preflight in about `11 s` (Apalache was not rerun).
- **[Ticket 19](../../../.scratch/quint-and-studio/issues/19-verify-streaming-progress-and-timings.md) (fixed):** Streams each check's verdict and elapsed time as it completes (plus wall-clock total elapsed time in the summary and `duration_seconds` in schema-2 receipts, [decision 0029](../../decisions/0029-verify-streaming-progress-and-timings.md)).
- **[Ticket 20](../../../.scratch/quint-and-studio/issues/20-run-canary-before-instance-pass.md) (fixed):** Runs each instance's canary check before its invariant pass (and every pass shard), skipping that instance's pass/shards when the canary does not hold ([decision 0028](../../decisions/0028-canary-before-instance-pass.md)).

### Differences intentionally not filed as new gaps

- **Split CI jobs and join receipts** (`verify-quint-part` + `verify-quint-join`): shipped by ticket 10 as `smolquint verify --part N/M --receipt PATH` and `smolquint verify join` (see [split-verify-ci.md](../../split-verify-ci.md)). Splitting one instance's invariants across parts is now supported via `pass_shards` ([ticket 17](../../../.scratch/quint-and-studio/issues/17-instance-pass-sharding.md), fixed).
- **Explicit `smolquint.toml` configuration vs. naming-convention discovery:** intentional choice recorded in [decision 0019](../../decisions/0019-explicit-verify-config.md).
- **Single-property canary (`--invariant=Canary`) and `--out` JSON classification vs. prose scraping (`State 0: Checking <k> state invariants`):** intentional choices recorded in [decision 0011](../../decisions/0011-quint-java-apalache-toolchain.md) and [decision 0021](../../decisions/0021-canary-and-witness-checks.md).
