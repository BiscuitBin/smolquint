# 0023: Split verify across CI jobs and receipt join

## Status

Accepted — amended by [decision 0028](0028-canary-before-instance-pass.md): each part executes its selected canaries before its selected instance passes (skipping passes in the same part when their canary does not hold), receipts use `schema_version = 2` to record skipped passes, and `verify join` validates skipped checks against a failed canary in the same receipt

## Context

`smolquint verify` runs four kinds of independent Apalache checks derived explicitly from `smolquint.toml`: instance invariants, canaries, witnesses, and mutants ([decision 0019](0019-explicit-verify-config.md), [decision 0020](0020-verify-lifecycle-and-exit-codes.md), [decision 0021](0021-canary-and-witness-checks.md), [decision 0022](0022-mutant-checks-and-patch-seam.md)). Larger projects accumulate dozens of checks whose sequential wall-clock time is too slow for a single CI job.

Spreading checks across parallel CI jobs introduces five integrity hazards:

1. **Non-deterministic sharding:** Using Python's salted `hash()`, filesystem traversal order, or raw TOML declaration order can assign checks differently across machines, silently dropping or duplicating checks across jobs.
2. **Implicit files vs. unsafe receipt targets:** Writing receipts to an implicit filename inside the repository would dirty git worktrees and fail on read-only checkouts, whereas silently running `--part N/M` without writing a receipt would let CI jobs omit proof of work. Conversely, unlinking an arbitrary existing file at `--receipt PATH` could delete a project source file (for example when `smolquint.toml` is malformed or on case-insensitive macOS paths such as `specs/Counter.qnt`), while failing to remove a stale passing receipt before config loading or import scanning could leave an older passing receipt behind after a failed or cancelled retry.
3. **Partial, stale, or inconsistent receipt sets:** A CI join step that only merges passing files could silently pass if a matrix leg failed before uploading, if an empty shard was missing, if a check was duplicated or moved between parts, if a spec, imported Quint module, symlink target mapping, or mutant patch changed (including mid-run), if receipts came from mixed `smolquint` releases or pin sets, or if a receipt's declared outcome disagreed with its raw Quint results or the mutant patch's `# property:` header.
4. **Conflated exit codes:** CI callers need to distinguish "every check ran once and held" (`0`), "complete consistent run with spec/canary/witness/mutant violations" (`1`), CLI misuse (`2`), and "tool, config, install, interruption, receipt, mismatch, or coverage error" (`3`).
5. **Trust boundary clarity:** Plain JSON receipts provide integrity and completeness checks, not cryptographic authenticity; callers must know what CI artifact permissions protect.

## Decision

- **CLI shape (`smolquint verify` command group with `join` subcommand):**
  - Keep `smolquint verify` backward-compatible with no arguments (runs all checks in declared order, writes no files).
  - Add `--part N/M` (1-based positive integers, `1 <= N <= M`) and `--receipt PATH` options to `smolquint verify`. Passing `--part` requires an explicit `--receipt PATH` (CLI usage error exit `2` otherwise) so `smolquint` never writes implicit receipt files into the project worktree and CI jobs cannot forget receipt output; callers keep the worktree clean by pointing `--receipt` outside the repository (for example `${RUNNER_TEMP}` or `/tmp`). Passing `--receipt PATH` without `--part` runs all checks as part `1/1` and writes a receipt.
  - Add `smolquint verify join RECEIPT [RECEIPT ...]` as a read-only offline subcommand requiring no network, tool cache, or supported Quint platform, running inside the same `cancellation_scope()` as `verify` so `SIGINT`, `SIGTERM`, and `SIGHUP` exit `3` (not `128 + signal`).
- **Canonical cross-machine check plan and round-robin sharding (`smolquint.split`):**
  - Derive one canonical list of all configured checks (`instance:<name>`, `canary:<instance>:<canary>`, `witness:<instance>:<witness>`, `mutant:<instance>:<name>`) sorted deterministically by `(_KIND_RANK[kind], check_id)` (UTF-8 codepoint order, never Python `hash()`).
  - Assign index `i` (0-based) to part `(i % M) + 1`. This guarantees pairwise-disjoint, maximally balanced parts (`max_size - min_size <= 1`), spreads all four check kinds evenly across shards, and produces identical assignments across Linux, macOS, checkout paths, TOML declaration order, and `PYTHONHASHSEED` values.
  - Allow empty parts when `M` exceeds the total check count: an empty part still validates `smolquint.toml`, spec/patch presence, and cache-outside-project rules, skips tool downloads, writes a valid empty-check receipt for `N/M`, and exits `0`.
- **Single receipt-only overwrite rule and early stale-receipt cleanup:**
  - At the very start of any `--receipt` run — before runtime setup, config loading, or import discovery — inspect `--receipt PATH` via `os.lstat` (refusing NUL characters, a final-component symlink including dangling symlinks, an existing directory or non-regular file such as a FIFO, or a non-directory parent). If a regular file already exists at `--receipt PATH`, remove it **only** if it opens with `O_NOFOLLOW` and parses as a `smolquint` verify receipt (`format = "smolquint.verify.receipt"`, `schema_version = 1`, and valid receipt structure); otherwise refuse with exit `3` and leave it completely untouched.
  - Doing this first (under `defer_cancellation()`) guarantees that a `SIGTERM`/`SIGINT`/`SIGHUP` during config loading or import discovery cannot leave a previous passing receipt on disk, while making it impossible to delete any non-receipt file (such as `smolquint.toml`, a spec under malformed TOML, or a case-variant path on macOS).
  - Write receipts atomically via `tempfile.NamedTemporaryFile` in `path.parent` followed by `os.replace` (`Path.replace`) inside `defer_cancellation()`, writing even when checks end in `violated` or `tool_error`. If a cancellation signal is pending when the deferred write finishes (or arrives before the command exits), remove the receipt before exiting `3` so a cancelled run never leaves a passing receipt behind.
- **Versioned JSON receipt schema (`format = "smolquint.verify.receipt"`, `schema_version = 1`) and pre-run content-complete identity hashes:**
  - Record `format`, `schema_version`, `smolquint_version`, `part` (`index`, `total`), `platform`, `config_hash`, `pin_set_hash`, `pin_set` (versions of Quint, Rust evaluator, JRE, and Apalache), top-level `outcome`, and per-check `VerifyCheckResult.to_dict()` entries (including `witness_reached`: boolean on witnesses recording whether the witness's own name appeared in Quint's `reached` list, `null` on other kinds).
  - Capture `ReceiptIdentity` (`smolquint_version`, `config_hash`, `pin_set_hash`, `pin_set`) **before any check runs** so editing a spec mid-run cannot rebind earlier check results to edited bytes.
  - Compute `config_hash` as the SHA-256 of canonical JSON (`sort_keys=True`, compact separators, ASCII) over:
    1. the normalized effective verify configuration (`schema_version`, sorted `specs` POSIX paths, `verify.timeout_seconds`, sorted `instances` with resolved defaults and sorted `invariants`/`witnesses`, and sorted `mutants` with resolved `name` and `timeout_seconds`), plus
    2. a mapping from each configured or discovered project-relative POSIX path (normalized lexically without collapsing symlinks, while enforcing project-root containment) to the SHA-256 of its file contents across every configured spec, every instance spec and its transitive Quint imports (reusing `discover_spec_files` from `smolquint.mutants`, which strips `//` and `/* ... */` comments only outside string literals so quoted paths like `"./lib//base"` stay intact), and every mutant patch.
    Keying by configured/discovered relative path ensures swapping the targets of two configured or imported symlinks changes `config_hash`, while staying independent of checkout root, TOML order, comments, `[[tests]]`, and `PYTHONHASHSEED`.
  - Compute `pin_set_hash` as the SHA-256 of canonical JSON over the entire `PinSet` (all tool versions and all platform entries' URLs, SHA-256s, filenames, kinds, and `required_executables`), so Linux x86_64 and macOS arm64 jobs running the same `smolquint` release produce the exact same `pin_set_hash`, while any pin change anywhere invalidates the hash.
- **Strict fail-closed offline join (`smolquint verify join`):**
  - Open receipt files non-blockingly (`O_RDONLY | O_NONBLOCK` + `fstat` `S_ISREG`) so directories and FIFOs fail cleanly without blocking; treat malformed, deeply nested, oversized-integer, or non-standard JSON (`JSONDecodeError`, `RecursionError`, `ValueError`, `NaN`/`Infinity`) as receipt errors with exit `3`.
  - Validate exact keys, `format`, `schema_version`, types, top-level outcome consistency, and internal per-check consistency by checking raw Quint fields (`returncode` vs `raw_status`, `has_trace`, `witness_reached`, required `target`) and re-deriving every check's outcome via the exact same classifiers `verify` uses (`classify_instance_outcome`, `classify_canary_outcome`, `classify_witness_outcome`, `classify_mutant_outcome`). Fail join (`3`) whenever any recorded outcome disagrees.
  - Parse each mutant patch's `# property:` header in the current checkout via `parse_mutant_header` (`smolquint.mutants`) and require the mutant receipt entry's `target` and `invariants` to equal that exact property (not merely any invariant of the instance).
  - Verify against the current checkout and running `smolquint` release that:
    1. every receipt's `smolquint_version` matches every other receipt and the running `smolquint` version,
    2. every receipt's `config_hash` matches the current effective config and source/import/patch content hash (and all receipts agree),
    3. every receipt's `pin_set_hash` and `pin_set` versions match the current `PinSet` (and all receipts agree),
    4. every receipt agrees on `part.total == M`, every part `1..M` appears exactly once (including empty parts), and each check appears in the part assigned by `select_verify_part`,
    5. every planned check appears exactly once with matching config and mutant-header metadata (no missing, duplicated, or unexpected checks), and
    6. every check has `outcome == "held"`.
  - Exit codes match [decision 0020](0020-verify-lifecycle-and-exit-codes.md): `0` when every check ran once and held, `1` when receipts are complete and consistent with violations and zero tool errors, `2` for CLI usage errors, and `3` for any tool error, interruption, receipt error, version/config/pin-set mismatch, inconsistent check, missing/duplicate/unexpected check, or part mismatch.
- **Documented GitHub Actions example (`docs/split-verify-ci.md`):**
  - Publish a complete GitHub Actions matrix + artifact + join workflow example in `docs/split-verify-ci.md` (linked from `README.md`) rather than modifying this repository's own `.github/workflows/` files. Upload part receipts only on `success()` (`if-no-files-found: error`) and fail `verify-join` whenever `needs.verify.result != 'success'` so a part job exiting nonzero can never contribute a passing receipt.

## Consequences

- Projects can split instances, canaries, witnesses, and mutants across arbitrary `M`-way CI matrices and gate merges on a single offline `smolquint verify join` job.
- Capturing `ReceiptIdentity` before running checks and keying content hashes by configured/discovered relative path catches spec edits (including mid-run), imported module edits, symlink target swaps, and mutant patch replacements.
- Allowing `--receipt` removal/overwrite only when an existing regular file parses as a `smolquint` verify receipt protects every non-receipt file regardless of TOML validity or filesystem case sensitivity.
- Hashing the full `PinSet` and enforcing matching `smolquint_version` allows heterogeneous Linux/macOS shards from the same `smolquint` release to join cleanly while immediately rejecting mixed `smolquint` releases or tampered tool pins.
- **Security model:** Receipts provide integrity and completeness, **not authenticity**: they are not signed, and CI artifact permissions (who may upload artifacts into a workflow run consumed by `verify-join`) are the trust boundary. Revisit adding signed attestations if workflows ever consume receipts across untrusted trust boundaries.
- **Documented limitations:**
  - Two concurrent `smolquint verify` invocations writing to the same `--receipt` path are unsupported; each parallel job must target a distinct receipt filename (for example `part-1.json`, `part-2.json`).
  - The optional Python-level `smolquint_version` override on `join_verify_receipts` (not exposed via `run_verify_join` or the CLI) is for tests only.
