# smolquint

`smolquint` will be a command-line tool that installs, manages, and configures Quint and Quint Studio inside a project.

## Status

Early development. Quint, Quint Studio, and VM features are not built yet. Today `smolquint` provides only the installable package skeleton (`smolquint.__version__`) and a placeholder CLI supporting `--help`, `--version`, and `version`.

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

Run `just --list` to see all available recipes.

- [CONTRIBUTING.md](https://github.com/BiscuitBin/smolquint/blob/main/CONTRIBUTING.md) — setup, running checks, and working with git worktrees
- [CHANGELOG.md](https://github.com/BiscuitBin/smolquint/blob/main/CHANGELOG.md) — release history
- [docs/releasing.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/releasing.md) — versioning, tagging, and PyPI release process
- [docs/decisions/README.md](https://github.com/BiscuitBin/smolquint/blob/main/docs/decisions/README.md) — architecture and tooling decision records
- [AGENTS.md](https://github.com/BiscuitBin/smolquint/blob/main/AGENTS.md) — instructions for coding agents

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](https://github.com/BiscuitBin/smolquint/blob/main/LICENSE).
