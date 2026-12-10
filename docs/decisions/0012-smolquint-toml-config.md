# 0012: `smolquint.toml` as the project configuration file

## Status

Accepted

## Context

`smolquint` manages Quint specifications and checks for any repository, whether or not the repository uses Python. Placing configuration inside `pyproject.toml` (`[tool.smolquint]`) would force non-Python projects (Rust, Go, TypeScript, specification-only repos) to create a Python packaging manifest solely for Quint. At the same time, configuration needs to be human-editable, commit-friendly, readable with the Python 3.11 standard library (`tomllib`, per [decision 0002](0002-python-floor.md)), and structured so later features (spec tests, Apalache verification instances, canaries, witnesses, and mutants) can extend it cleanly.

## Decision

- Store project configuration in a dedicated `smolquint.toml` file at the project root.
- Start with `schema_version = 1` (optional when hand-written, defaulting to `1`; written explicitly by `smolquint init`) and a required non-empty `specs = [...]` list of relative paths inside the project directory.
- Reject unknown top-level keys, invalid UTF-8, unsupported `schema_version` values, empty `specs`, NUL-containing paths, absolute paths, paths escaping the project root, and duplicate spec entries, converting all of them into `ConfigError` before downloading or launching Quint.
- `smolquint init` checks project containment on the starter spec path before creating directories or writing files, creates `specs/counter.qnt` and `smolquint.toml` exclusively (`open(..., "x")`) so concurrent files are never truncated, rolls back only files/directories created by the current invocation if a later write fails, and refuses to overwrite an existing `smolquint.toml` or starter spec.
- Do not include Quint version overrides or checksum overrides in `smolquint.toml` (see [decision 0014](0014-single-shipped-pin-set.md)).

## Consequences

- Non-Python projects adopt `smolquint` with zero Python manifest files (`uvx smolquint init` and `uvx smolquint check` work in any directory).
- Strict validation catches configuration typos (such as `spec` instead of `specs`) immediately and offline.
- Future tickets (spec tests, explicit `verify` instances, canaries, witnesses, mutants, and Studio settings) extend `smolquint.toml` by adding validated keys and tables to `smolquint.config` without breaking existing configs.
- Projects cannot embed `smolquint` settings inside `pyproject.toml`; revisiting this would require deciding precedence rules between two configuration files.
