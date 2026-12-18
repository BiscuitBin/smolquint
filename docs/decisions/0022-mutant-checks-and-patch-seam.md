# 0022: Mutant checks, patch header contract, and patch-applier seam

## Status

Accepted — amended by [decision 0026](0026-mutant-patch-line-offset-matching.md) (`UnifiedDiffPatchApplier` supports exact-context zero-fuzz line-offset matching) and [decision 0030](0030-mutant-static-preflight-and-property-integrity.md) (static mutant preflight — header, membership, apply, non-empty diff, `quint typecheck --out`, and AST property integrity — now runs over all configured mutants before any Apalache check starts)

## Context

`smolquint verify` proves that declared invariants hold on a project's Quint specifications ([decision 0019](0019-explicit-verify-config.md), [decision 0020](0020-verify-lifecycle-and-exit-codes.md)), but an invariant can hold vacuously or miss a real bug. Mutant checks prove the invariants have teeth: each mutant is a patch introducing a deliberate spec bug whose header names the single property that must catch it.

Three constraints shape the design:

1. **Non-destructive isolation:** Applying a mutant patch must never touch the project's own spec files, and the temporary copy must live outside the project root and be removed even on failure or `SIGTERM`.
2. **Exact-property attribution without prose scraping:** Under Quint 0.35's Apalache backend, `--out` omits `violated` ([decision 0011](0011-quint-java-apalache-toolchain.md)). Passing a single `--invariant=<property>` is the only way to guarantee that `status == "violation"` + `message == "found a counterexample"` with a non-empty `trace` proves *that exact property* caught the mutant — never a deadlock, another property, a missing trace, or a tool error.
3. **Offline, cross-platform, fakeable patch application:** `just check` runs offline with 95%+ branch coverage behind seams ([decision 0015](0015-process-and-download-seams.md)), while Linux GNU `patch` and macOS BSD `patch` differ in fuzz, backup-file, and dry-run flags and external `git` configs can interfere with `git apply`.

## Decision

- **Explicit `[[verify.mutants]]` configuration in `smolquint.toml`:**
  - Extend `[verify]` with an optional list of `[[verify.mutants]]` tables (`name` optional, defaulting to `patch.as_posix()`; required `instance` naming a declared `[[verify.instances]]` entry; required relative contained `patch` path; optional `timeout_seconds` defaulting to the referenced instance's timeout).
  - Reject unknown keys, unknown instance references, escaping/absolute/NUL patch paths, invalid names, invalid timeouts, and duplicate `(instance, patch)` or `(instance, name)` pairs at config load time (`ConfigError`), and fail preflight (`MissingMutantPatchesError`, exit `3`) before downloading tools when any configured patch file is absent on disk.
  - Extend `VerifyCheckKind` with `MUTANT = "mutant"`, producing uniform `VerifyCheckResult` entries with deterministic `check_id = "mutant:<instance>:<name>"`, `target = <header_property>`, and `invariants = (<header_property>,)`.
- **Strict single-property patch header (`smolquint.mutants.parse_mutant_header`):**
  - Scan only leading header lines before the first diff body marker (`diff`, `---`, `+++`, `Index:`, `===` followed by a space) for `# property: <name>` (or `Property: <name>`, case-insensitive).
  - Require exactly one property header declaring a single valid Quint identifier (`is_valid_quint_identifier`, rejecting literals, keywords, expressions, flags, duplicates, empty values, and headers appearing inside diff hunks) and require that property to appear in the referenced instance's `invariants`. Violations produce a clear `TOOL_ERROR` (exit `3`) without copying specs or launching Apalache.
- **`PatchApplier` seam with pure-Python `UnifiedDiffPatchApplier` and `FakePatchApplier`:**
  - Place patch application behind `smolquint.mutants.PatchApplier` on `Runtime`, with `FakePatchApplier` in `smolquint.fakes` for offline tests.
  - Implement production `UnifiedDiffPatchApplier` in pure Python stdlib: supports both `git diff` (`a/`/`b/` strip level `-p1`) and `diff -u` (`-p0`) unified diffs, multi-hunk and multi-file patches, blank context lines, and `\ No newline at end of file`; validates the full diff body (rejecting surplus or trailing lines and unsupported diff headers), bounds hunk header integers before parsing so oversized fields raise `PatchApplyError` rather than `ValueError`, validates both old-side and new-side hunk ranges plus non-overlapping order, validates EOF newline state against the source file, enforces strict zero-fuzz matching, restricts patch targets to the canonical spec allowlist, enforces regular-file non-symlink containment inside the temporary copy root, and rejects `/dev/null` creation/deletion or path mismatches with `PatchApplyError` (`TOOL_ERROR`, exit `3`).
- **Temporary spec copy outside the project with canonical allowlist and deferred allocation/cleanup:**
  - Derive the canonical project-relative target allowlist from configured specs, the verify instance's entry spec, and their transitive in-project Quint `import`/`export ... from "..."` closure. Copy only those canonical files into a fresh `tempfile.TemporaryDirectory(prefix="smolquint-mutant-")`, checking destination containment inside the temp root before any `mkdir` or `copyfile`, preserving canonical entry paths so symlinked entry specs resolve relative imports identically to baseline `verify`, and refusing any temp directory resolving inside the project root (`TOOL_ERROR`).
  - Wrap both `TemporaryDirectory` allocation/registration and `finally` cleanup in `defer_cancellation()` so `SIGTERM`/`SIGHUP`/`SIGINT` arriving during allocation or verification always removes the copy completely, and surface persistent cleanup `OSError`s as `TOOL_ERROR` (exit `3`) rather than silently succeeding.
- **Reuse `verify_instance` and strict mutant classification:**
  - Run `verify_instance` against the patched canonical entry spec inside the temporary copy with `invariants=(property_name,)` as the sole `--invariant` (reusing Apalache server ownership, supervision, bounded port retries, single monotonic deadline, and process-group teardown verbatim).
  - Classify a mutant as caught (`VerifyOutcome.HELD`) **only** when `raw_status == QuintVerifyStatus.VIOLATION` and `has_trace == True` (exit `1`, `stage == "verifying"`, `status == "violation"`, `message == "found a counterexample"`, non-empty `trace`). Surviving mutants (`OK`) and deadlocks (`DEADLOCK`) fail verify (`VerifyOutcome.VIOLATED`, exit `1`); missing traces, unexpected statuses, header/property/patch errors, cleanup failures, and Quint/Apalache errors report `VerifyOutcome.TOOL_ERROR` (exit `3`).

## Consequences

- Mutant checks work identically on Linux x86_64 and macOS arm64 with zero dependency on external `patch` or `git` binaries and zero risk of fuzz silently misapplying stale patches.
- Reusing `verify_instance` and `VerifyCheckResult` keeps shared `verify.py` changes minimal and guarantees mutant checks inherit server ownership, port retries, and deferred signal teardown automatically.
- Pure-Python unified diff application intentionally restricts mutants to modifying existing text spec files in the configured spec/import allowlist (rejecting binary diffs, renames, and `/dev/null` creation/deletion); revisit only if projects need multi-file creation or deletion mutants.
