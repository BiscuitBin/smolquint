# 0019: Explicit `smolquint.toml` verify config over naming conventions

## Status

Accepted

## Context

`smolquint verify` model-checks Quint specifications with Apalache ([decision 0011](0011-quint-java-apalache-toolchain.md)). Prior art on the `quint-spec` branch of `BiscuitBin/pachinko` discovered verification targets by scanning Quint source files for naming conventions (`Rule`-prefixed invariants, `witness_`-prefixed observations, and `Canary`-named definitions). Convention-based discovery has four weaknesses for a general-purpose CLI:

1. **Silent omission:** a typo in a prefix (such as `witnes_reach` or `Rul_safe`) silently drops a check instead of failing fast.
2. **Hidden parameters:** `init`, `step`, `max_steps`, and module selection still have to live somewhere (often hard-coded in wrapper scripts), splitting truth across scripts and spec names.
3. **Rigid naming:** projects cannot use domain-natural names for their modules, actions, invariants, canaries, or witnesses without renaming definitions to satisfy a scanner.
4. **Harder splitting and receipts:** partitioning checks across CI jobs and proving every intended check ran (ticket 10) requires a deterministic, config-derived check manifest rather than regex-scraped source files.

## Decision

- Declare Apalache verification instances explicitly in `smolquint.toml` ([decision 0012](0012-smolquint-toml-config.md)) under `[verify]` using an array of tables `[[verify.instances]]`, rather than inferring checks from Quint symbol naming conventions.
- Each `[[verify.instances]]` entry explicitly declares:
  - `name`: unique identifier for the instance (ASCII alphanumeric plus `.`, `_`, `-`, starting with an alphanumeric character) used in reports and stable `check_id` values (`instance:<name>`),
  - `spec`: relative path inside the project root pointing to the `.qnt` file,
  - `main`: main Quint module name,
  - `init`: initializer action name,
  - `step`: step action name,
  - `max_steps`: non-negative integer bound on trace length,
  - `invariants`: non-empty list of invariant definition names to check (no duplicates),
  - optional `timeout_seconds`: positive finite per-instance wall-clock limit overriding `[verify].timeout_seconds` (default `300` seconds).
- Validate `[verify]` strictly during config loading: reject unknown keys in `[verify]` and `[[verify.instances]]`, duplicate instance names, empty `instances = []` or `invariants = []`, non-identifier `main`/`init`/`step`/`invariants` entries (requiring valid Quint identifiers or `::`-qualified names and rejecting literals such as `true`/`false`, keywords, wildcards, expressions, and leading `-` flags so Quint cannot vacuously evaluate a literal invariant), NUL/absolute/escaping `spec` paths, non-integer or negative `max_steps`, and non-positive or non-finite timeouts.
- Keep `[verify]` optional in `smolquint.toml` so projects using only `smolquint check` need no verification config; `smolquint verify` fails with `ConfigError` before downloading JRE or Apalache when no verify instances are configured, and with `MissingSpecsError` when any instance's `spec` file is absent on disk.
- Emit a uniform, check-kind-tagged result model (`VerifyCheckResult` carrying `check_id`, `kind`, `instance`, `spec`, `main`, `outcome`, `raw_status`, optional `target`, `invariants`, `detail`, and process diagnostics inside `VerifyReport`) so follow-up tickets can add explicit `canary`, `witness`, and `mutant` configuration keys and check kinds without reshaping the result model or splitting receipts.

## Consequences

- Every verification check is auditable in one committed TOML file, and typos in config keys or missing spec files fail immediately and offline before starting Apalache.
- Projects keep full freedom over Quint definition names and can declare multiple verification instances (different bounds, modules, init/step actions, or invariant subsets) against the same `.qnt` file.
- Adding a new invariant or instance requires listing it in `smolquint.toml`, which is slightly more verbose than prefix scanning in exchange for eliminating silent skips and enabling deterministic CI sharding.
- Future tickets extend `[verify]` cleanly (for example explicit `canary` and `witnesses` fields on `[[verify.instances]]`, and `[[verify.mutants]]` tables) without breaking existing `schema_version = 1` configs.
