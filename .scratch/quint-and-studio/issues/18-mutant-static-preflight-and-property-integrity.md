# 18: Preflight mutant patches and guard against property-modifying mutants

**What to build:** Validate mutant headers, patch application, non-empty diff effect, and AST-level property integrity before running slow Apalache checks. Pachinko's `verify-quint.sh` + `verify-quint-model.py` validates every mutant patch up front (checking that it applies cleanly, changes the model, typechecks, and leaves the AST of the named `# property:` definition unchanged via `quint parse --out`), whereas `smolquint verify` currently waits until after the instance pass and witnesses finish before parsing mutant headers or applying patches, and does not reject a no-op patch or a mutant that edits its own target property to force a counterexample.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Never modify the project's own spec files.

**Blocked by:** 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [ ] Mutant header parsing, property membership, patch application, and non-empty diff checks run before Apalache verification starts, failing fast with `TOOL_ERROR` (exit `3`) on broken patches
- [ ] A no-op mutant patch (patched copy identical to original spec) is rejected as `TOOL_ERROR`
- [ ] A mutant patch that alters the parsed definition of the property named in its `# property:` header is rejected as `TOOL_ERROR` before running Apalache
- [ ] Offline tests cover preflight ordering, no-op patch rejection, and property-modifying mutant rejection behind the process and patch-applier seams
