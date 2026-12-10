# 0023: Split verify across CI jobs and receipt join

## Status

Accepted

## Context

`smolquint verify` runs four kinds of independent Apalache checks derived explicitly from `smolquint.toml`: instance invariants, canaries, witnesses, and mutants ([decision 0019](0019-explicit-verify-config.md), [decision 0020](0020-verify-lifecycle-and-exit-codes.md), [decision 0021](0021-canary-and-witness-checks.md), [decision 0022](0022-mutant-checks-and-patch-seam.md)). Larger projects accumulate dozens of checks whose sequential wall-clock time is too slow for a single CI job.

Spreading checks across parallel CI jobs introduces four integrity hazards:

1. **Non-deterministic sharding:** Using Python's salted `hash()`, filesystem traversal order, or raw TOML declaration order can assign checks differently across machines, silently dropping or duplicating checks across jobs.
2. **Worktree pollution vs. omitted receipts:** Writing receipts to an implicit filename inside the repository would dirty git worktrees and fail on read-only checkouts, whereas silently running `--part N/M` without writing a receipt would let CI jobs omit proof of work.
3. **Partial or stale receipt sets:** A CI join step that only merges passing files could silently pass if a matrix leg failed before uploading, if an empty shard was missing, if a check was duplicated or moved between parts, or if receipts came from different `smolquint.toml` configs or different `smolquint` releases (tool pin sets).
4. **Conflated exit codes:** CI callers need to distinguish "every check ran once and held" (`0`), "complete consistent run with spec/canary/witness/mutant violations" (`1`), CLI misuse (`2`), and "tool, config, receipt, mismatch, or coverage error" (`3`).

## Decision

- **CLI shape (`smolquint verify` command group with `join` subcommand):**
  - Keep `smolquint verify` backward-compatible with no arguments (runs all checks in declared order, writes no files).
  - Add `--part N/M` (1-based positive integers, `1 <= N <= M`) and `--receipt PATH` options to `smolquint verify`. Passing `--part` requires an explicit `--receipt PATH` (CLI usage error exit `2` otherwise) so receipts never pollute project directories implicitly and CI jobs cannot forget receipt output. Passing `--receipt PATH` without `--part` runs all checks as part `1/1` and writes a receipt.
  - Add `smolquint verify join RECEIPT [RECEIPT ...]` as a read-only offline subcommand requiring no network, tool cache, or supported Quint platform.
- **Canonical cross-machine check plan and round-robin sharding (`smolquint.split`):**
  - Derive one canonical list of all configured checks (`instance:<name>`, `canary:<instance>:<canary>`, `witness:<instance>:<witness>`, `mutant:<instance>:<name>`) sorted deterministically by `(_KIND_RANK[kind], check_id)` (UTF-8 codepoint order, never Python `hash()`).
  - Assign index `i` (0-based) to part `(i % M) + 1`. This guarantees pairwise-disjoint, maximally balanced parts (`max_size - min_size <= 1`), spreads all four check kinds evenly across shards, and produces identical assignments across Linux, macOS, checkout paths, TOML declaration order, and `PYTHONHASHSEED` values.
  - Allow empty parts when `M` exceeds the total check count: an empty part still validates `smolquint.toml`, spec/patch presence, and cache-outside-project rules, skips tool downloads, writes a valid empty-check receipt for `N/M`, and exits `0`.
- **Versioned JSON receipt schema (`schema_version = 1`) and identity hashes:**
  - Write receipts atomically (`NamedTemporaryFile` in `path.parent` + `Path.replace` inside `defer_cancellation()`, rejecting NUL paths, symlinks, and directories) even when checks in the part end in `violated` or `tool_error` (never writing a receipt on preflight failure or signal cancellation).
  - Record `schema_version`, `smolquint_version`, `part` (`index`, `total`), `platform`, `config_hash`, `pin_set_hash`, `pin_set` (versions of Quint, Rust evaluator, JRE, and Apalache), top-level `outcome`, and per-check `VerifyCheckResult.to_dict()` entries.
  - Compute `config_hash` as the SHA-256 of canonical JSON (`sort_keys=True`, compact separators, ASCII) over the normalized effective verify configuration (`schema_version`, sorted `specs` POSIX paths, `verify.timeout_seconds`, sorted `instances` with resolved defaults and sorted `invariants`/`witnesses`, and sorted `mutants` with resolved `name` and `timeout_seconds`), independent of checkout root, formatting, comments, or `[[tests]]`.
  - Compute `pin_set_hash` as the SHA-256 of canonical JSON over the entire `PinSet` (all tool versions and all platform entries' URLs, SHA-256s, filenames, kinds, and `required_executables`), so Linux x86_64 and macOS arm64 jobs running the same `smolquint` release produce the exact same `pin_set_hash`, while any pin change anywhere invalidates the hash.
- **Strict fail-closed offline join (`smolquint verify join`):**
  - Open receipt files non-blockingly (`O_RDONLY | O_NONBLOCK` + `fstat` `S_ISREG`) so directories and FIFOs fail cleanly without blocking; validate exact keys, types, schema version, top-level outcome consistency, and per-check `held` classification consistency (`raw_status` and `has_trace`).
  - Verify against the current project's `smolquint.toml` and active `PinSet` that:
    1. every receipt's `config_hash` matches the current effective config (and all receipts agree),
    2. every receipt's `pin_set_hash` and `pin_set` versions match the current `PinSet` (and all receipts agree),
    3. every receipt agrees on `part.total == M`, every part `1..M` appears exactly once (including empty parts), and each check appears in the part assigned by `select_verify_part`,
    4. every planned check appears exactly once with matching config metadata (no missing, duplicated, or unexpected checks), and
    5. every check has `outcome == "held"`.
  - Exit codes match [decision 0020](0020-verify-lifecycle-and-exit-codes.md): `0` when every check ran once and held, `1` when receipts are complete and consistent with violations and zero tool errors, `2` for CLI usage errors, and `3` for any tool error, receipt error, config/pin-set mismatch, missing/duplicate/unexpected check, or part mismatch.
- **Documented GitHub Actions example (`docs/split-verify-ci.md`):**
  - Publish a complete GitHub Actions matrix + artifact + join workflow example in `docs/split-verify-ci.md` (linked from `README.md`) rather than modifying this repository's own `.github/workflows/` files.

## Consequences

- Projects can split instances, canaries, witnesses, and mutants across arbitrary `M`-way CI matrices and gate merges on a single offline `smolquint verify join` job.
- Requiring `--receipt` alongside `--part` prevents silent receipt omission and keeps project worktrees clean; users who want a local partial run pass a path such as `--receipt /tmp/part-1.json`.
- Hashing the full `PinSet` allows heterogeneous Linux/macOS shards from the same `smolquint` release to join cleanly while immediately rejecting mixed `smolquint` releases or tampered tool pins.
- Because `config_hash` hashes the effective `smolquint.toml` verify config rather than `.qnt`/`.patch` file bytes, CI pipelines must still ensure all matrix jobs and the join job check out the same commit SHA (the standard GitHub Actions guarantee). Revisit adding source-tree content hashes if workflows ever combine receipts across commits.
