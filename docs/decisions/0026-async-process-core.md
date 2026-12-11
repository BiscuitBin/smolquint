# 0026: Async process core on AnyIO, registration shield, and async port ownership probes

## Status

Accepted

## Context

Ticket 02 introduces the async form of the process seam (`AsyncProcessRunner`, `AsyncManagedProcess`, async `owns_tcp_port`, and `FakeAsyncProcessRunner`) alongside the existing synchronous `SubprocessRunner` so commands can migrate incrementally under [decision 0024](0024-structured-concurrency-on-anyio.md) without changing existing command behaviour.

Inspecting `anyio` 4.16.0 and `trio` 0.35.0 surfaced four concrete constraints that shape the implementation:

1. **Leader-only signalling in AnyIO:** On both backends, `Process.terminate()`, `Process.kill()`, and `Process.aclose()` signal only the leader PID (`os.kill(self._proc.pid, ...)` via `BaseSubprocessTransport` on `asyncio` and `trio._subprocess.Process` -> `subprocess.Popen` on `trio`), leaving descendants alive when `start_new_session=True`.
2. **Mid-spawn cancellation on `asyncio`:** `_UnixSelectorEventLoop._make_subprocess_transport` spawns `Popen` and then awaits pipe registration (`await waiter`); if cancelled during that wait, it calls `transp.close()`, which kills only the leader PID and discards the handle before returning to the caller.
3. **Long-lived server stdio vs. one-shot pipes:** `run()` captures bounded tool output via pipes drained concurrently in a task group, whereas long-lived managed servers (`start()`, such as Apalache) can emit arbitrary log volume while running and would deadlock if backed by unread OS pipes.
4. **Loop-bound `CapacityLimiter` across backends:** `anyio.CapacityLimiter` binds lazily to the first async backend/event loop that uses it; storing a module-global limiter breaks when tests or callers run across `asyncio` and `trio` or separate `anyio.run` loops.

## Decision

- **Dedicated module `src/smolquint/async_process.py` during migration:** Place the new async process core in `src/smolquint/async_process.py` (reusing public `ProcessRequest`, `ProcessResult`, `StdioMode`, and timeout constants from `smolquint.process`) while leaving `src/smolquint/process.py` untouched until ticket 08 deletes the legacy synchronous runner. Because `async_process.py` is outside `ruff.toml`'s `TID251` legacy allowlist, all banned-API and AST structured-concurrency rules enforce it from day one. Pass an open `os.devnull` file handle (closed immediately in the parent after spawn) for `DEVNULL` stdin instead of importing banned `subprocess`.
- **Bounded registration shield and shielded `os.killpg` teardown:** Check cancellation before opening resources or spawning, wrap `anyio.open_process(..., start_new_session=True)` in a finite `anyio.move_on_after(spawn_timeout_seconds, shield=True)` registration shield, and check cancellation immediately afterward inside `try`/`finally` so mid-spawn cancellation on either backend always hands the handle to full `os.killpg` `SIGTERM`-then-`SIGKILL` teardown and `proc.aclose()`.
- **Concurrent bounded stream drain for `run()` and temp-file capture for `start()`:** `AsyncProcessRunner.run()` drains stdout and stderr concurrently in an `anyio.create_task_group()` into `bytearray` buffers (preserving bytes read before cancellation), tears down any lingering process-group members after leader exit or timeout, and enforces a bounded post-exit drain (`drain_timeout_seconds`) before cancelling drainers and calling `proc.aclose()`. `AsyncProcessRunner.start()` returns an `AbstractAsyncContextManager[AsyncManagedProcess]` backed by unlinked temporary capture files (`StdioMode.CAPTURE`) or inherited descriptors (`StdioMode.INHERIT`), always running idempotent shielded bounded teardown and descriptor closure in `__aexit__`.
- **Async `owns_tcp_port` with loop-local limiter and AnyIO `lsof`:** On Linux (`/proc/net/tcp` present), `owns_tcp_port` scans `/proc` in a worker thread via `anyio.to_thread.run_sync(..., limiter=...)` using an explicit loop-local `CapacityLimiter` (or caller-supplied limiter), never `abandon_on_cancel=True`. Elsewhere (macOS), it invokes `/usr/sbin/lsof` through `AsyncProcessRunner.run` with a cancel-scope timeout capped at 2.0 seconds, so slow probes tear down cleanly and both paths remain testable offline via injectable seams.

## Consequences

- Both `asyncio` and `trio` share identical process-group ownership, SIGTERM-to-SIGKILL escalation, bounded post-exit drain, mid-spawn cancellation teardown, and zero-FD-leak guarantees.
- `src/smolquint/async_process.py` and `tests/test_async_process.py` pass `ruff` `TID251`, `ASYNC`, `mypy --strict`, and `scripts/check_structured_concurrency.py` with no allowlist entries.
- Ticket 08 can delete the legacy synchronous runner in `src/smolquint/process.py` and optionally consolidate or rename `async_process.py` without untangling sync and async code inside one allowlisted file.
