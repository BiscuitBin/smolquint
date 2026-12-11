# 0027: Single CLI AnyIO command boundary and async `smolquint check`

## Status

Accepted

## Context

Ticket 03 introduces the single CLI command boundary on top of [decision 0024](0024-structured-concurrency-on-anyio.md) and [decision 0026](0026-async-process-core.md), and migrates `smolquint check` (`typecheck` and `quint test`) end to end as the tracer bullet while `quint`, `doctor`, and `verify` keep their synchronous paths until tickets 04–06 migrate them in parallel.

Five design constraints apply:

1. **Dual-backend testability with a single production `anyio.run`:** `SC006` allows `anyio.run` only in `src/smolquint/cli.py` with literal `backend="asyncio"`, yet tests must exercise the command boundary, signal handling, and `check` on both `asyncio` and `trio`.
2. **Signal protection across shielded teardown on both backends:** If `anyio.open_signal_receiver(SIGINT, SIGTERM, SIGHUP)` lived inside the signal-watcher task and exited on the first signal, Python would restore `SIG_DFL` for `SIGTERM`/`SIGHUP` while shielded `SIGTERM`-to-`SIGKILL` process-group teardown was still running. Furthermore, Trio's `trio._signals.SignalReceiver._redeliver_remaining()` re-delivers every unextracted queued signal via `signal.raise_signal()` upon exiting `with open_signal_receiver(...)`, so the watcher task must also stay alive outside the command's `CancelScope` to drain duplicate signals arriving during teardown.
3. **Parallel adoption by tickets 04, 05, and 06 without circular imports:** `quint` passthrough needs to forward signals to a live `AsyncManagedProcess` group without cancelling the command scope; `verify` and `verify join` need active `check_id` attribution, receipt cleanup on cancellation, and exit code `3`; `doctor` and `check` need scope cancellation with exit codes and stderr messages preserved. Workflow and domain modules (`quint.py`, `verify.py`, `workflows.py`) cannot import `cli.py` without creating circular imports.
4. **Check signal exit code and message:** Before this migration, `smolquint check` had no custom signal handler (`SIGINT` exited `130` via Typer's `KeyboardInterrupt` handler, and `SIGTERM`/`SIGHUP` terminated via default disposition with shell exit codes `143`/`129` while leaking child process groups). Under `open_signal_receiver`, `check` tears down the child process group cleanly and must exit deterministically with a clear diagnostic.
5. **Transitional synchronous cache and dual-runner `Runtime`:** Until ticket 07 makes `ToolCache` and downloads async and ticket 08 removes `SubprocessRunner`, `Runtime` must serve both migrated async commands and unmigrated synchronous commands, and `check` must offload synchronous cache access through `anyio.to_thread.run_sync` using the runner's `CapacityLimiter` without ever abandoning worker threads on cancellation.

## Decision

- **Two-layer command boundary in `src/smolquint/cli.py` plus leaf `src/smolquint/command.py`:**
  - Define `HANDLED_SIGNALS` (`SIGINT`, `SIGTERM`, `SIGHUP`), `CommandCancelledError(BaseException)`, and `CommandContext` in a zero-dependency leaf module `src/smolquint/command.py` so `quint.py`, `verify.py`, `workflows.py`, and `cli.py` can share them without circular imports or merge conflicts across tickets 04–06.
  - `CommandContext` provides `check_context(check_id)` (for `verify` active-check attribution in ticket 06) and `forward_signals_to(callback)` (for `quint` passthrough signal forwarding in ticket 04).
  - `run_command_async(body, *, command_label)` enters `with anyio.open_signal_receiver(*HANDLED_SIGNALS) as signals:` *outside* `async with anyio.create_task_group() as tg:`, starts the signal-watcher task with `await tg.start(_watch_signals)` so signal reception is guaranteed active before `body(ctx)` runs, and isolates `body(ctx)` inside its own `with anyio.CancelScope() as command_scope:` so cancelling `command_scope` leaves the signal-watcher task alive to drain any duplicate signals during shielded teardown (preserving the first cancelling signal and keeping Trio's signal queue empty on exit). Non-cancellation exceptions raised by `body` are captured and re-raised unwrapped (avoiding `ExceptionGroup` wrapping), while AnyIO cancellation propagates directly so outer cancel scopes are never swallowed.
  - `run_command(body, *, command_label, error_exit_code=1, cancel_exit_code=None, on_cancel=None, keyboard_interrupt_label=None)` is the single function calling `anyio.run(..., backend="asyncio")` in `src/smolquint/cli.py`. It maps `SmolquintError` to `error_exit_code`, `CommandCancelledError` (via `handle_command_cancelled`) to `128 + signal` (or `cancel_exit_code` when set, e.g. `3` for `verify`/`verify join`) after invoking `on_cancel`, and bare `KeyboardInterrupt` to `130` (or `cancel_exit_code`).
- **`smolquint check` signal exit code and message:** `check_command` invokes `run_command(..., command_label="Check")`, mapping `SIGINT`/`SIGTERM`/`SIGHUP` cancellation to stderr `Error: Check interrupted by <SIG>.` and exit code `128 + signal` (`130`, `143`, `129`), preserving Typer's pre-existing `SIGINT -> 130` and POSIX shell `128 + signal` codes while guaranteeing child process-group teardown.
- **Dual-runner `Runtime`, `thread_limiter()` on `AsyncProcessRunnerProtocol`, and async `check`:**
  - Expose `thread_limiter() -> anyio.CapacityLimiter` on `AsyncProcessRunnerProtocol` and `FakeAsyncProcessRunner` (matching `AsyncProcessRunner.thread_limiter()`).
  - Add `async_process_runner: AsyncProcessRunnerProtocol = field(default_factory=AsyncProcessRunner)` to `Runtime` beside the legacy synchronous `process_runner` (removed by ticket 08).
  - Convert `typecheck_spec`, `run_spec_test`, and `run_check` to `async def` on `AsyncProcessRunnerProtocol`, keeping config/file preflight, request construction, and `--out` JSON interpretation synchronous.
  - Offload `_prepare_quint_toolchain` from `run_check` through `anyio.to_thread.run_sync(..., limiter=runtime.async_process_runner.thread_limiter())` (default `abandon_on_cancel=False`) followed by a cancel checkpoint (`await anyio.sleep(0)`), until ticket 07 removes the bridge.
- **Tighten `SC006` in `scripts/check_structured_concurrency.py`:** Enforce the lower bound of **exactly one** `anyio.run(..., backend="asyncio")` call in `src/smolquint/cli.py` and update [decision 0024](0024-structured-concurrency-on-anyio.md).

## Consequences

- `smolquint check` runs end to end on AnyIO (`asyncio` in production; tested natively on both `asyncio` and `trio`), never orphans `quint` or SIGTERM-ignoring descendants on `SIGINT`/`SIGTERM`/`SIGHUP`, and never abandons cache worker threads on cancellation.
- Tickets 04 (`quint`), 05 (`doctor`), and 06 (`verify`, `verify --part`, `verify join`) can adopt `run_command`, `CommandContext`, and `Runtime.async_process_runner` independently in parallel with minimal shared-file conflict.
- `scripts/check_structured_concurrency.py` now guarantees `src/smolquint/cli.py` has neither zero nor multiple `anyio.run` entry points.
- `check`'s signal exit code (`128 + signal`) and stderr format are controlled by one call site in `cli.py` and can be adjusted trivially if a later CLI convention changes.
