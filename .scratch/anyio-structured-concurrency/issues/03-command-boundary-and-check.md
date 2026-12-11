# 03: Command boundary and `smolquint check` on anyio (tracer bullet)

**What to build:** Introduce the one command boundary and move the first command through it end to end. A single `run_command` helper in `cli.py` calls `anyio.run(..., backend="asyncio")` once per command, starts the signal-receiver task (`open_signal_receiver(SIGINT, SIGTERM, SIGHUP)`) beside the command body, cancels the command scope when a signal arrives, and maps that cancellation to the existing exit codes and messages. Then make `smolquint check` (typecheck and spec tests) run async end to end on the async runner from ticket 02. The cache is still synchronous until ticket 07, so `check` calls it through `anyio.to_thread.run_sync` with a limiter; that thread is always awaited, never abandoned. Tests run the boundary on both backends even though production uses asyncio. Other commands keep the synchronous path.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record; ask for a number in the PR body rather than taking one, because sibling tickets run in parallel (0024 and 0025 are reserved for tickets 01 and 07).

**Blocked by:** 02 (Async process core)

**Status:** ready-for-agent

- [ ] `cli.py` has one `run_command` boundary that calls `anyio.run` once with `backend="asyncio"`, runs the signal-receiver task, and maps cancellation to the existing exit codes and messages; nothing else calls `anyio.run`
- [ ] `smolquint check` runs async end to end on the async runner, with output, exit codes and messages unchanged
- [ ] Cache access from `check` goes through `anyio.to_thread.run_sync` with a limiter and is never abandoned on cancel
- [ ] Real-signal tests send SIGINT, SIGTERM and SIGHUP to a running `smolquint check` and pass on both backends, showing the child group is gone and the exit code and message are unchanged
- [ ] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [ ] The PR body maps every removed or rewritten test to the test that replaces it
