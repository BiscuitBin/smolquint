# 02: Async process core: scope-owned process groups on anyio (expand)

**What to build:** Add the async form of the process seam beside the existing synchronous one, without moving any command onto it yet. `AsyncProcessRunner` (real, on anyio) and `AsyncManagedProcess` provide `await runner.run(request)` for captured output (both streams drained concurrently in a task group) and inherited stdio, and `async with runner.start(request) as proc` for long-lived owned process groups that are always torn down on exit, including on cancellation and on error. Timeouts are expressed with cancel scopes. Teardown keeps today's semantics: the child starts in its own session (`start_new_session`), and teardown sends `os.killpg` SIGTERM, waits a bounded grace period, then SIGKILL, inside `CancelScope(shield=True)` bounded by `move_on_after`. Confirm in anyio's source that `Process.terminate`/`kill`/`aclose` signal only the leader, and cite it in the PR. Add an async `owns_tcp_port` that reads `/proc` on Linux and runs `lsof` through anyio with a time limit on macOS. Add an async fake runner with the same shape for offline tests. The synchronous `SubprocessRunner`, its fake and every caller stay unchanged.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record, using only the number reserved for this ticket: 0024 for 01, 0025 for 07, 0026 for 02, 0027 for 03, 0028 for 04, 0029 for 05, 0030 for 06 and 0031 for 08, because sibling tickets run in parallel.

**Blocked by:** 01 (Foundation)

**Status:** ready-for-agent

- [ ] `AsyncProcessRunner.run` returns captured stdout and stderr (drained concurrently, bounded drain after exit) and supports inherited stdio; `async with AsyncProcessRunner.start(...)` yields an `AsyncManagedProcess` and always tears its group down on exit
- [ ] Teardown is SIGTERM to the group, a bounded wait, then SIGKILL, run inside a shielded scope with a time limit; the PR cites the anyio source showing its own terminate/kill/aclose signal only the leader
- [ ] Real-process tests on both backends prove: a descendant that outlives the leader is killed; a child that ignores SIGTERM is escalated to SIGKILL; output drain is bounded; cancelling during spawn and during the wait still tears the group down; no file descriptors leak
- [ ] Async `owns_tcp_port` uses `/proc` on Linux and `lsof` through anyio with a time limit elsewhere, with tests for both paths through injectable seams
- [ ] An async fake runner with the same shape exists and has its own contract tests
- [ ] The synchronous runner, its fake and all callers are unchanged
- [ ] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [ ] The PR body maps every removed or rewritten test to the test that replaces it
