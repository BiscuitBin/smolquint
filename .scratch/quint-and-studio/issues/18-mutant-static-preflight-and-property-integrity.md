# 18: Preflight mutant patches and guard against property-modifying mutants

**What to build:** Validate mutant headers, patch application, non-empty diff effect, and AST-level property integrity before running slow Apalache checks. Pachinko's `verify-quint.sh` + `verify-quint-model.py` validates every mutant patch up front (checking that it applies cleanly, changes the model, typechecks, and leaves the AST of the named `# property:` definition unchanged via `quint parse --out`), whereas `smolquint verify` currently waits until after the instance pass and witnesses finish before parsing mutant headers or applying patches, and does not reject a no-op patch or a mutant that edits its own target property to force a counterexample.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Never modify the project's own spec files.

**Blocked by:** 09 (Mutant checks), 11 (Reproduce pachinko's verify results with smolquint)

**Status:** done

- [x] Mutant header parsing, property membership, patch application, and non-empty diff checks run before Apalache verification starts, failing fast with `TOOL_ERROR` (exit `3`) on broken patches
- [x] Each patched copy is typechecked during preflight; an ill-typed mutant fails as `TOOL_ERROR` before any Apalache check starts
- [x] Under `--part N/M`, the docs and decision record say which parts run the preflight (pachinko runs it in whole and mutant runs, and skips it in pass and witness parts)
- [x] A no-op mutant patch (patched copy identical to original spec) is rejected as `TOOL_ERROR`
- [x] A mutant patch that alters the parsed definition of the property named in its `# property:` header is rejected as `TOOL_ERROR` before running Apalache
- [x] Offline tests cover preflight ordering, ill-typed mutant rejection, no-op patch rejection, and property-modifying mutant rejection behind the process and patch-applier seams

## Hand-back

**What changed:** before any Apalache check, `smolquint verify` now checks every configured mutant: header, property membership, patch application, no-op, typecheck, and whether the patch changes its own property. If any mutant fails, all failing mutants are listed and the run stops with exit `3`. Quint itself resolves the property name, through a one-line probe added only to the disposable copies, and the comparison follows Quint's own reference table. [Decision 0030](../../../docs/decisions/0030-mutant-static-preflight-and-property-integrity.md) records the rules.

**Maintainer rulings (2026-12-18):**

- A mutant is refused if it changes the named definition or any `val`/`def` that definition uses, directly or indirectly. Constant values are exempt.
- A failed preflight stops the run: no Apalache check, no summary and no receipt. Every part that has checks preflights all configured mutants; empty parts skip it. `verify join` and the receipt format are unchanged.
- One `quint typecheck --out` per mutant plus one per distinct original spec, at most four at once. This departs from the ticket's `quint parse --out`: the typecheck output holds the same modules (compared on all 18 pachinko mutants), so one command does both jobs.
- A passing preflight prints nothing. Its time counts in the summary total.

**Evidence (real tools):**

- `smolquint init` starter project (its property rewritten to call a helper) with six hand-made mutants: the broken, no-op, ill-typed, property-editing and helper-editing patches were each reported `TOOL_ERROR`, then `Error: 5 of 6 mutant(s) failed preflight; no checks were run.` Exit 3 within 1 s of starting, and no Apalache process was seen. `--part 1/9`, which holds no mutant, gave the same result and wrote no receipt. The spec was unchanged and no temp copy was left.
- The good mutant alone: canary, instance, witness and mutant all `HELD`, exit 0.
- Pachinko at `fe3f5d3`: all 18 patches pass the preflight, in about 11 s. Their Apalache checks were not rerun.
- `SIGINT` during pachinko's preflight: `Error: Verification interrupted by SIGINT.`, exit 3, no receipt, no Quint process and no temp copy left.
- 47 small specs run through the preflight with real Quint (aliases, instances, re-exports, imported `main`, constants, CRLF, doc comments): all judged correctly.

**Review:** one Codex `gpt-6-astra` read and one `/code-review` (medium), then a scoped Astra re-read of each fix round.

- Fixed, first round: an import alias with the same name as another module made the check compare the wrong definition; some qualified names and state-variable properties were "not found"; a doc-comment edit counted as a property change; a full or unwritable temp directory gave a traceback and exit 1; a no-op patch on a CRLF spec was missed.
- Fixed, second round: the re-read found four more shapes where our own name lookup disagreed with Quint, so that lookup was removed and Quint now resolves the name.
- Fixed, third round: a mutant that added an expression was refused when its property used a tuple lambda, because Quint puts a node id in a generated name.
- Declined, as no user would write them: properties with hundreds of nested operators, a declaration named `smolquint_probe_0`, `module m {` inside a multi-line string, `module A :: B` written with spaces or comments, and string literals spelled like Quint's generated name.
- Left as is (out of date since ticket 20, outside this ticket): the schema 1 mentions in `CHANGELOG.md`, decision 0027 and a comment in `tests/test_pass_sharding.py`.
