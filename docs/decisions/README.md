# Architecture decisions

Short records of architectural and tooling choices that a future contributor might question.

## Format

Create a file named `NNNN-slug.md` using the next four-digit number. Never renumber existing records; to change a decision, add a new record and mark the old one superseded with a link to its replacement.

Keep each record short and use this structure:

```markdown
# NNNN: Title

## Status

Accepted

## Context

Why this choice came up and what constraints apply.

## Decision

What we chose.

## Consequences

Trade-offs, costs, and what would prompt revisiting the choice.
```

Add the new record to the index below.

## Index

| Record | Decision |
| --- | --- |
| [0001](0001-toolchain.md) | Python and task toolchain (`uv`, `hatchling`, `just`, `ruff`, `mypy`, `pytest`) |
| [0002](0002-python-floor.md) | Python 3.11 floor and 3.14 development default |
| [0003](0003-dependency-pinning-policy.md) | Dependency pinning policy |
| [0004](0004-no-biscuit-games-tooling.md) | Self-contained tooling without `biscuit-games-tooling` |
| [0005](0005-allium-specs-and-gate.md) | Allium specifications and the `alliumpy` gate |
| [0006](0006-commit-hooks-and-text-hygiene.md) | Commit hooks, secret redaction, and `just fix` |
| [0007](0007-coverage-and-wheel-smoke.md) | Coverage floor and offline wheel smoke test |
| [0008](0008-ci-workflow-and-check-gate.md) | CI workflow, toolchain setup action, and `check` summary gate |
| [0009](0009-vulnerability-audit-and-renovate.md) | Vulnerability auditing (`uv audit`) and Renovate configuration |
| [0010](0010-pypi-release-workflow.md) | PyPI release workflow, trusted publishing, and release guards |
| [0011](0011-quint-java-apalache-toolchain.md) | Acquiring and running Quint, Java, and Apalache (standalone binary, Temurin 21 JRE, `QUINT_HOME`, exit codes + `--out` JSON) |
| [0012](0012-smolquint-toml-config.md) | `smolquint.toml` as the project configuration file |
| [0013](0013-per-user-tool-cache.md) | Per-user tool cache keyed by version and checksum |
| [0014](0014-single-shipped-pin-set.md) | One shipped pin set per release |
| [0015](0015-process-and-download-seams.md) | Process and download seams with in-memory fakes (amended by 0024 and 0025) |
| [0016](0016-quint-passthrough-evaluator-and-spec-tests.md) | Quint passthrough (`StdioMode.INHERIT`), pre-installed Rust evaluator in project `QUINT_HOME`, and `smolquint check` spec tests |
| [0017](0017-dual-install-routes-and-fixture-testing.md) | Dual installation routes (`uvx`/`pipx` and Python dev dependency) and offline/live fixture testing |
| [0018](0018-doctor-and-capability-checks.md) | `smolquint doctor`, virtualization probe seam, and Studio capability checks (amended by 0031) |
| [0019](0019-explicit-verify-config.md) | Explicit `smolquint.toml` verify config over naming conventions |
| [0020](0020-verify-lifecycle-and-exit-codes.md) | Verify server lifecycle, port allocation, `QUINT_HOME` wiring, and exit codes |
| [0021](0021-canary-and-witness-checks.md) | Canary and witness checks in `smolquint verify` (amended by 0028) |
| [0022](0022-mutant-checks-and-patch-seam.md) | Mutant checks, patch header contract, and patch-applier seam (amended by 0026 and 0030) |
| [0023](0023-split-verify-and-ci-receipts.md) | Split verify across CI jobs and receipt join (amended by 0028, 0029, and 0030) |
| [0024](0024-structured-concurrency-on-anyio.md) | Structured concurrency on AnyIO, process-group teardown, and signals |
| [0025](0025-httpx2-downloader-and-async-cache.md) | Downloads on `httpx2` and a cancellable cache lock |
| [0026](0026-mutant-patch-line-offset-matching.md) | Exact-context line-offset matching in `UnifiedDiffPatchApplier` |
| [0027](0027-instance-pass-sharding.md) | Instance pass sharding (`pass_shards`) |
| [0028](0028-canary-before-instance-pass.md) | Run each instance's canary before its invariant pass (amended by 0029) |
| [0029](0029-verify-streaming-progress-and-timings.md) | Stream per-check verify progress, elapsed timings, and receipt durations |
| [0030](0030-mutant-static-preflight-and-property-integrity.md) | Static mutant preflight and AST property-integrity checks |
| [0031](0031-studio-in-smolvm-and-spec-flow.md) | Quint Studio in smolvm, and moving specs between the repo and Studio with `export_project` and `import_project` |
