# 0024: Structured concurrency on AnyIO

## Status

Accepted — replaces the synchronous process and deferred-signal mechanisms described in [decision 0015](0015-process-and-download-seams.md), [decision 0020](0020-verify-lifecycle-and-exit-codes.md), and [decision 0023](0023-split-verify-and-ci-receipts.md); their observable behaviour still applies

## Context

`smolquint` runs external tools, reacts to signals, and waits on servers, locks, and downloads. Doing that with `subprocess`, polling loops, and process-global signal handlers made cleanup easy to get wrong.

AnyIO provides cancellation, deadlines, and task groups, but two things about our tools are unusual. Quint runs its Rust evaluator as a separate process, and Apalache runs under a JVM started by a shell script. Stopping only the process we started leaves the others running.

A first version of this migration also tried to close every timing window around signals and teardown. That cost far more code and tests than a command-line development tool needs, so this record states the few rules worth keeping.

## Decision

What must hold:

1. No Quint, evaluator, or Apalache process outlives an interruption, a timeout, or an error.
2. Interruptions print `Error: <Command> interrupted by <SIG>[ during <check>].` and exit 3 for `verify`, or 128 + signal otherwise.
3. An interrupted `verify` never writes a receipt or reports success, and mutant checks never modify the project's specs.
4. Downloads are verified HTTPS ([decision 0025](0025-httpx2-downloader-and-async-cache.md)).
5. One Ctrl-C is enough while downloading or waiting for a cache lock.

How:

- **One event loop.** Only `run_command` in `src/smolquint/cli.py` calls `anyio.run`, on asyncio. We ship and test that backend only.
- **Processes belong to a scope.** Run tools with `await runner.run(...)` or `async with runner.start(...)`. Each child gets its own session, and leaving the scope stops the whole process group: `SIGTERM`, a grace period for the child to exit, then `SIGKILL` for whatever is left. AnyIO's own `terminate` and `kill` signal only the process it started, which is why we keep `os.killpg`.
- **Shield cleanup, with a time limit.** Async cleanup that must finish runs in a shielded scope with a deadline. Prefer plain synchronous cleanup where it is quick.
- **One signal task.** `run_command` records the first signal and cancels the command. `smolquint quint` forwards signals to Quint while it runs. Signals the parent ignores stay ignored, so `nohup` works.
- **Wait with deadlines and task groups**, not hand-written clocks.
- **Threads only for slow disk work**, such as hashing and extraction, through `anyio.to_thread.run_sync`. They are never abandoned on cancellation.
- **Pure logic stays synchronous.**

Ruff bans the APIs that would bypass these rules (`TID251` in [ruff.toml](../../ruff.toml)) and runs its `ASYNC` rules. Code review covers the rest.

## Consequences

We accept some imprecision that a user is unlikely to notice:

- A signal in the last moments of a command may be ignored, and the completed result is reported. A receipt and its exit code therefore always agree.
- A signal while Quint is starting cancels the command instead of reaching Quint.
- Cancelling during hashing or extraction waits for that step to finish.
- A helper process still running when its tool exits is killed without a grace period, and any later output is lost.
- A port loss that appears only as Quint exits is missed if the port has already recovered.
- Output from a timed-out tool is shown even if it may be incomplete.

Revisit this if `smolquint` gains long-running services, or if it needs to run inside another program's event loop.
