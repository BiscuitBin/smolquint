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

All async code and tests follow [decision 0024](docs/decisions/0024-structured-concurrency-on-anyio.md), [decision 0026](docs/decisions/0026-async-process-core.md), and [decision 0027](docs/decisions/0027-command-boundary-and-check.md) (and [decision 0025](docs/decisions/0025-httpx2-downloader-and-async-cache.md) for downloads and cache I/O), enforced by Ruff (`TID251` and `ASYNC`) and `just concurrency-gate` (`scripts/check_structured_concurrency.py`):

- **One event loop per command:** Call `anyio.run(..., backend="asyncio")` only in `src/smolquint/cli.py`'s single `run_command` boundary.
- **Scope-owned child processes:** Run external tools through `smolquint.process.ProcessRunner` (`await runner.run(...)` or `async with runner.start(...) as proc`) with session isolation and shielded `os.killpg` teardown; never use raw `subprocess`, `os.fork`, `os.system`, or `os.popen`.
- **Structured signals and waiting:** Handle `SIGINT`/`SIGTERM`/`SIGHUP` via `run_command`'s `open_signal_receiver` (calling `await ctx.settle_signals()` before irreversible steps and report emission), and use task groups under finite deadline scopes (`move_on_after`/`fail_after`) instead of `time.sleep` or `signal.signal`.
- **Bounded shielded teardown:** Every `CancelScope(shield=True)` must have a finite time limit on the same scope or an inner deadline scope covering the whole body; checkpoint outside shields so cancellation is never swallowed.
- **Limited worker threads and async I/O:** Offload blocking disk work only via `anyio.to_thread.run_sync(..., limiter=...)` with a non-`None` `CapacityLimiter` and never `abandon_on_cancel=True`; use `httpx2.AsyncClient` behind `Downloader` (never `urllib.request`, `threading`, `asyncio`, `concurrent.futures`, `multiprocessing`, `anyio.from_thread`, or `anyio.lowlevel`).
- **Keep pure logic synchronous and test both backends:** Keep config, parsing, receipts, and patch logic synchronous; async tests must pass on both `asyncio` and `trio` (`just check` runs both).

## Authorization

Stop and ask for explicit maintainer authorization before any of these actions:

- Pushing to a remote
- Opening or merging a pull request
- Changing GitHub repository or organization settings
- Publishing a package or release

Authorization for one action does not authorize the next. Never read, print, or commit credentials.
