# 18: Preflight mutant patches and guard against property-modifying mutants

**What to build:** Validate mutant headers, patch application, non-empty diff effect, and AST-level property integrity before running slow Apalache checks. Pachinko's `verify-quint.sh` + `verify-quint-model.py` validates every mutant patch up front (checking that it applies cleanly, changes the model, typechecks, and leaves the AST of the named `# property:` definition unchanged via `quint parse --out`), whereas `smolquint verify` currently waits until after the instance pass and witnesses finish before parsing mutant headers or applying patches, and does not reject a no-op patch or a mutant that edits its own target property to force a counterexample.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Never modify the project's own spec files.

**Blocked by:** 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** ready-for-agent

- [ ] Mutant header parsing, property membership, patch application, and non-empty diff checks run before Apalache verification starts, failing fast with `TOOL_ERROR` (exit `3`) on broken patches
- [ ] Each patched copy is typechecked during preflight; an ill-typed mutant fails as `TOOL_ERROR` before any Apalache check starts
- [ ] Under `--part N/M`, the docs and decision record say which parts run the preflight (pachinko runs it in whole and mutant runs, and skips it in pass and witness parts)
- [ ] A no-op mutant patch (patched copy identical to original spec) is rejected as `TOOL_ERROR`
- [ ] A mutant patch that alters the parsed definition of the property named in its `# property:` header is rejected as `TOOL_ERROR` before running Apalache
- [ ] Offline tests cover preflight ordering, ill-typed mutant rejection, no-op patch rejection, and property-modifying mutant rejection behind the process and patch-applier seams
