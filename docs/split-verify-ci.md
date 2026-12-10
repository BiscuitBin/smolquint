# Splitting `smolquint verify` across CI jobs

Large Quint specifications can accumulate many verification checks across `[[verify.instances]]` (instance invariants, canaries, and witnesses) and `[[verify.mutants]]`. You can spread those checks across parallel CI jobs and require a single offline join job to prove every check ran exactly once and held.

## How split verify works

1. **Deterministic check plan:** `smolquint` derives every configured check from `smolquint.toml`:
   - `instance:<name>`
   - `canary:<instance>:<canary>`
   - `witness:<instance>:<witness>`
   - `mutant:<instance>:<name>`

   Checks are sorted canonically by check kind and `check_id` (independent of OS, checkout path, TOML table order, or `PYTHONHASHSEED`) and assigned round-robin to parts `1/M` through `M/M` (index `i` goes to part `(i % M) + 1`). Every part gets either `floor(K / M)` or `ceil(K / M)` checks, spreading instances, canaries, witnesses, and mutants evenly.
2. **Part execution and receipts:** Each worker runs:

   ```sh
   smolquint verify --part N/M --receipt /path/to/part-N.json
   ```

   - `--part N/M` requires `--receipt PATH` (otherwise `smolquint` exits `2`) so receipts are written only where CI expects them and never dirty the project worktree.
   - If `M` exceeds the total number of checks, empty parts still validate `smolquint.toml` and spec/patch paths, skip tool downloads, write a valid empty-check receipt for `N/M`, and exit `0`.
   - If a check in the part fails with a violation (`1`) or tool error (`3`), `smolquint` still writes the receipt atomically before exiting with that code so the join step can report every failure across the matrix.
   - Passing `--receipt PATH` without `--part` runs all checks as part `1/1` and writes a single receipt.
3. **Receipt identity:** Each versioned JSON receipt (`schema_version = 1`) records:
   - `part` (`index`, `total`) and `platform`
   - `config_hash`: SHA-256 of the normalized effective verify configuration (`schema_version`, `specs`, `[verify]`, `[[verify.instances]]`, and `[[verify.mutants]]`)
   - `pin_set_hash` and `pin_set`: SHA-256 and tool versions (`quint_version`, `evaluator_version`, `jre_version`, `apalache_version`) of the full shipped pin set
   - `outcome` and every `checks` entry (`check_id`, `kind`, `instance`, `spec`, `main`, `outcome`, `raw_status`, `target`, `invariants`, `detail`, `returncode`, `port`, `attempts`, `has_trace`)
4. **Offline join:** After all parts upload their receipts, the join job runs offline without downloading Quint, Java, or Apalache:

   ```sh
   smolquint verify join /path/to/receipts/part-*.json
   ```

   `smolquint verify join` validates every receipt against the checked-out `smolquint.toml` and active pin set, failing on:
   - missing, unreadable, non-regular, malformed, or schema-invalid receipts,
   - receipts from a different effective config (`config_hash` mismatch) or a different pin set (`pin_set_hash` or `pin_set` version mismatch),
   - disagreeing total part counts, missing parts (including empty parts), duplicate parts, or checks assigned to the wrong part,
   - missing, duplicated, unexpected, or metadata-mismatched checks, and
   - any check whose outcome is `violated` or `tool_error`.

### Exit codes

| Code | Meaning (`smolquint verify --part` and `smolquint verify join`) |
| ---: | --- |
| `0` | All checks in the part (or all expected checks across all parts in `join`) held |
| `1` | Complete, consistent run with one or more specification, canary, witness, or mutant violations and zero tool errors |
| `2` | CLI usage error (invalid `--part`, `--part` without `--receipt`, or missing receipt arguments) |
| `3` | Tool, config, install, interruption, receipt I/O/schema, mismatch, or missing/duplicate check error |

## GitHub Actions example

Copy and adapt this workflow into your project's `.github/workflows/verify.yml` (adjust `TOTAL_PARTS` and pin `SMOLQUINT_VERSION` to the release you use). Because every job runs the exact same pinned `smolquint` version on the same commit, all receipts carry matching `config_hash` and `pin_set_hash` values.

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
  # Pin one smolquint release across every shard and the join job so all jobs
  # share the exact same tool pin set.
  SMOLQUINT_VERSION: '0.1.0'
  TOTAL_PARTS: '4'

jobs:
  verify:
    name: verify (${{ matrix.part }}/4)
    runs-on: ubuntu-latest
    timeout-minutes: 30
    strategy:
      # Let every shard finish and upload its receipt so `verify-join` reports
      # all failures across the suite in one CI run.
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
          uvx --from "smolquint==${SMOLQUINT_VERSION}" \
            smolquint verify \
            --part "${PART}/${TOTAL_PARTS}" \
            --receipt "${RUNNER_TEMP}/verify-receipts/part-${PART}.json"

      - name: Upload part receipt
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: verify-receipt-${{ matrix.part }}
          path: ${{ runner.temp }}/verify-receipts/part-${{ matrix.part }}.json
          if-no-files-found: warn
          retention-days: 7

  # Single required status check for branch protection. `if: always()` ensures
  # GitHub never skips this job when an upstream shard fails or is cancelled.
  verify-join:
    name: verify-join
    needs: [verify]
    if: always()
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Fail if verify shards were cancelled or skipped
        if: always() && (needs.verify.result == 'cancelled' || needs.verify.result == 'skipped')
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
          uvx --from "smolquint==${SMOLQUINT_VERSION}" \
            smolquint verify join "${RUNNER_TEMP}/verify-receipts"/part-*.json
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
uv run --frozen smolquint verify join "${RUNNER_TEMP}/verify-receipts"/part-*.json
```

See [decision 0023](decisions/0023-split-verify-and-ci-receipts.md) for the partitioning algorithm, receipt schema, and join validation contract.
