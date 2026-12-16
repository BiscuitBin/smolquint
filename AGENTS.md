# Agent instructions

`smolquint` is a Typer CLI that installs, manages, and configures Quint and Quint Studio inside a project. Today it provides `init`, `quint`, `check`, `doctor`, `verify` (including split runs and `verify join`), and `version`. Quint Studio and VM features are not built yet; do not add them unless a ticket asks for it.

## Setup and definition of done

Run `just initialize` once in a fresh clone or worktree to prepare everything `just check` needs in that worktree (it needs the network and leaves tracked files alone).

`Justfile` is the single interface for project tasks. Run `just --list` (or read [Justfile](Justfile)) for the current recipes rather than relying on a copy here.

A change is done when `just check` passes. `just check` runs offline, stops at the first failure, and fails if any step changes the worktree or git index. Checks and commit hooks are read-only; run `just fix` for automatic repairs. Never weaken, skip, or disable a check to make a run pass.

## Worktrees, tickets, and scratch space

- **One worktree per ticket:** Create a separate git worktree and branch from `main` for each ticket, and run `just initialize` inside it so it gets its own `.venv`. See [CONTRIBUTING.md](CONTRIBUTING.md) for commands.
- **Tickets:** Tickets live in `.scratch/<feature>/issues/` and are tracked in git. Edit only the ticket you are working on.
- **Scratch space:** Put disposable notes, scripts, and intermediate output in `ai_tmp/` (git-ignored). Never put agent scratch in `.scratch/` and never commit `ai_tmp/`.

## Working conventions

- Work test-first when adding or changing behaviour. Land behaviour, tests, and docs together.
- Do not depend on or copy from `biscuit-games-tooling`.
- `uv.lock` is the pin; never hand-edit it. Runtime dependencies use compatible ranges and dev tools use exact pins in [pyproject.toml](pyproject.toml).
- Record consequential architectural or tooling choices in [docs/decisions/](docs/decisions/README.md) using the format documented there.

## Structured concurrency

Async code follows [decision 0024](docs/decisions/0024-structured-concurrency-on-anyio.md), with downloads in [decision 0025](docs/decisions/0025-httpx2-downloader-and-async-cache.md). Ruff rejects the APIs that would bypass it.

- Enter the event loop only through `run_command` in `src/smolquint/cli.py`.
- Run tools through `smolquint.process.ProcessRunner`, which stops the child's whole process group.
- Give every shielded scope a time limit, and use deadlines and task groups for waiting.
- Use `anyio.to_thread.run_sync` only for slow disk work, and keep pure logic synchronous.
- Lean on AnyIO and `httpx2` as they come. Do not add code or tests for timing windows a user would not notice; decision 0024 lists the ones we accept.

## Authorization

Stop and ask for explicit maintainer authorization before any of these actions:

- Pushing to a remote
- Opening or merging a pull request
- Changing GitHub repository or organization settings
- Publishing a package or release

Authorization for one action does not authorize the next. Never read, print, or commit credentials.
