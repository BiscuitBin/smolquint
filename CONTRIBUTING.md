# Contributing to smolquint

## Prerequisites

Install these tools once on your machine:

- `git`
- [uv](https://docs.astral.sh/uv/) — manages Python interpreters, `.venv`, and `uv.lock`
- [just](https://just.systems/) — runs recipes defined in [Justfile](Justfile)

You do not need to pre-install Python 3.14; `uv` downloads the version specified in [.python-version](.python-version) automatically.

## Setup

Clone the repository and initialize the worktree environment:

```sh
git clone https://github.com/BiscuitBin/smolquint.git
cd smolquint
just initialize
```

`just initialize` prepares everything `just check` needs in this worktree (the virtual environment, build/runtime wheel caches, shared Git commit hook, and hook tool environments). It needs the network and leaves tracked files alone. The first `just initialize` on a machine downloads and builds the hook tools and can take several minutes; subsequent runs and secondary worktrees reuse the shared cache.

Run `just --list` to view all available recipes.

## Running the check

```sh
just check
```

`just check` runs every check recipe listed in [Justfile](Justfile) in order, offline (`UV_OFFLINE=1`), and stops at the first failure. Before starting, it snapshots `HEAD`, the git index, and all tracked and non-ignored untracked files; if any step modifies the worktree or index, `just check` fails. Pre-existing uncommitted changes are allowed as long as checks leave them untouched.

Checks and commit hooks never modify files. To apply automatic repairs (Python, whitespace, line endings, and Markdown), run:

```sh
just fix
```

Then rerun `just check`. You can also run individual recipes from `just --list` while iterating.

### Testing on Python 3.11

`smolquint` supports Python 3.11 and later (`.python-version` defaults local development to 3.14). To run the check against Python 3.11 in the current worktree:

```sh
UV_PYTHON=3.11 just initialize
UV_PYTHON=3.11 just check
```

Run `just initialize` again afterward to return `.venv` to the default Python version.

### Updating dependencies

Edit [pyproject.toml](pyproject.toml), then run `just lock` (requires network) followed by `just sync` and `just check`. Never edit `uv.lock` by hand. See [decision 0003](docs/decisions/0003-dependency-pinning-policy.md) for the pinning policy.

Routine updates arrive through Renovate ([renovate.json](renovate.json)), which checks pinned versions weekly (early Monday UTC) and lists proposed updates on the repository's GitHub **Dependency Dashboard** issue:

- **Dashboard approval only, never automerged:** Every update — regular dependency bumps, `uv.lock` maintenance, and security updates — waits for a maintainer to approve it on the Dependency Dashboard before Renovate opens a pull request, and nothing merges automatically.
- **Covered pins:** Python runtime/dev dependencies and `uv.lock`, `hatchling` in `[build-system]`, hook commit SHAs in [.pre-commit-config.yaml](.pre-commit-config.yaml) and [.pre-commit-fix.yaml](.pre-commit-fix.yaml) (keeping `markdownlint-cli2` aligned across both files and keeping `lychee`'s revision aligned with `LYCHEE_VERSION`), GitHub Actions across `.github/`, and the `uv` and `just` (`rust-just==`) versions installed by [.github/actions/setup/action.yml](.github/actions/setup/action.yml).
- **Manual only:** The Python floor (`requires-python`, [ruff.toml](ruff.toml), [mypy.ini](mypy.ini), and CI matrix) and the default development Python ([.python-version](.python-version) and CI) are only moved by hand ([decision 0002](docs/decisions/0002-python-floor.md)).

### Vulnerability audits

Run `just audit` to check locked dependencies in `uv.lock` against OSV (`uv audit --locked`). Because it requires network access, `just audit` is intentionally excluded from `just check`. [.github/workflows/audit.yml](.github/workflows/audit.yml) runs `just audit` weekly (Mondays, 06:00 UTC), on pull requests, and on demand (`workflow_dispatch`), and is not a required check. See [decision 0009](docs/decisions/0009-vulnerability-audit-and-renovate.md).

### Live Quint smoke checks

Run `just live` to download the pinned Quint binary, Rust evaluator, Eclipse Temurin 21 JRE, and Apalache archive over HTTPS into a temporary cache and run real `smolquint init`, `smolquint quint`, `smolquint check`, and `smolquint verify` checks (including passing and failing typechecks, spec tests, holding/violated/vacuous-canary/unreachable-witness/tool-error verification instances, caught/surviving mutant checks, and split `--part N/M --receipt` + offline `verify join`) against the committed fixture projects: `fixtures/basic/`, `fixtures/verify/`, `fixtures/non-python/` (through `uvx` using a locally built wheel), and `fixtures/python-dev/` (with `smolquint` installed as a Python dev dependency). Because it requires network access, `just live` is excluded from the offline `just check` gate. [.github/workflows/live.yml](.github/workflows/live.yml) runs `just live` on Linux x86_64 and macOS arm64 as a non-required workflow. See [decision 0015](docs/decisions/0015-process-and-download-seams.md), [decision 0016](docs/decisions/0016-quint-passthrough-evaluator-and-spec-tests.md), [decision 0017](docs/decisions/0017-dual-install-routes-and-fixture-testing.md), [decision 0020](docs/decisions/0020-verify-lifecycle-and-exit-codes.md), [decision 0021](docs/decisions/0021-canary-and-witness-checks.md), [decision 0022](docs/decisions/0022-mutant-checks-and-patch-seam.md), and [decision 0023](docs/decisions/0023-split-verify-and-ci-receipts.md).

## Secondary worktrees

Work on one ticket per git worktree so branches and environments stay isolated:

```sh
git worktree add ../smolquint-<name> -b <branch> main
cd ../smolquint-<name>
just initialize
just check
```

Each worktree gets its own `.venv` when you run `just initialize`, so two worktrees never share an environment. If committing in a worktree fails with `Failed to spawn: prek`, that worktree has not been initialized yet — run `just initialize` in it to create its `.venv` and fix the error. When a branch is done, remove the worktree from the primary checkout:

```sh
git worktree remove ../smolquint-<name>
```

## Layout and conventions

- **Source and tests:** Package code lives in `src/smolquint/` and tests in `tests/`.
- **Tickets:** Work tickets live in `.scratch/<feature>/issues/` and are committed.
- **Scratch space:** Keep disposable notes and temporary files in `ai_tmp/` (git-ignored).
- **Decisions:** Architectural and tooling choices live in [docs/decisions/](docs/decisions/README.md).
- **Releases:** Versioning, PyPI publishing, and failure recovery are documented in [docs/releasing.md](docs/releasing.md) and tracked in [CHANGELOG.md](CHANGELOG.md).
- **Agent instructions:** Coding-agent rules live in [AGENTS.md](AGENTS.md).

### Structured concurrency

`smolquint` runs all process management, signal handling, waiting, file locking, and HTTPS downloads on AnyIO under the rules in [decision 0024](docs/decisions/0024-structured-concurrency-on-anyio.md), [decision 0025](docs/decisions/0025-httpx2-downloader-and-async-cache.md), [decision 0026](docs/decisions/0026-async-process-core.md), and [decision 0027](docs/decisions/0027-command-boundary-and-check.md):

- **Single CLI boundary:** Only `src/smolquint/cli.py` calls `anyio.run(..., backend="asyncio")` (once, inside `run_command`).
- **Scope-owned processes and downloads:** Run external processes through `smolquint.process.ProcessRunner` (`await runner.run(...)` / `async with runner.start(...) as proc`) and HTTPS transfers through `smolquint.download.Downloader` (`HttpxDownloader`). Banned APIs (`subprocess`, `threading`, `asyncio`, `concurrent.futures`, `multiprocessing`, `signal.signal`, `time.sleep`, `os.fork`, `os.system`, `os.popen`, `urllib.request`) are rejected by Ruff `TID251` across `src/` and `tests/`.
- **Bounded shields, structured waits, and limited threads:** Use task groups under finite deadline scopes (`move_on_after`/`fail_after`), give every `CancelScope(shield=True)` a finite time limit, and pass an explicit non-`None` `CapacityLimiter` without `abandon_on_cancel=True` to `anyio.to_thread.run_sync`. Never import `anyio.from_thread` or `anyio.lowlevel`. Keep pure domain logic synchronous.
- **Gates and backends:** `just check` enforces Ruff (`TID251` and `ASYNC`), the AST gate (`just concurrency-gate` via `scripts/check_structured_concurrency.py`), and the 95% branch-coverage floor independently on both `asyncio` and `trio` (run a single backend locally with `just py-test asyncio` / `just py-test trio` or `just coverage <backend>`).

## License

Contributions are licensed under the Apache License, Version 2.0 ([LICENSE](LICENSE)).
