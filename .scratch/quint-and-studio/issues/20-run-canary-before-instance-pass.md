# 20: Run each instance's canary check before its invariant pass

**What to build:** Run `verify_canary` before `verify_instance` for each configured `[[verify.instances]]` entry so a vacuous `init` action or broken transition relation fails fast in seconds rather than after a multi-hour invariant pass. In the pachinko acceptance run (ticket 11), `smolquint verify` ran the 2-hour `instance:pachinko_walk` invariant pass before running the ~`50 s` `Canary` check, whereas pachinko's `verify-quint.sh` always runs `Canary` before the pass.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 08 (Canary and witness checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** done

- [x] For each verify instance, `smolquint verify` executes `canary:<instance>:<canary>` before `instance:<instance>` (and before any pass shards from ticket 17)
- [x] The ticket's decision record specifies whether a failed canary skips the instance pass (so the user does not wait for it) and how the report and a split-verify receipt record a skipped pass; tests cover it
- [x] Under `--part N/M` the canary and the pass may land in different parts that run concurrently; the docs say the ordering guarantee holds only within one part
- [x] The Allium spec and docs reflect canary-first execution order
- [x] Offline tests confirm the canary runs before the instance invariant pass and retains strict classification and exit codes (`0`, `1`, `3`)

## Hand-back

**What changed:** For each `[[verify.instances]]` entry, `smolquint verify` now runs `canary:<instance>:<canary>` first, then the instance pass (or every pass shard), then the witnesses; mutants still run last. When the canary does not hold (`violated` or `tool_error`), that instance's pass and its shards are not run: each is recorded with the new outcome `skipped` (raw status, return code and port null, 0 attempts, a detail naming the canary). Skipped checks print as `SKIPPED` and add nothing to the outcome or exit code, so a vacuous canary still exits `1` and a canary tool error `3`. Summary lines add `, N skipped` only when N > 0. Receipts move to `schema_version = 2`; a schema 1 receipt left at the `--receipt` path is still replaced, but `verify join` accepts only schema 2 and reports a join error for a skipped check unless it is an instance check whose canary, in the same receipt, did not hold. Under `--part N/M` the plan and part assignment are unchanged; each part runs its canaries before its passes, and the order and the skip hold only within one part. Recorded in [decision 0028](../../../docs/decisions/0028-canary-before-instance-pass.md) (amends 0021 and 0023), the Allium spec, `docs/split-verify-ci.md` and the pachinko example README.

**Visible change for passing configs:** check IDs, part assignment, `config_hash`, summary line and exit codes are unchanged, but the per-check lines now print in run order, so `HELD canary:...` comes before `HELD instance:...`. A joined report still prints in plan order, so it lists a skipped pass above its failed canary.

**Maintainer rulings (2026-12-17):**

- A canary that does not hold skips that instance's pass and pass shards that run later in the same process (an unsplit run, or the same part). Witnesses and mutants still run.
- A skipped pass gets a new `skipped` outcome rather than `tool_error`, so a vacuous canary keeps exit `1` instead of moving to the infrastructure code `3`; the receipt schema goes to 2.
- Split runs keep the plan and part assignment and reorder within each part, rather than ranking canaries first in the plan, which would have moved every pass shard to the next part.

**Evidence (real tools, `smolquint init` starter project):** before, the checks printed `instance`, `canary`, `witness` (exit 0); after, `canary`, `instance`, `witness` (exit 0, same summary). With the starter canary weakened to `count < 100` so it holds: before, the pass ran and held, the canary was `VIOLATED`, exit 1; after, `SKIPPED instance:counter_non_negative` with `skipped: canary 'canary_counter_moves' did not hold (violated)`, summary `1 held, 1 violated, 0 tool error(s), 1 skipped`, exit 1. The same project with `--part 1/1 --receipt` wrote a schema 2 receipt whose skipped entry has null raw status and return code and 0 attempts, and `verify join` on it exited 1 with `1 skipped, 0 join error(s)`.

**Review:** one Codex `gpt-6-astra` read and one `/code-review` (medium), then a scoped Astra re-read of the fix commit.

- `/code-review`: no findings.
- Astra, fixed: decision 0028 claimed passing configs print byte-for-byte identical output although the check lines reorder; the text now says what is unchanged and that lines follow run order.
- Astra, fixed: the Allium spec gave a skipped result a raw status and an allocated port; it now records both as null, matching the code.
- Re-read of the fix: both fixed, no new findings.
- Manager addition during the build: raising the receipt schema would have made the new release refuse to overwrite a schema 1 receipt at the same path (exit 3); old receipts are still replaced, with a test.
