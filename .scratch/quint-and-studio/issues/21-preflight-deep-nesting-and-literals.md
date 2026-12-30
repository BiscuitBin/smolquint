# 21: Report deeply nested properties as tool errors and compare string literals in full

**What to build:** Close the two wrong results left over from ticket 18's mutant preflight. A property with hundreds of nested operators ends `smolquint verify` with a Python traceback and exit `1`, the code for a real violation, instead of `TOOL_ERROR` and exit `3`. And because the comparison strips the number from Quint's generated `quintTupledLambdaParam<id>` names wherever that text appears, a mutant that changes only the number in a property's string literal such as `"quintTupledLambdaParam1"` is accepted instead of refused.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. `just check` passes offline. Never modify the project's own spec files.

**Blocked by:** 18 (Preflight mutant patches and guard against property-modifying mutants)

**Status:** done

- [x] A property, or a definition it uses, that is nested too deeply to compare is reported as `TOOL_ERROR` for that mutant, with exit `3` and no Apalache check
- [x] A Quint JSON report nested too deeply to load is reported as a tool error, not a traceback
- [x] A mutant that changes only a string literal spelled like Quint's generated name is refused; tuple lambdas whose generated names shift still pass
- [x] Offline tests cover each case on both supported Python versions

## Hand-back

**What changed:** a definition nested too deeply for Python to compare now fails its mutant as `TOOL_ERROR`, listed with the other preflight failures, exit `3`. The two readers of Quint's JSON reports treat a report nested too deeply to load like any other unreadable report, so mutant-free `smolquint verify` and spec tests in `smolquint check` no longer end in a traceback either. The comparison strips Quint's generated number only from names, never from string literals. Recorded in [decision 0030](../../../docs/decisions/0030-mutant-static-preflight-and-property-integrity.md).

**Maintainer rulings (2026-12-30):** fix both cases in one ticket; the deep property becomes a normal `TOOL_ERROR` with exit `3`, and the changed literal is refused like any other property change.

**Where the limit sits:** ticket 18 put it at about 600 nested operators. That was Python 3.14 only. A chain of `+ 0` passes at 200 and fails at 300 on Python 3.11; on 3.14 nested `not` passes the preflight at 450, where Apalache itself already fails, and is refused at 600.

**Evidence (real Quint and Apalache, throwaway project with one mutant):**

- 600 operators, in the property or in a helper it uses: before, traceback and exit `1`; after, `TOOL_ERROR` and exit `3`. The same for 300 on Python 3.11, and for `check` (exit `1`, its usual code for a tool error) and mutant-free `verify` (exit `3`) on a 600-operator spec there.
- Changing `"quintTupledLambdaParam1"` to `"quintTupledLambdaParam2"` in the property: before, accepted and sent to Apalache; after, refused, exit `3`. A model-only mutant beside that literal still runs.
- A tuple-lambda property: a model-only mutant that shifts Quint's ids still passes; an edit to the lambda body is refused.
- Pachinko at `fe3f5d3`: all 18 patches still pass the preflight. Their Apalache checks were not rerun.

**Review:** `/code-review` (medium) found nothing. Codex `gpt-6-astra` found that a report whose `stage` field is itself a 40,000-level list would still crash; declined, as Quint always writes a short string there.
