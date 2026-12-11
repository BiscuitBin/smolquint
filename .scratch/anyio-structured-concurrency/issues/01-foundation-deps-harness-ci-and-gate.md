# 01: Foundation: anyio, httpx2 and trio deps, both-backend test harness, CI split, and the concurrency gate

**What to build:** Lay the ground for moving smolquint's child processes, signals, waiting and downloads onto anyio under strict structured concurrency. Today smolquint uses raw `subprocess.Popen` with `time.sleep` polling (`process.py` and two supervision loops in `verify.py`), signal handlers that raise `CancellationError` from arbitrary points (guarded by a global `_CANCELLATION` state, `defer_cancellation()` and main-thread checks), server handles each caller must remember to `terminate()`, and blocking `fcntl.flock(LOCK_EX)`, urllib downloads and `lsof`. This ticket changes no command behaviour. It adds the dependencies, records the architecture rules, makes the whole test suite run on both anyio backends, splits CI by backend, and adds the enforcement that later tickets must satisfy, with a legacy allowlist that ticket 08 empties.

Write decision 0024 and add these rules to the Allium spec (`docs/specs/smolquint.allium`) as invariants:

1. **One event loop per command.** Each CLI command calls `anyio.run` once, in `cli.py` only, with `backend="asyncio"`. Typer stays synchronous.
2. **Every child process is owned by a scope.** `runner.start(request)` becomes an `async with` that yields a managed process and always tears its group down on exit. `await runner.run(request)` handles captured and inherited stdio. Process groups (`start_new_session`) and `os.killpg` SIGTERM-then-SIGKILL teardown stay, because anyio's `terminate`/`kill`/`aclose` signal only the leader.
3. **Teardown runs in `CancelScope(shield=True)` with a time limit** (`move_on_after`). This replaces `defer_cancellation`. Plain synchronous cleanup that cannot be interrupted, such as mutant restore and the receipt write, stays synchronous.
4. **Signals:** one `open_signal_receiver(SIGINT, SIGTERM, SIGHUP)` task per command. For `verify` and `join` it records the signal and the active check id, then cancels the command scope; exit 3 and the "interrupted by SIGx during check_id" message are unchanged. For the `quint` passthrough it forwards the signal to the child's group, and the exit stays 128+signal. `_CANCELLATION`, `cancellation_scope`, `defer_cancellation`, `is_cancellation_pending` and the main-thread guards all go (by ticket 08).
5. **Waiting is structured.** Polling loops become task groups under a deadline scope (`fail_after`/`move_on_after`); for example the Quint waiter, server-exit watcher and periodic port re-check are sibling tasks, and the first to finish cancels the rest.
6. **Threads only through `anyio.to_thread.run_sync`, with a limiter, and never `abandon_on_cancel=True`.** Heavy disk work (hashing, archive extraction) uses them. The artifact lock polls a non-blocking `flock` with `anyio.sleep` back-off, so it can be cancelled.
7. **Pure logic stays synchronous** (config, parsing, receipts, patch application). Async is for waiting on processes, network and time.
8. **Behaviour is preserved:** checks stay sequential, and exit codes, messages and receipts are unchanged.

Enforcement, all part of `just check`:

- **Banned APIs** through ruff `flake8-tidy-imports.banned-api` in `ruff.toml`. In `src/`: `subprocess`, `threading`, `asyncio`, `concurrent.futures`, `multiprocessing`, `signal.signal`, `time.sleep`, `os.fork`, `os.system`, `os.popen`, `urllib.request`. In `tests/`: the same list, except the test harness may use `signal` constants. Code inside child-script strings is not linted. Today's users of these APIs go on a per-file legacy allowlist (per-file ignores), each entry commented with the ticket that removes it; ticket 08 empties it.
- **ruff's `ASYNC` rules** are already selected by `select = ["ALL"]` and fire once functions turn async. New suppressions need a reason comment.
- **`scripts/check_structured_concurrency.py`,** an AST gate with its own tests, wired into `just check`. It rejects `abandon_on_cancel=True`, any use of `anyio.from_thread` or `anyio.lowlevel`, `TaskGroup` or `CancelScope` used outside `async with`/`with`, `shield=True` with no time limit in the same scope, and `anyio.run` outside `cli.py`. It has its own legacy allowlist (empty is fine if nothing violates it today).

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. `uv.lock` is regenerated with `uv add`/`just lock`, never hand-edited. Runtime dependencies use compatible ranges and dev tools exact pins (decision 0003). Versions checked on PyPI on 2026-12-10: anyio 4.16.0, httpx2 2.18.1 (pulls in httpcore2, h11, idna and truststore), trio 0.35.0, respx 0.23.1, pytest-httpx2 1.0.0. `just check` passes offline with the 95% branch-coverage floor on both backends; never weaken, skip or disable a check.

**Blocked by:** none

**Status:** ready-for-agent

- [ ] `anyio` and `httpx2` are runtime dependencies with compatible ranges; `trio`, `respx` and `pytest-httpx2` are exact dev pins; `uv.lock` is regenerated, not hand-edited
- [ ] Decision 0024 records the eight rules and the enforcement above and is in the decisions index; the Allium spec states the rules as invariants and `just spec-gate` passes
- [ ] anyio's pytest plugin is active with an `anyio_backend` fixture chosen by a `--backend` option or an environment variable; `just check` runs the whole suite on both asyncio and trio, and `just py-test` accepts a backend
- [ ] The 95% coverage floor holds; coverage from both backend runs is combined or each run meets the floor (say which in the PR)
- [ ] Each CI gate leg (Linux 3.11, Linux 3.14, macOS 3.14) runs as an asyncio job and a trio job; the aggregate required `check` job keeps its name, so branch protection does not change
- [ ] The banned-API config is in `ruff.toml` with a commented per-file legacy allowlist; a test plants a violation and shows ruff rejecting it
- [ ] `scripts/check_structured_concurrency.py` runs in `just check`; its tests plant each forbidden pattern (abandon-on-cancel, `from_thread`, `lowlevel`, bare `TaskGroup`/`CancelScope`, unbounded shield, `anyio.run` outside `cli.py`) and show the gate rejecting it, and show a clean file passing
- [ ] Offline `wheel-smoke`, the install-route fixtures and `just audit` pass with the new runtime dependencies
- [ ] No command behaviour changes; the PR body maps any removed or rewritten test to its replacement
