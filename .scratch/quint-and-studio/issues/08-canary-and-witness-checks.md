# 08: Canary and witness checks

**What to build:** Verify catches checks that pass vacuously. Each instance gets a canary run that must fail, and each configured witness gets an observation run that must find its state.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Canaries and witnesses are declared explicitly in `smolquint.toml`, not found by naming convention.

**Blocked by:** 07 (Verify one instance with Apalache)

**Status:** ready-for-agent

- [x] Each instance has a canary run, and verify fails if the canary does not fail
- [x] Each configured witness has an observation run, and verify fails if it is not observed
- [x] The report says which canary or witness failed and why
- [x] A tool error in a canary or witness run is not counted as the expected result
- [x] The live recipe covers a vacuous instance that the canary catches and an unreachable witness
