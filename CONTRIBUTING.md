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

`just initialize` runs [scripts/initialize.sh](scripts/initialize.sh), which unsets any active `VIRTUAL_ENV` and runs `uv sync --locked` to build a `.venv` inside the current worktree without modifying `uv.lock` or touching git state.

Run `just --list` to view all available recipes.

## Running the check

```sh
just check
```

`just check` runs every check recipe listed in [Justfile](Justfile) in order, offline (`UV_OFFLINE=1`), and stops at the first failure. Before starting, it snapshots `HEAD`, the git index, and all tracked and non-ignored untracked files; if any step modifies the worktree or index, `just check` fails. Pre-existing uncommitted changes are allowed as long as checks leave them untouched.

Checks never modify files. To apply automatic formatting and lint fixes, run:

```sh
just format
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

## Secondary worktrees

Work on one ticket per git worktree so branches and environments stay isolated:

```sh
git worktree add ../smolquint-<name> -b <branch> main
cd ../smolquint-<name>
just initialize
just check
```

Each worktree gets its own `.venv` when you run `just initialize`, so two worktrees never share an environment. When a branch is done, remove the worktree from the primary checkout:

```sh
git worktree remove ../smolquint-<name>
```

## Layout and conventions

- **Source and tests:** Package code lives in `src/smolquint/` and tests in `tests/`.
- **Tickets:** Work tickets live in `.scratch/<feature>/issues/` and are committed.
- **Scratch space:** Keep disposable notes and temporary files in `ai_tmp/` (git-ignored).
- **Decisions:** Architectural and tooling choices live in [docs/decisions/](docs/decisions/README.md).
- **Agent instructions:** Coding-agent rules live in [AGENTS.md](AGENTS.md).

## License

Contributions are licensed under the Apache License, Version 2.0 ([LICENSE](LICENSE)).
