# 0030: Static mutant preflight and AST property-integrity checks

## Status

Accepted — amends [decision 0022](0022-mutant-checks-and-patch-seam.md) and [decision 0023](0023-split-verify-and-ci-receipts.md)

## Context

Under [decision 0022](0022-mutant-checks-and-patch-seam.md), `smolquint verify` deferred parsing each mutant's `# property:` header and applying its unified diff until that mutant's Apalache turn arrived — after every instance pass and witness had already spent minutes or hours running. In addition, `smolquint` did not reject a no-op patch (a diff whose applied copy has identical newline-normalized text to the original spec) or a mutant patch that edits the property it names (or a helper definition that property uses) to force a spurious counterexample.

Four behavioural choices needed explicit rulings for ticket 18:

1. **Property-integrity scope:** What counts as modifying a mutant's named property across modules, helper definitions, local bindings, constant overrides, state variables, and type definitions.
2. **Failure handling and `--part N/M` scope:** Whether a preflight failure stops the entire run or only that mutant, what is printed and exited, whether a receipt is written, and which split parts run the preflight.
3. **Quint invocations and concurrency:** Whether preflight runs both `quint parse --out` and `quint typecheck`, or reuses one `quint typecheck --out=<json>` run, and how concurrency and cancellation work under [decision 0024](0024-structured-concurrency-on-anyio.md).
4. **Passing preflight output and timing:** What a passing preflight prints and how its elapsed time is accounted for under [decision 0029](0029-verify-streaming-progress-and-timings.md).

## Decision

- **Single `quint typecheck --out=<json>` pass instead of a separate `quint parse --out` pass (departing from ticket 18's `quint parse` wording):**
  - Ticket 18 originally suggested comparing `quint parse --out` JSON alongside typechecking, following pachinko's earlier script. In real Quint `0.35.0` (verified across all 18 pachinko mutants), `quint typecheck --out=<json>` emits the same `modules` AST as `quint parse --out` together with the name-resolution `table` (`stage: "typechecking"`, `warnings`, `modules`, `table`, `types`, `effects`, `errors`).
  - Running one `quint typecheck --out=<json>` per patched mutant copy plus one per distinct original instance spec halves Quint invocations, supplies `table` for exact lexical-scope resolution, and avoids shipping redundant `quint parse` wrappers (`parse_spec`, `ParseSpecResult`, `_build_parse_request`, `_interpret_parse_report` are not added/kept).
  - Because Quint suppresses human-readable stderr when `--out` is passed ([decision 0011](0011-quint-java-apalache-toolchain.md)), `smolquint` extracts `errors[].explanation` (falling back to `message`) from the `--out` JSON on non-zero exits so ill-typed mutants still show why typechecking failed.
  - If an **original** instance spec fails `quint typecheck --out`, every mutant on that spec fails preflight with a detail naming the original spec and never blaming the patch.
- **AST-level property-integrity rule (`smolquint.mutants`):**
  - Rather than re-implementing Quint's module/import/instance/export/alias scoping rules in Python, `smolquint` lets Quint itself resolve each `# property:` name through a synthetic probe inserted right after the opening brace of `module <main> {` on the same line (so line numbers stay true): `def smolquint_probe_<k> = <prop>` (using `def`, not `val`, so `val`, `pure val`, nullary `def`, `var`, and `const` all resolve cleanly).
  - Probes are inserted **only** inside disposable spec copies created via `_mutant_spec_copy` (never in project files): one disposable copy per distinct original spec carrying one numbered probe per distinct `(main, property)` its mutants need, and one probe per patched mutant copy inserted after patch application and the newline-normalized no-op check. `module <main> {` is located outside Quint comments and string literals (masked with equal-length spaces so offsets hold) in the entry spec first, then in the files it transitively imports; if `module <main> {` is missing, the affected mutant fails preflight clearly.
  - Quint's `typecheck --out=<json>` resolves the probe's RHS name expression in `table[str(expr_id)]`, giving the target declaration's `id` (hence `(module, name)`) and `kind` (`def`, `var`, or `const`). Synthetic probe declarations are excluded from AST indexing and never participate in comparisons. If Quint cannot resolve a probed property in the original spec (`Name '<prop>' not found`), the original run fails with a detail naming the original spec and making clear it was the property lookup, without blaming any mutant patch.
  - Strip all AST node `"id"` and `"doc"` fields recursively and compare declarations individually by `(module, name)`, ignoring node IDs, `///` doc comments, and parser declaration reordering.
  - Refuse a mutant if it changes the resolved property declaration itself (or removes/rebinds it) **or** changes any top-level `val`/`def` (`kind == "def"`, `depth` unset or `0`) that the named property uses directly or indirectly:
    - Direct property change detail: `"mutant patch '<patch>' changes the property it names: '<prop>'"`
    - Direct or transitive helper change detail: `"mutant patch '<patch>' changes '<dep>', which property '<prop>' uses"`
  - Follow references strictly through Quint's resolved `table` (mapping `str(ref_node_id)` to the resolved definition node) and only to top-level `kind == "def"` declarations — never by identifier name. A local `val` binding inside a property (for example `val Shadow = { val bump = 3  n + bump < 20 }`) resolves to a nested `depth > 0` definition not in the top-level declaration map, so changing an unrelated top-level `val bump` is never falsely refused.
  - Constant values (overrides of an `import`/`instance` such as `import pachinko(MAX = ...).*` and `kind == "const"`) are exempt, and state `var`s (`kind == "var"`) and `typedef`s (`kind == "typedef"`) are not definitions for this check; a `# property:` that Quint resolves directly to a `var` or `const` (such as a boolean state variable) has no definition to change and passes integrity as long as its `(module, name, kind)` binding is unchanged.
- **Preflight checks, failure output, exit code, and split `--part` scope:**
  - After the toolchain is ready and before any Apalache check starts, `smolquint verify` preflights **all** configured mutants: header parsing, property membership in the logical instance's full `invariants` list, copying the canonical spec/import allowlist outside the project, applying the patch behind `PatchApplier`, rejecting no-op patches (applied copy identical to the original snapshot after newline normalization), inserting the resolution probe, `quint typecheck --out=<json>`, and AST property integrity.
  - Preflight finishes checking **all** configured mutants rather than stopping at the first failure. If any mutant fails, `smolquint` prints each failed mutant in `smolquint.toml` config order on stderr in the existing check-line format (for example `TOOL_ERROR mutant:walk:m1 (specs/a.qnt :: walk) in 1.6s` with its reason indented), then prints `Error: <K> of <N> mutant(s) failed preflight; no checks were run.` (`MutantPreflightError`), and exits `3`: zero Apalache checks run, no `Wrote receipt` line is printed, no summary is printed, and no receipt is written (while any stale pre-existing receipt was already removed at startup).
  - Under `--part N/M --receipt PATH`, every part with **at least one selected check** preflights **all** configured mutants (not only mutants assigned to `N/M`), so broken or property-modifying mutants fail fast in every active CI leg before slow Apalache passes begin. An **empty** part skips preflight and still downloads nothing. `smolquint verify join` and receipt schema version `2` do not change.
  - A passing preflight prints nothing; its elapsed time is included in the `verify` summary wall-clock total ([decision 0029](0029-verify-streaming-progress-and-timings.md)).
  - When each mutant's Apalache turn later arrives, `verify_mutant` keeps its own fresh temporary copy and patch apply as before.
- **Structured concurrency, timing, and cancellation:**
  - `preflight_mutants` validates mutant headers and membership first, then runs in two plain AnyIO task-group steps sharing an `anyio.CapacityLimiter(4)`:
    - Step 1: copy each distinct original instance spec into a disposable directory via `_mutant_spec_copy`, inject one numbered probe per distinct `(main, property)` its mutants need, and run `quint typecheck --out=<json>` (at most 4 concurrent Quint runs).
    - Step 2: run each configured mutant's preflight (copy, apply, no-op check, probe, `quint typecheck --out`, AST comparison) inside `CapacityLimiter(4)`, reporting step 1's original-spec or property-lookup failure without blaming the patch.
  - Each mutant starts its monotonic clock inside its limiter slot after step 1 finishes, so a failed mutant's reported `in <dur>` time measures only that mutant's own preflight work rather than time spent waiting for a slot or for the original spec.
  - Preflight tasks do **not** enter `CommandContext.check_context`, which tracks a single active check ID; interrupting concurrent preflight prints `Error: Verification interrupted by <SIG>.`, cancels all running Quint process groups through `ProcessRunner`, removes every temporary copy, and exits `3` with no receipt.

## Consequences

- Broken patches, missing/invalid headers, no-op patches, ill-typed mutants, broken original specs, and property-modifying mutants fail in seconds before any Apalache server starts, in both unsplit and non-empty split runs.
- Every active `--part` leg pays the bounded static preflight cost (capped at 4 concurrent `quint typecheck --out` processes), trading a small uniform up-front check for guaranteed fail-fast behaviour across all CI matrix jobs without altering part assignment, receipt format, or `verify join`.
- Relying on Quint's `typecheck --out` `modules` + `table` JSON schema ties preflight to the shipped Quint pin (`0.35.0`); pin bumps must verify that `stage`, `modules`, `table`, and `errors[].explanation` retain compatible structure.
