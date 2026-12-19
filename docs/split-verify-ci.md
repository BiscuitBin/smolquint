# Splitting `smolquint verify` across CI jobs

Large Quint specifications can accumulate many verification checks across `[[verify.instances]]` (instance invariants, canaries, and witnesses) and `[[verify.mutants]]`. You can spread those checks across parallel CI jobs and require a single offline join job to prove every check ran exactly once and held.

## How split verify works

1. **Deterministic check plan:** `smolquint` derives every configured check from `smolquint.toml`:
   - `instance:<name>` (when `pass_shards` is omitted or `1`), or `pass_shards` shard checks `instance:<name>:shard-<k>-of-<n>` with `k` zero-padded to `len(str(n))` (e.g. `instance:foo:shard-1-of-4`, `instance:pachinko_walk:shard-01-of-10` .. `shard-10-of-10`, when `pass_shards = n > 1`)
   - `canary:<instance>:<canary>`
   - `witness:<instance>:<witness>`
   - `mutant:<instance>:<name>`

   Checks are sorted canonically by check kind and `check_id` (independent of OS, checkout path, TOML table order, or `PYTHONHASHSEED`) and assigned round-robin to parts `1/M` through `M/M` (index `i` goes to part `(i % M) + 1`). Every part gets either `floor(K / M)` or `ceil(K / M)` checks, spreading instances (and pass shards), canaries, witnesses, and mutants evenly.
2. **Part execution and receipts:** Each worker runs:

   ```sh
   smolquint verify --part N/M --receipt /path/to/part-N.json
   ```

   - `--part N/M` requires an explicit `--receipt PATH` (otherwise `smolquint` exits `2`) so `smolquint` never writes implicit receipt files into your repository. Pass a path outside the repository (such as `"${RUNNER_TEMP}/verify-receipts/part-${PART}.json"` in CI or `/tmp/part-1.json` locally) to keep your project worktree clean.
   - At the very start of a `--receipt` run — before config loading, runtime setup, or import scanning — `smolquint` inspects `--receipt PATH`. It refuses a final-component symlink or existing non-regular file (directory, FIFO), and if a regular file already exists at that path, `smolquint` removes it **only** if it parses as a current `smolquint` verify receipt (`format = "smolquint.verify.receipt"`, `schema_version = 2`, with exact required keys including `duration_seconds`). Any other existing file (including `smolquint.toml`, specs, case-variant spec paths, mutant patches, unrelated JSON files, or stale receipts from earlier builds such as `schema_version = 1` or pre-change receipts missing `duration_seconds`) is refused with exit `3` and left untouched. Removing an old receipt first ensures a retry that fails preflight or receives `SIGTERM` during config loading or import discovery cannot leave a previous passing receipt behind.
   - Before running any check, `smolquint` snapshots the pre-run `config_hash` (including source, imported module, and mutant patch contents) so mid-run edits cannot rebind earlier check results to edited files.
   - **Static mutant preflight on every non-empty part:** Whenever `[[verify.mutants]]` is non-empty and the selected part has at least one check, `smolquint` runs a static mutant preflight over **all** configured mutants (not only mutants assigned to `N/M`) after the toolchain is ready and before any Apalache check starts: header parsing, property membership in the logical instance's full `invariants` list, copying allowed specs outside the project, patch application, non-empty diff check (rejecting no-op patches), `quint typecheck --out=<json>` (at most 4 concurrent Quint runs across distinct original specs and mutant copies), and AST-level property integrity (refusing mutants that edit the named property or any top-level `val`/`def` it uses directly or indirectly). Every mutant finishes preflight; if any fail, `smolquint` prints each failed mutant in config order on stderr (`TOOL_ERROR ... in <dur>` with indented reason), prints `Error: <K> of <N> mutant(s) failed preflight; no checks were run.`, runs zero Apalache checks, writes no receipt, prints no summary, and exits `3`. A passing preflight prints nothing and its elapsed time counts in the summary total.
   - If `M` exceeds the total number of checks, empty parts still validate `smolquint.toml` and spec/patch paths, skip both tool downloads and mutant preflight, write a valid empty-check receipt for `N/M`, and exit `0`.
   - Receipts are written atomically via a temporary file in the same directory plus `os.replace`. Part runs stream each check line (with elapsed time, or without a time on `SKIPPED` lines) as it completes, print `Wrote receipt <path>` after the last check, and finish with the timed summary (`Verified part N/M (K check(s)) in <dur>: ...`). If a check in the part fails with a violation (`1`) or tool error (`3`), `smolquint` still writes the receipt recording those failures before exiting with that code. If `SIGINT`, `SIGTERM`, or `SIGHUP` cancels the run (even while the deferred atomic write is finishing), already-completed check lines remain printed before the interruption message, and `smolquint` writes no receipt and prints no summary before exiting `3`.
   - Passing `--receipt PATH` without `--part` runs all checks as part `1/1` and writes a single receipt (including all shard checks for sharded instances, so unsplit receipts join cleanly offline).
   - **Canary-first ordering and skipping within one part:** Part assignment (`plan_verify_checks` and `select_verify_part`) never moves checks between parts. Within each part, `smolquint` executes its selected `canary` checks before its selected `instance` passes (keeping `witness` and `mutant` checks in their relative order). When an instance's canary outcome is not `held` (`violated` or `tool_error`), any invariant pass or pass shard of that same instance running later in the same process is skipped without starting Apalache (`outcome = "skipped"`, `raw_status = null`, `returncode = null`, `port = null`, `attempts = 0`, `has_trace = false`, `duration_seconds = null`, and `detail` naming the canary and its outcome), while witnesses and mutants still run. Under `--part N/M`, an instance's canary and its pass (or pass shards) may land in different parts that run concurrently in CI, so both the canary-before-pass ordering guarantee and failed-canary skipping hold **only within one part**.
3. **Receipt identity:** Each versioned JSON receipt (`format = "smolquint.verify.receipt"`, `schema_version = 2`) records:
   - `format`, `schema_version`, `smolquint_version`, `part` (`index`, `total`), and `platform`
   - `config_hash`: SHA-256 of the normalized effective verify configuration (`schema_version`, `specs`, `[verify]`, `[[verify.instances]]` — omitting `pass_shards` and sorting `invariants` when `pass_shards` is omitted or `1`, and including `pass_shards` plus the ordered `invariants` list when `pass_shards > 1` — and `[[verify.mutants]]`) **and** a mapping from every configured or discovered project-relative path (configured specs, instance specs and their transitive Quint imports, and mutant patches) to the SHA-256 of its file contents, captured before any check runs
   - `pin_set_hash` and `pin_set`: SHA-256 and tool versions (`quint_version`, `evaluator_version`, `jre_version`, `apalache_version`) of the full shipped pin set
   - `outcome` and every `checks` entry (`check_id`, `kind`, `instance`, `spec`, `main`, `outcome`, `raw_status`, `target`, `invariants`, `detail`, `returncode`, `port`, `attempts`, `has_trace`, `witness_reached`, `duration_seconds`)
4. **Offline join:** After all parts upload their receipts, the join job runs offline without downloading Quint, Java, or Apalache (`SIGINT`, `SIGTERM`, and `SIGHUP` exit `3`, as for `verify`):

   ```sh
   smolquint verify join /path/to/receipts/part-*.json
   ```

   `smolquint verify join` validates every receipt against the checked-out `smolquint.toml`, specs, patches, running `smolquint_version`, and active pin set, failing on:
   - missing, unreadable, non-regular, malformed, deeply nested, oversized-integer, or schema-invalid receipts (including receipts missing `duration_seconds` or carrying unknown keys, any non-skipped check whose `duration_seconds` is missing/null/negative/non-finite, and any skipped check whose shape deviates from `kind = "instance"`, `raw_status = null`, `target = null`, `returncode = null`, `port = null`, `attempts = 0`, `has_trace = false`, `witness_reached = null`, `duration_seconds = null`, and a non-empty `detail`),
   - any skipped check whose `kind` is not `"instance"`, or whose receipt does not contain that instance's canary with a non-`"held"` outcome (`JOIN_ERROR`, exit `3`),
   - any non-skipped check whose recorded `outcome` disagrees with re-classification from its raw fields (`returncode`, `raw_status`, `has_trace`, and `witness_reached`) using the verify/mutant classifiers,
   - receipts from mixed `smolquint` versions or a version other than the running `smolquint`,
   - receipts from a different effective config, different spec/import/patch contents, or swapped symlink targets (`config_hash` mismatch), or a different pin set (`pin_set_hash` or `pin_set` version mismatch),
   - disagreeing total part counts, missing parts (including empty parts), duplicate parts, or checks assigned to the wrong part (checking part membership rather than execution order),
   - missing, duplicated, unexpected, or metadata-mismatched checks (including instance shard checks whose `invariants` disagree with their planned shard subset, and mutant checks whose `target` does not match the `# property:` header parsed from the current checkout's mutant patch), and
   - any check whose outcome is `violated` or `tool_error` (skipped checks contribute nothing to overall outcome or exit code).

   `smolquint verify join` prints checks in canonical plan order (`instance` before `canary`), appending each non-skipped check's recorded time (`in <dur>` after the label) from its receipt while omitting the time on `SKIPPED` lines (so a joined report lists a `SKIPPED` instance pass above its failed canary), and keeps the join summary unchanged without a total elapsed time.

   > Receipts give integrity and completeness checks, **not authenticity**: they are unsigned JSON files, so CI artifact permissions are the trust boundary.

### Limitations

- **Distinct receipt paths per invocation:** Two concurrent `smolquint verify` invocations writing to the same `--receipt` path are unsupported; assign each parallel job its own receipt filename (for example `part-1.json`, `part-2.json`).
- **Python-level version override:** The optional `smolquint_version` parameter on `smolquint.split.join_verify_receipts` (not exposed via `run_verify_join` or the CLI) is for tests only.

### Exit codes

| Code | Meaning (`smolquint verify --part` and `smolquint verify join`) |
| ---: | --- |
| `0` | All checks in the part (or all expected checks across all parts in `join`) held |
| `1` | Complete, consistent run with one or more specification, canary, witness, or mutant violations and zero tool errors |
| `2` | CLI usage error (invalid `--part`, `--part` without `--receipt`, or missing receipt arguments) |
| `3` | Tool, config, install, mutant preflight, interruption (`SIGINT`/`SIGTERM`/`SIGHUP`), receipt I/O/schema/consistency, version/config/pin-set mismatch, or missing/duplicate check error |

## Sharding large invariant lists (`pass_shards`)

When a single `[[verify.instances]]` entry declares many invariants, one Apalache check can dominate CI wall time. Set the optional integer `pass_shards` on `[[verify.instances]]` in `smolquint.toml` to partition its invariant pass across multiple checks without duplicating the instance table:

```toml
[[verify.instances]]
name = "pachinko_walk"
spec = "quint/pachinko.qnt"
main = "pachinko_walk"
init = "init"
step = "step"
max_steps = 5
invariants = ["InvA", "InvB", "InvC", "InvD", "InvE", "InvF"]
pass_shards = 3
canary = "Canary"
witnesses = ["witness_Reach"]
```

- **Validation:** `pass_shards` defaults to `1` and must be an integer with `1 <= pass_shards <= len(invariants)`. Non-integers (including booleans and floats), values `< 1`, and values `> len(invariants)` fail config validation (`ConfigError`, exit `3`).
- **Round-robin partitioning:** For `pass_shards = n`, invariants are assigned round-robin in configured order: the invariant at 1-based position `j` goes to 1-based shard `((j - 1) mod n) + 1` (i.e. shard `k` checks `invariants[k - 1 :: n]`). Every shard is disjoint and non-empty, and every invariant runs in exactly one shard.
- **Unsharded compatibility:** When `pass_shards` is omitted or `1`, `smolquint` keeps the single `instance:<name>` check ID, `config_hash`, receipt schema (`schema_version = 2`), summary line, and exit codes unchanged (while per-check lines follow canary-first execution order in unsplit runs and within each part).
- **Shard check IDs:** When `pass_shards = n > 1`, each shard runs as a `VerifyCheckKind.INSTANCE` check with ID `instance:<name>:shard-<k>-of-<n>`, where `k` is zero-padded to `len(str(n))` (for example `instance:foo:shard-1-of-4` or `instance:pachinko_walk:shard-01-of-10` through `shard-10-of-10`), so lexicographical sorting preserves numeric shard order. Shard checks spread across `--part N/M` like any other check and are proven complete by `smolquint verify join`.
- **Mutants, canaries, and witnesses:** `[[verify.mutants]]` continues to reference the logical `instance` name (`"pachinko_walk"`), validates its `# property:` header against the instance's full `invariants` list, and runs single-property checks without sharding. Canaries and witnesses continue to run once per logical instance.

## GitHub Actions example

Copy and adapt this workflow into your project's `.github/workflows/verify.yml` (adjust `TOTAL_PARTS` and pin `SMOLQUINT_VERSION` to the release you use). Because every job runs the exact same pinned `smolquint` version on the same commit, all receipts carry matching `smolquint_version`, `config_hash`, and `pin_set_hash` values.

A part job uploads its receipt only when `Run verification part` succeeds (`if: ${{ success() }}` with `if-no-files-found: error`), and `verify-join` fails whenever `needs.verify.result != 'success'`, so a part that exits nonzero, fails a later step, or is cancelled can never contribute a passing receipt.

```yaml
name: Verify

on:
  pull_request:
  push:
    branches: ['main']
  workflow_dispatch:

permissions:
  contents: read

env:
  # Pin one smolquint release across every part and the join job so all jobs
  # share the exact same smolquint_version and tool pin set.
  SMOLQUINT_VERSION: '0.1.0'
  TOTAL_PARTS: '4'

jobs:
  verify:
    name: verify (${{ matrix.part }}/4)
    runs-on: ubuntu-latest
    timeout-minutes: 30
    strategy:
      # Let every part finish so the PR shows all failing parts in one run.
      fail-fast: false
      matrix:
        part: [1, 2, 3, 4]
    steps:
      - name: Check out repository
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false

      - name: Set up uv
        uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2
        with:
          version: '0.13.13'

      - name: Cache per-user smolquint tools outside the repository
        uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: ~/.cache/smolquint
          key: ${{ runner.os }}-${{ runner.arch }}-smolquint-${{ env.SMOLQUINT_VERSION }}

      - name: Run verification part ${{ matrix.part }}/${{ env.TOTAL_PARTS }}
        shell: bash
        env:
          PART: ${{ matrix.part }}
        run: |
          mkdir -p "${RUNNER_TEMP}/verify-receipts"
          rm -f "${RUNNER_TEMP}/verify-receipts/part-${PART}.json"
          uvx --from "smolquint==${SMOLQUINT_VERSION}" \
            smolquint verify \
            --part "${PART}/${TOTAL_PARTS}" \
            --receipt "${RUNNER_TEMP}/verify-receipts/part-${PART}.json"

      - name: Upload part receipt
        if: ${{ success() }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: verify-receipt-${{ matrix.part }}
          path: ${{ runner.temp }}/verify-receipts/part-${{ matrix.part }}.json
          if-no-files-found: error
          retention-days: 7

  # Single required status check for branch protection. `if: always()` ensures
  # GitHub never skips this job when an upstream part fails or is cancelled.
  verify-join:
    name: verify-join
    needs: [verify]
    if: always()
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Fail if any verify part did not succeed
        if: ${{ needs.verify.result != 'success' }}
        shell: bash
        env:
          VERIFY_RESULT: ${{ needs.verify.result }}
        run: |
          printf 'verify-join: upstream verify job %s\n' "$VERIFY_RESULT" >&2
          exit 1

      - name: Check out repository
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false

      - name: Set up uv
        uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2
        with:
          version: '0.13.13'

      - name: Download all part receipts
        uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          pattern: verify-receipt-*
          path: ${{ runner.temp }}/verify-receipts
          merge-multiple: true

      - name: Join and validate receipts offline
        shell: bash
        run: |
          shopt -s nullglob
          receipts=("${RUNNER_TEMP}/verify-receipts"/part-*.json)
          uvx --from "smolquint==${SMOLQUINT_VERSION}" \
            smolquint verify join "${receipts[@]}"
```

### Using the Python dev-dependency route

If your project installs `smolquint` in `pyproject.toml` (`[dependency-groups].dev`) instead of invoking it through `uvx`, replace the `uvx` invocations above with `uv sync --locked` followed by:

```sh
uv run --frozen smolquint verify \
  --part "${PART}/${TOTAL_PARTS}" \
  --receipt "${RUNNER_TEMP}/verify-receipts/part-${PART}.json"
```

and in `verify-join`:

```sh
shopt -s nullglob
receipts=("${RUNNER_TEMP}/verify-receipts"/part-*.json)
uv run --frozen smolquint verify join "${receipts[@]}"
```

See [decision 0023](decisions/0023-split-verify-and-ci-receipts.md) for the check-splitting algorithm, receipt schema, trust boundary, limitations, and join validation contract, [decision 0027](decisions/0027-instance-pass-sharding.md) for instance `pass_shards` partitioning and receipt identity rules, [decision 0028](decisions/0028-canary-before-instance-pass.md) for canary-before-pass ordering, [decision 0029](decisions/0029-verify-streaming-progress-and-timings.md) for streaming progress, elapsed duration formatting, and receipt `duration_seconds`, and [decision 0030](decisions/0030-mutant-static-preflight-and-property-integrity.md) for static mutant preflight, AST property-integrity checks, and non-empty part preflight scope.
