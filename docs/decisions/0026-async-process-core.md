# 0026: Async process core on AnyIO, registration shield, and async port ownership probes

## Status

Accepted

## Context

Ticket 02 introduces the async form of the process seam (`AsyncProcessRunner`, `AsyncManagedProcess`, async `owns_tcp_port`, and `FakeAsyncProcessRunner`) alongside the existing synchronous `SubprocessRunner` so commands can migrate incrementally under [decision 0024](0024-structured-concurrency-on-anyio.md) without changing existing command behaviour.

Inspecting `anyio` 4.16.0 and `trio` 0.35.0 surfaced five concrete constraints that shape the implementation:

1. **Leader-only signalling in AnyIO:** On both backends, `Process.terminate()`, `Process.kill()`, and `Process.aclose()` signal only the leader PID (`os.kill(self._proc.pid, ...)` via `BaseSubprocessTransport` on `asyncio` and `trio._subprocess.Process` -> `subprocess.Popen` on `trio`), leaving descendants alive when `start_new_session=True`.
2. **Mid-spawn cancellation on `asyncio`:** `_UnixSelectorEventLoop._make_subprocess_transport` spawns `Popen` and then awaits pipe registration (`await waiter`); if cancelled during that wait, it calls `transp.close()`, which kills only the leader PID and discards the handle before returning to the caller.
3. **Unbounded internal shield in `Process.aclose()`:** Both AnyIO backends wait for the leader inside an internal un-timed `CancelScope(shield=True)` when `aclose()` is cancelled while the leader has not yet been reaped, which can blow past the caller's teardown budget if a reap notification is delayed.
4. **Long-lived server stdio vs. one-shot pipes:** `run()` captures bounded tool output via pipes drained concurrently in a task group, whereas long-lived managed servers (`start()`, such as Apalache) can emit arbitrary log volume while running and would deadlock if backed by unread OS pipes.
5. **Loop-bound `CapacityLimiter` across backends:** `anyio.CapacityLimiter` binds lazily to the first async backend/event loop that uses it; storing a module-global limiter breaks when tests or callers run across `asyncio` and `trio` or separate `anyio.run` loops, whereas allocating a new limiter per call defeats concurrency bounding.

## Decision

- **Dedicated module `src/smolquint/async_process.py` during migration:** Place the new async process core in `src/smolquint/async_process.py` (reusing public `ProcessRequest`, `ProcessResult`, `StdioMode`, and timeout constants from `smolquint.process`) while leaving `src/smolquint/process.py` untouched until ticket 08 deletes the legacy synchronous runner. Because `async_process.py` is outside `ruff.toml`'s `TID251` legacy allowlist, all banned-API and AST structured-concurrency rules enforce it from day one. Pass an open `os.devnull` file handle (closed immediately in the parent after spawn) for `DEVNULL` stdin instead of importing banned `subprocess`.
- **Bounded registration shield, single-pass `os.killpg` teardown, and post-shield cancel checkpoints:**
  - Check cancellation before opening resources or spawning, wrap `anyio.open_process(..., start_new_session=True)` in a finite `anyio.move_on_after(spawn_timeout_seconds, shield=True)` registration shield, and check cancellation immediately afterward inside `try`/`finally` so mid-spawn cancellation on either backend always hands the handle to full `os.killpg` `SIGTERM`-then-`SIGKILL` teardown. Do not translate a spawn `OSError` into `ToolExecutionError` when caller cancellation is already pending.
  - Validate that every configured timeout and the computed `_teardown_budget(grace_seconds)` are positive and finite (rejecting values like `1e308` whose budget overflows to `inf`).
  - Give one owner responsibility for escalation per lifecycle so teardown runs at most one `SIGTERM`-then-`SIGKILL` pass (preserving the sync runner's `ESRCH`/`EPERM` = gone classification for macOS zombie-only groups).
  - Close piped streams separately under a bounded scope, and call `await proc.aclose()` only after leader reap is confirmed (`proc.returncode is not None`) so AnyIO's internal shielded `wait()` cannot exceed the teardown budget.
  - Checkpoint outside the shield after every shielded cleanup before returning normally (the async equivalent of `defer_cancellation` re-raising), while preserving any exception already propagating from an `async with` body.
- **`communicate(timeout)` parity for captured `run()` and single-use temp-file `start()`:**
  - `AsyncProcessRunner.run()` with `StdioMode.CAPTURE` drains stdout and stderr concurrently in an `anyio.create_task_group()` into `bytearray` buffers and waits (unshielded and cancellable) for both leader exit and EOF on both pipes up to `request.timeout_seconds`, applying universal-newline translation (`\r\n` and lone `\r` -> `\n`) to match `subprocess.Popen(..., text=True)`. On timeout expiry, it marks `timed_out=True`, runs one shielded `SIGTERM`-then-`SIGKILL` teardown pass, and performs a bounded `drain_timeout_seconds` drain; if any group member still lives after EOF on a non-timed-out run, `finally` tears it down once.
  - `AsyncProcessRunner.start()` returns a single-use `AbstractAsyncContextManager[AsyncManagedProcess]` (claiming entry before the first `await` and rejecting re-entry) backed by unlinked temporary capture files (`StdioMode.CAPTURE`) or inherited descriptors (`StdioMode.INHERIT`). Only the `terminate()` lock owner may close capture files or publish the terminal result/error; waiters observe the owner's outcome or report their own wait timeout without mutating shared state. Capture-file reads run through `anyio.to_thread.run_sync` with the runner's limiter, always closing both descriptors in `finally` and recording any `OSError` so retried `terminate()` calls behave consistently.
- **Async `owns_tcp_port` with runner-owned lazy limiter, monotonic deadline, and budgeted `lsof`:**
  - `AsyncProcessRunner` owns a lazily created `CapacityLimiter` initialized inside the active event loop (avoiding both module globals and forbidden `anyio.lowlevel` `RunVar`), shared across all `/proc` scans and capture-file reads on that runner.
  - On Linux (`/proc/net/tcp` present), `owns_tcp_port` passes one monotonic deadline into the worker-thread scan, checks it between table, PID, and fd steps, and checkpoints after `to_thread.run_sync` returns so cancellation during a scan never returns `True`.
  - Elsewhere (macOS), it invokes `/usr/sbin/lsof` through a short-grace AnyIO probe runner budgeted so spawn, wait, and `SIGTERM`-to-`SIGKILL` teardown all finish inside the caller's capped timeout (`min(2.0, timeout_seconds)`).

## Known limitations and deliberate differences from `SubprocessRunner`

### Residual risks and carried-over limitations

- **Spawn registration backstop:** If the 10 s `spawn_timeout_seconds` backstop fires before AnyIO returns a `Process` handle, descendants spawned before registration completed can survive on `asyncio` (because `_make_subprocess_transport` calls leader-only `transp.close()`), and on `trio` a stalled native `subprocess.Popen` inside Trio's worker thread (`abandon_on_cancel=False`) can outlast the shield until the native call returns.
- **PGID reuse after leader reap:** Once a leader process is reaped and its process group disappears, the OS may eventually recycle that numeric PID/PGID; signalling or probing a stale handle carries the same PGID-reuse limitation as the synchronous `SubprocessRunner` (mitigated by suppressing signals once teardown completes or the group is observed gone).
- **Leader-exit gate in `owns_tcp_port`:** `AsyncManagedProcess.owns_tcp_port` returns `False` once the leader has exited (`returncode is not None`), even if a descendant still holds the port — matching the synchronous `_SubprocessHandle.owns_tcp_port` contract.

### Deliberate differences from `SubprocessRunner` (migration notes for tickets 03–06)

1. **Scope-owned handles instead of manual `terminate()`:** `start()` returns a single-use `AbstractAsyncContextManager[AsyncManagedProcess]` that guarantees teardown on `__aexit__`; callers use `async with runner.start(request) as proc:` rather than manual `try`/`finally` cleanup.
2. **Structured cancellation instead of process-global signal handlers:** `AsyncProcessRunner` never installs `signal.signal` handlers, `_CANCELLATION` state, `defer_cancellation()`, or `_forward_signals_to_group()`. Cancellation arrives via AnyIO `CancelScope` (driven by ticket 03/04/06's command-level `open_signal_receiver` task), and inherited-stdio passthrough forwards signals explicitly via `AsyncManagedProcess.send_signal(sig)` (ticket 04).
3. **Async method surface:** `run()`, `start()`, `wait()`, `owns_tcp_port()`, and `terminate()` are async; `proc.returncode` + `await proc.wait()` replace synchronous `proc.poll()`, and `proc.result` exposes the final `ProcessResult` after exit.
4. **Offloaded capture reads and terminal read error recording:** `start()` reads temporary capture files on the runner's limited worker thread rather than blocking the event loop, closes both descriptors on error, and re-raises a recorded capture-read `OSError` consistently on retries instead of raising `ValueError` on a closed handle.
5. **Post-timeout drain preserves captured bytes and skips un-reaped `aclose()`:** When the post-timeout drain window expires (for example an escaped descendant holds a pipe open), captured `run()` returns `timed_out=True` along with any bytes already drained (whereas sync `_drain_pipes_bounded` discards buffered output and returns `("", "")`). If leader reap is still unconfirmed after `SIGKILL` wait, teardown closes streams boundedly without calling `proc.aclose()` so AnyIO's internal shield cannot exceed the teardown budget.
6. **Stricter configuration and fake parity:** `AsyncProcessRunner` rejects non-positive or non-finite timeouts (including overflowing teardown budgets), and `FakeAsyncProcessRunner` mirrors real runner contracts by rejecting empty `argv` with `ToolExecutionError`, enforcing single-use `start()` contexts, stripping stdout/stderr to `""` on `StdioMode.INHERIT`, deduplicating concurrent `wait()` handlers, and returning `False` on `timeout_seconds <= 0` port probes (the legacy sync `FakeProcessRunner` does not enforce these checks).

## Consequences

- Both `asyncio` and `trio` share identical process-group ownership, `communicate(timeout)` EOF and universal-newline parity, single-pass SIGTERM-to-SIGKILL escalation, non-swallowed cancellation, budgeted port probes, and zero-FD-leak guarantees.
- `src/smolquint/async_process.py` and `tests/test_async_process.py` pass `ruff` `TID251`, `ASYNC`, `mypy --strict`, and `scripts/check_structured_concurrency.py` with no allowlist entries.
- Ticket 08 can delete the legacy synchronous runner in `src/smolquint/process.py` and optionally consolidate or rename `async_process.py` without untangling sync and async code inside one allowlisted file.
