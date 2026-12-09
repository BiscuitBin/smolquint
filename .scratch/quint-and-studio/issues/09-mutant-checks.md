# 09: Mutant checks

**What to build:** Verify proves the invariants have teeth. Each mutant is a patch file whose header names the property that must catch it. Verify applies each patch to a temporary copy of the specs and must find a counterexample for exactly that property.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Mutants never modify the project's own spec files.

**Blocked by:** 07 (Verify one instance with Apalache)

**Status:** ready-for-agent

- [ ] Mutant patches are listed in `smolquint.toml` and each header names one property
- [ ] Each patch is applied to a temporary copy, and the copy is removed afterwards
- [ ] A mutant passes only when its named property is violated; no violation, or a violation of a different property, fails verify
- [ ] A patch that does not apply, or a header with no property, is a clear error
- [ ] The live recipe covers a caught mutant and a surviving one
