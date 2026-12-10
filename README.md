# smolquint

`smolquint` is a command-line tool that installs, manages, and configures Quint and Quint Studio inside a project.

## Status

Early development. Today `smolquint` provides `smolquint init` (creating `smolquint.toml` and a starter Quint spec), `smolquint check` (installing the release-pinned Quint binary into a per-user cache with SHA-256 verification and typechecking every configured spec), `smolquint doctor` (reporting platform, virtualization availability, pinned tool cache state, and runnable features in human or `--json` form), and `--version` / `version` (`smolquint.__version__`). Spec tests, Apalache verification, Quint Studio, and VM features are not built yet.

## Usage

In any project directory (Python or not):

```sh
smolquint doctor
smolquint init
smolquint check
```

- `smolquint doctor` (or `smolquint doctor --json`) inspects the host platform, hardware virtualization availability, pinned tools in your per-user cache (whether installed and matching the pinned SHA-256), and which features (`check`, `verify`, `studio`) can run here without downloading or modifying files.
- `smolquint init` writes `smolquint.toml` and `specs/counter.qnt`, and refuses to overwrite an existing config or starter spec.
- `smolquint check` downloads the single release-pinned Quint binary for Linux x86_64 or macOS arm64 into your per-user cache (`SMOLQUINT_CACHE_DIR`, `~/Library/Caches/smolquint` on macOS, or `$XDG_CACHE_HOME/smolquint` / `~/.cache/smolquint` on Linux), verifies its SHA-256 digest before use, reuses the cache on later runs, and typechecks every spec listed in `smolquint.toml`.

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

To run the online live smoke check (downloading the real pinned Quint binary and typechecking the fixture project outside the worktree):

```sh
just live
```

Run `just --list` to see all available recipes.

- [CONTRIBUTING.md](https://github.com/BiscuitBin/smolquint/blob/main/CONTRIBUTING.md) — setup, running checks, and working with git worktrees
- [CHANGELOG.md](https://github.com/BiscuitBin/smolquint/blob/main/CHANGELOG.md) — release history
- [docs/releasing.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/releasing.md) — versioning, tagging, and PyPI release process
- [docs/decisions/README.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/decisions/README.md) — architecture and tooling decision records
- [AGENTS.md](https://github.com/BiscuitBin/smolquint/blob/main/AGENTS.md) — instructions for coding agents

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](https://github.com/BiscuitBin/smolquint/blob/main/LICENSE).
