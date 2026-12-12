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
   `async with runner.start(...)` scopes. Both waiting loops become task groups driven by
   `anyio.current_time()`:
   - Server readiness runs a server-exit watcher (`await server.wait()`) alongside a port
     ownership poller (`await server.owns_tcp_port(...)`) inside `anyio.move_on_after(remaining)`.
   - Active verification runs three sibling tasks: the Quint waiter (bounded by its own
     `anyio.move_on_after(remaining)` check-deadline scope — not wrapping probe teardown), the
     server-exit watcher (`await server.wait()`), and the periodic port-ownership re-check
     (`await server.owns_tcp_port(..., timeout_seconds=remaining)`). Server exit or port loss
     cancels the task group immediately. When Quint exits or the check deadline expires while a
     periodic probe is already in flight, supervision signals the poller not to start further
     probes and waits for that in-flight probe to finish under its own timeout budget, honouring
     any completed port-loss observation over a later healthy sample or deadline expiry. Outer
     command cancellation still cancels the entire task group immediately without shielding.
   - `await server.terminate()` and `await quint_proc.terminate()` run outside the local
     `move_on_after(remaining)` deadline scope so a local check timeout never cancels
     unshielded capture-file reading, while outer command cancellation still propagates
     natively into `async with` teardown.
   - Single-exception `BaseExceptionGroup`s raised from either task group (such as
     `ToolExecutionError`, `SmolquintError`, or `OSError` from `server.wait()`,
     `quint_proc.wait()`, or `owns_tcp_port()`) are unwrapped at the task-group boundary so
     per-check `TOOL_ERROR` handling and `run_command` see the original exception directly.
   - `async_process._lsof_pgid_owns_tcp_port` unwraps an underlying `OSError` cause from
     `_spawn_in_session` so probe launch errors preserve the exact
     `Failed to start <path> to inspect port N: <oserror>` format without duplicating the prefix.

2. **Single command boundary with explicit `settle_signals()` checkpoints.** `verify`,
   `verify --part`, and `verify join` all enter `cli.run_command` with
   `command_label="Verification"`, `error_exit_code=3`, `cancel_exit_code=3`, and
   `on_cancel` receipt cleanup (and `keyboard_interrupt_label="Verification join"` for `join`).
   - `run_verify_check` calls `await command_ctx.settle_signals()` before leaving
     `command_ctx.check_context(check.check_id)` so a real signal arriving while the tool's
     final `--out` JSON is parsed preserves exact `check_id` attribution.
   - `run_verify` calls `await command_ctx.settle_signals()` before `write_verify_receipt`
     so a real signal delivered as the last check finishes never writes a receipt, and again
     immediately after writing (unlinking the written receipt directly without re-reading it
     if cancelled during atomic `replace`).
   - Report rendering (`_emit_verify_report` and `_emit_verify_join_report`) runs inside the
     command boundary and calls `await cmd_ctx.settle_signals()` before each emitted check/detail/
     join-error line, before printing `Wrote receipt ...`, and before the summary, so an
     interrupt stops further output immediately.
   - On cancellation after `write_verify_receipt`, `on_cancel` directly unlinks the receipt path
     written by this run (`unlink(missing_ok=True)`) without re-validating or re-reading it, so
     restrictive umasks such as `0400` never fail cleanup or leave a passing receipt behind.
     Pre-run stale receipt cleanup still strictly validates before unlinking via
     `prepare_receipt_output_path`.

3. **Synchronous mutant restore and atomic receipt I/O.** Because AnyIO cancellation is
   cooperative (only at `await` checkpoints), `_mutant_spec_copy` setup/cleanup,
   `prepare_receipt_output_path`, and `write_verify_receipt` remain plain synchronous code
   with no `defer_cancellation` or `is_cancellation_pending`. `verify_mutant` enters
   `command_ctx.check_context(mutant_check_id(...))`, settles signals after patch application
   (aborting before launching Apalache if signalled during setup), and settles signals inside
   `check_context` on every exit path (including header/patch/setup errors and after final
   mutant classification) so active-check attribution is never dropped or shifted to the next
   mutant.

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
