# 0030: `verify`, `verify --part`, `verify join`, and mutant checks on AnyIO

## Status

Accepted

## Context

Decisions 0024, 0026, and 0027 established the AnyIO structured-concurrency contract, the
scope-owned async process runner (`AsyncProcessRunner`), and the single CLI `run_command`
boundary. Until now `smolquint verify`, `verify --part`, `verify join`, and mutant checks
still ran synchronously on `SubprocessRunner`, `time.sleep` supervision loops, and
`signal.signal`-based `cancellation_scope` / `defer_cancellation` / `is_cancellation_pending`.

Migrating verification onto AnyIO requires preserving every exit code (0 held, 1 violated,
2 usage error, 3 tool/config/install/interruption error), every diagnostic message
(including `Verification interrupted by <SIG> during <check_id>.`), port-collision retries
under one shared per-check monotonic deadline, synchronous mutant workspace cleanup, and
fail-closed split-verify receipt hygiene across both the `asyncio` and `trio` backends.

## Decision

1. **Scope-owned server and Quint process groups with task-group supervision.** Each verify
   attempt owns both `apalache-mc server --port=<port>` and `quint verify` inside nested
   `async with runner.start(...)` scopes. Both waiting loops become task groups bounded by
   `anyio.move_on_after(remaining)` derived from `anyio.current_time()`:
   - Server readiness runs a server-exit watcher (`await server.wait()`) alongside a port
     ownership poller (`await server.owns_tcp_port(...)`).
   - Active verification runs three sibling tasks: the Quint waiter (`await quint_proc.wait()`),
     the server-exit watcher (`await server.wait()`), and the periodic port-ownership re-check.
     The first sibling to finish cancels the rest.
   - `await server.terminate()` and `await quint_proc.terminate()` run outside the local
     `move_on_after(remaining)` deadline scope so a local check timeout never cancels
     unshielded capture-file reading, while outer command cancellation still propagates
     natively into `async with` teardown.
   - `ToolExecutionError` raised by a port-ownership probe inside a task group (such as
     `/usr/sbin/lsof` launch failure on macOS) is captured and re-raised unwrapped so
     per-check `TOOL_ERROR` handling never sees a `BaseExceptionGroup`.

2. **Single command boundary with explicit `settle_signals()` checkpoints.** `verify`,
   `verify --part`, and `verify join` all enter `cli.run_command` with
   `command_label="Verification"`, `error_exit_code=3`, `cancel_exit_code=3`, and
   `on_cancel` receipt cleanup (and `keyboard_interrupt_label="Verification join"` for `join`).
   - `run_verify_check` calls `await command_ctx.settle_signals()` before leaving
     `command_ctx.check_context(check.check_id)` so a real signal arriving while the tool's
     final `--out` JSON is parsed preserves exact `check_id` attribution.
   - `run_verify` calls `await command_ctx.settle_signals()` before `write_verify_receipt`
     so a real signal delivered as the last check finishes never writes a receipt, and again
     immediately after writing (removing the receipt if cancelled during atomic `replace`).
   - Both `verify_command` and `verify_join_command` call `await cmd_ctx.settle_signals()`
     before rendering inside `run_command`; `on_cancel` removes any receipt written before a
     signal arrived during rendering.

3. **Synchronous mutant restore and atomic receipt I/O.** Because AnyIO cancellation is
   cooperative (only at `await` checkpoints), `_mutant_spec_copy` setup/cleanup,
   `prepare_receipt_output_path`, and `write_verify_receipt` remain plain synchronous code
   with no `defer_cancellation` or `is_cancellation_pending`. `verify_mutant` enters
   `command_ctx.check_context(mutant_check_id(...))` and settles signals after patch
   application so a signal during setup/copy removes the temp copy without launching Apalache.

4. **Transitional cache offload.** Until ticket 07 migrates `ToolCache` and downloads onto
   `httpx2`, `run_verify` offloads `_prepare_verify_toolchain` via
   `anyio.to_thread.run_sync(..., limiter=runtime.async_process_runner.thread_limiter())`
   without `abandon_on_cancel=True`, matching `run_check` (decision 0027).

## Consequences

- `src/smolquint/verify.py`, `src/smolquint/mutants.py`, `src/smolquint/split.py`, and
  `src/smolquint/cli.py` no longer depend on `cancellation_scope`, `defer_cancellation`,
  `is_cancellation_pending`, `cancellation_check_context`, `SubprocessRunner`, or `time.sleep`.
- `src/smolquint/verify.py` and the verify/canary/witness/split test modules leave the
  legacy banned-API allowlist in `ruff.toml`.
- Verification checks remain strictly sequential and preserve every existing CLI exit code,
  output format, and receipt schema.
- Ticket 07 will delete `_prepare_verify_toolchain_async`'s `to_thread` cache bridge once
  `ToolCache` is natively async, and ticket 08 will delete the remaining legacy sync runner
  and cancellation helpers in `process.py`.
