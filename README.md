# smolquint

`smolquint` is a command-line tool that installs, manages, and configures Quint and Quint Studio inside a project.

## Status

Early development. Today `smolquint` provides `smolquint init` (creating `smolquint.toml` and a starter Quint spec with a passing test, invariant, canary, and witness), `smolquint quint …` (passing any command through to the pinned Quint binary with an isolated `QUINT_HOME` and pre-installed Rust evaluator), `smolquint check` (installing the release-pinned Quint binary and Rust evaluator into a per-user cache with SHA-256 verification, typechecking every configured spec, and running configured `[[tests]]` targets), `smolquint verify` (installing the release-pinned Eclipse Temurin 21 JRE and Apalache into the per-user cache, model-checking explicitly configured instances along with their required canary, optional witness, and optional mutant checks, and supporting deterministic split CI runs via `--part N/M --receipt <path>` plus offline `smolquint verify join`), `smolquint doctor` (reporting platform, virtualization availability, pinned tool cache state, and runnable features in human or `--json` form), and `--version` / `version` (`smolquint.__version__`). Quint Studio and VM features are not built yet.

## Installation and usage

`smolquint` supports two equally supported ways to install and run it — with the same commands (`doctor`, `init`, `quint`, `check`, `verify`, `--version`, `version`) and the same per-user Quint tool cache outside your project.

### Option 1: Standalone tool (`uvx` or `pipx`) — any project

Use this route in non-Python projects (Rust, Go, TypeScript, spec-only repositories) or anywhere you do not want to add `smolquint` to a `pyproject.toml`. No `pyproject.toml` or virtual environment is created in your project.

With [`uvx`](https://docs.astral.sh/uv/guides/tools/):

```sh
uvx smolquint init
uvx smolquint check
uvx smolquint verify
```

With [`pipx`](https://pipx.pypa.io/):

```sh
pipx run smolquint init
pipx run smolquint check
pipx run smolquint verify
```

You can also install it globally once with `uv tool install smolquint` or `pipx install smolquint` and then run `smolquint init`, `smolquint check`, and `smolquint verify` directly.

### Option 2: Python dev dependency — Python projects

Use this route when your project already manages Python tooling in `pyproject.toml` (for example under `[dependency-groups].dev`).

With [`uv`](https://docs.astral.sh/uv/):

```sh
uv add --dev smolquint
uv run smolquint init
uv run smolquint check
uv run smolquint verify
```

Or install into your project's virtual environment (for example `pip install --group dev smolquint` or `pip install smolquint`) and run the same commands directly:

```sh
smolquint doctor
smolquint init
smolquint check
smolquint verify
smolquint quint --version
```

### What `doctor`, `init`, `quint`, `check`, and `verify` do

- `smolquint doctor` (or `smolquint doctor --json`) inspects the host platform, hardware virtualization availability, pinned tools in your per-user cache (whether installed and matching the pinned SHA-256), and which features (`check`, `verify`, `studio`) can run here without downloading or modifying files.
- `smolquint init` writes `smolquint.toml` (with a starter `[[tests]]` target and a starter `[[verify.instances]]` entry `counter_non_negative` including its canary and witness) and `specs/counter.qnt`, so `init`, `check`, and `verify` work out of the box, and refuses to overwrite an existing config or starter spec.
- `smolquint quint …` runs the release-pinned Quint binary directly with arguments, stdin/stdout/stderr, signals, and exit code passed through unchanged inside a controlled environment and an isolated `QUINT_HOME` pre-populated with the pinned Rust evaluator.
- `smolquint check` downloads the single release-pinned Quint binary and Rust evaluator for Linux x86_64 or macOS arm64 into your per-user cache (`SMOLQUINT_CACHE_DIR`, `~/Library/Caches/smolquint` on macOS, or `$XDG_CACHE_HOME/smolquint` / `~/.cache/smolquint` on Linux), verifies SHA-256 digests before use, reuses the cache on later runs (including across installation routes), typechecks every spec listed in `smolquint.toml`, and runs every configured `[[tests]]` target via `quint test`.
- `smolquint verify` installs the pinned Quint binary, Eclipse Temurin 21 JRE, and Apalache archive into the per-user cache with verified SHA-256 checksums, links Apalache into `QUINT_HOME`, runs each explicit `[[verify.instances]]` entry from `smolquint.toml` — first its required `canary` check (which must fail with a verified counterexample and non-empty trace, catching vacuous instances), then its invariant pass (optionally partitioned round-robin across `pass_shards` checks, and skipped when the canary does not hold), and then each configured `witnesses` observation (which must be observed with its own name in `reached`) — against a directly owned Apalache server on its own free loopback port with clean process-group teardown, runs optional `[[verify.mutants]]` unified-diff patches against disposable temporary copies of the project specs (requiring each patch header `# property: <name>` to name one invariant that produces a verified counterexample violation with a non-empty trace, without ever modifying the project's own specs), streams each check's verdict and elapsed time as it completes (followed by a summary with total wall-clock elapsed time, omitting times on `SKIPPED` lines), reports which instance, canary, witness, or mutant failed and why, and exits `0` when all checks hold, `1` on a verification violation or surviving mutant (with no tool errors), `2` on CLI usage errors, or `3` on tool, config, patch, header, or installation errors.
- `smolquint verify --part N/M --receipt <path>` and `smolquint verify join <receipt>...` spread instance (and pass-shard), canary, witness, and mutant checks deterministically across parallel CI jobs, write versioned JSON receipts carrying the effective config hash and pin-set hash, and validate offline that every part and every expected check ran once and held. See [docs/split-verify-ci.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/split-verify-ci.md) for `pass_shards` configuration and a complete GitHub Actions workflow example.

## Run from source

Requires `git`, [uv](https://docs.astral.sh/uv/), and [just](https://just.systems/). `uv` manages the Python interpreter and virtual environment automatically.

```sh
git clone https://github.com/BiscuitBin/smolquint.git
cd smolquint
just initialize
uv run --frozen smolquint --help
uv run --frozen smolquint --version
```

`just initialize` prepares everything `just check` needs in this worktree (it needs the network and leaves tracked files alone). `smolquint --version` prints the installed version. You can also run `uv run --frozen smolquint version` or `uv run --frozen python -m smolquint --version`.

## Development

Run the offline check suite after `just initialize`:

```sh
just check
```

To run the online live smoke check (downloading the real pinned Quint binary, Rust evaluator, Temurin 21 JRE, and Apalache archive and running passthrough, typecheck, passing/failing spec tests, holding/violated/vacuous-canary/unreachable-witness/tool-error verification, caught/surviving mutant checks, split verify + receipt join, and both `uvx` and Python dev-dependency fixture installation routes outside the worktree):

```sh
just live
```

Run `just --list` to see all available recipes.

- [CONTRIBUTING.md](https://github.com/BiscuitBin/smolquint/blob/main/CONTRIBUTING.md) — setup, running checks, and working with git worktrees
- [CHANGELOG.md](https://github.com/BiscuitBin/smolquint/blob/main/CHANGELOG.md) — release history
- [docs/split-verify-ci.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/split-verify-ci.md) — splitting `smolquint verify` across CI jobs with GitHub Actions
- [docs/releasing.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/releasing.md) — versioning, tagging, and PyPI release process
- [docs/decisions/README.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/decisions/README.md) — architecture and tooling decision records
- [AGENTS.md](https://github.com/BiscuitBin/smolquint/blob/main/AGENTS.md) — instructions for coding agents

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](https://github.com/BiscuitBin/smolquint/blob/main/LICENSE).
