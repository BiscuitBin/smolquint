# 20: Run each instance's canary check before its invariant pass

**What to build:** Run `verify_canary` before `verify_instance` for each configured `[[verify.instances]]` entry so a vacuous `init` action or broken transition relation fails fast in seconds rather than after a multi-hour invariant pass. In the pachinko acceptance run (ticket 11), `smolquint verify` ran the 2-hour `instance:pachinko_walk` invariant pass before running the ~`50 s` `Canary` check, whereas pachinko's `verify-quint.sh` always runs `Canary` before the pass.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 08 (Canary and witness checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [ ] For each verify instance, `smolquint verify` executes `canary:<instance>:<canary>` before `instance:<instance>` (and before any pass shards from ticket 17)
- [ ] The ticket's decision record specifies whether a failed canary skips the instance pass (so the user does not wait for it) and how the report and a split-verify receipt record a skipped pass; tests cover it
- [ ] Under `--part N/M` the canary and the pass may land in different parts that run concurrently; the docs say the ordering guarantee holds only within one part
- [ ] The Allium spec and docs reflect canary-first execution order
- [ ] Offline tests confirm the canary runs before the instance invariant pass and retains strict classification and exit codes (`0`, `1`, `3`)
