# 0024: Structured concurrency on AnyIO, both-backend testing, and enforcement gates

## Status

Accepted

## Context

`smolquint` manages child processes (`quint`, `apalache-mc`, `lsof`, `sysctl`), OS signal handling (`SIGINT`, `SIGTERM`, `SIGHUP`), supervision and port-ownership polling loops, artifact locks, and HTTPS downloads. Previously this rested on synchronous `subprocess.Popen` with `time.sleep` polling (`process.py` and two supervision loops in `verify.py`), process-global signal handlers (`_CANCELLATION`, `defer_cancellation`, `is_cancellation_pending`, and main-thread checks), caller-managed server handles requiring manual `terminate()`, blocking `fcntl.flock(LOCK_EX)`, and `urllib.request`.

Migrating process ownership, signals, waiting, locking, and downloads onto `anyio` removes manual polling, global signal state, and unowned processes, but only if every command obeys strict structured-concurrency invariants and the repository enforces them automatically from day one of the migration.

## Decision

### Architectural rules

All async code in `smolquint` follows eight rules (also stated as invariants in [docs/specs/smolquint.allium](../specs/smolquint.allium)):

1. **One event loop per command:** Each CLI command calls `anyio.run` at most once, in `src/smolquint/cli.py` only, with `backend="asyncio"`. Typer remains synchronous at the CLI edge.
2. **Every child process is owned by a scope:** Long-lived child processes are entered through `async with runner.start(request) as proc`, which always tears the child's process group down on exit (normal, error, or cancellation). One-shot processes run via `await runner.run(request)` for both captured and inherited stdio. Dedicated sessions (`start_new_session=True`) and `os.killpg` `SIGTERM`-then-`SIGKILL` teardown stay, because `anyio`'s `Process.terminate`, `kill`, and `aclose` signal only the process leader.
3. **Shielded, time-bounded teardown:** Async teardown runs inside `CancelScope(shield=True)` with an explicit finite time limit (for example `anyio.move_on_after(..., shield=True)` or an inner `move_on_after` covering the entire shielded block). This replaces `defer_cancellation`. Plain synchronous cleanup that cannot be interrupted (such as mutant workspace restore and receipt writes) stays synchronous.
4. **Structured signal handling:** Each command runs one `anyio.open_signal_receiver(SIGINT, SIGTERM, SIGHUP)` task. For `verify` and `verify join`, it records the signal and active `check_id` and cancels the command scope, preserving exit code `3` and the `"interrupted by SIGx during check_id"` message. For `smolquint quint` passthrough, it forwards the signal to the child's process group, preserving exit code `128 + signal`. Global `_CANCELLATION`, `cancellation_scope`, `defer_cancellation`, `is_cancellation_pending`, and main-thread guards are removed by the end of the migration.
5. **Structured waiting:** Polling loops become task groups under a deadline cancel scope (`fail_after` / `move_on_after`). For example, the Quint waiter, Apalache server-exit watcher, and periodic port re-check run as sibling tasks where the first to finish cancels the rest.
6. **Limited, non-abandoned worker threads and cancellable locks:** Offloaded blocking disk work (hashing, archive extraction) runs only via `anyio.to_thread.run_sync` with an explicit `CapacityLimiter` and never with `abandon_on_cancel=True`. Per-artifact file locks poll non-blocking `flock` with `anyio.sleep` back-off so waiting can be cancelled.
7. **Pure logic stays synchronous:** Configuration parsing, Quint output classification, receipt validation, and patch application stay synchronous; `async` is reserved for waiting on processes, network, and time.
8. **Behaviour is preserved:** Checks stay sequential, and exit codes, output messages, and receipt formats remain unchanged.

### Dependencies, test harness, CI split, and enforcement gates

- **Dependencies ([decision 0003](0003-dependency-pinning-policy.md)):** Add `anyio` and `httpx2` as runtime dependencies using compatible ranges (`anyio>=4.16.0,<5`, `httpx2>=2.18.1,<3`), and exact-pin `trio`, `respx`, and `pytest-httpx2` in `[dependency-groups].dev`, regenerating `uv.lock` via `just lock`.
- **Both-backend test harness (`tests/conftest.py`, `Justfile`):** Activate `anyio`'s pytest plugin with a session-scoped `anyio_backend` fixture selected via `--backend <asyncio|trio>` (highest precedence) or `SMOLQUINT_ANYIO_BACKEND` (defaulting to `asyncio`). `just py-test` accepts a backend argument (either `--backend <name>`, a leading `asyncio`/`trio` positional token, or `SMOLQUINT_ANYIO_BACKEND`). Local `just coverage` / `just check` (when `SMOLQUINT_ANYIO_BACKEND` is unset) runs the entire test suite on both `asyncio` and `trio`, enforcing `.coveragerc`'s 95% branch-coverage floor independently on each backend run.
- **CI backend split (`.github/workflows/ci.yml`):** Split each gate leg (Linux Python 3.11, Linux Python 3.14, macOS Python 3.14) into an `asyncio` job and a `trio` job (six gate legs total), each running `just check` with `SMOLQUINT_ANYIO_BACKEND` set to its matrix backend. The single aggregate required status check keeps the name `check` ([decision 0008](0008-ci-workflow-and-check-gate.md)) so branch protection does not change.
- **Banned APIs (`ruff.toml` `TID251`):** Ban `subprocess`, `threading`, `asyncio`, `concurrent.futures`, `multiprocessing`, `signal.signal`, `time.sleep`, `os.fork`, `os.system`, `os.popen`, and `urllib.request` via `[lint.flake8-tidy-imports.banned-api]`. Banning `signal.signal` rather than `signal` allows `signal` constants in both `src/` and `tests/`. Child-script string literals are not linted, and standalone repository tooling under `scripts/` is excluded. Existing files still using legacy APIs live on a commented per-file allowlist in `[lint.per-file-ignores]` naming the migration ticket that removes each entry; the final contract ticket empties it.
- **Ruff `ASYNC` rules:** Already enabled via `select = ["ALL"]`; any new suppression must carry an inline reason comment.
- **AST concurrency gate (`scripts/check_structured_concurrency.py`):** Wired into `just check` as `just concurrency-gate` across `src/` and `tests/`, using lexical-scope-aware import/parameter resolution. Rejects:
  - `SC001`: `abandon_on_cancel` or deprecated `cancellable` passed with anything other than literal `False` on `anyio.to_thread.run_sync`, `**mapping` expansion on `anyio.to_thread.run_sync`, and referencing `anyio.to_thread.run_sync` as a runtime value,
  - `SC002` / `SC003`: any import or attribute access of `anyio.from_thread` or `anyio.lowlevel`,
  - `SC004`: `TaskGroup` (`create_task_group`, `TaskGroup`) constructed outside `async with`, `CancelScope` (`CancelScope`, `move_on_after`, `move_on_at`, `fail_after`, `fail_at`) constructed outside `with`, and any of those restricted callables referenced as runtime values (for example passed to `functools.partial` or rebound to a variable; type annotations remain allowed),
  - `SC005`: `shield=True` (bound positionally or by keyword) without a finite time limit on the same scope (or an inner finite deadline scope covering the entire shielded block), missing/`None`/non-finite (`1e309`, `math.inf`, `float("inf")`) deadlines, `*args`/`**mapping` expansion on scope constructors, reversed nesting where a deadline scope wraps an inner `shield=True`, and any store-context write (assignments, annotated or augmented assignments, `for`/`with ... as` targets, tuple unpacking, or bare attribute annotations) to `.shield` or `.deadline` (both must be set at construction),
  - `SC006`: any `anyio.run` reference or import outside `src/smolquint/cli.py`, missing canonical `src/smolquint/cli.py` on a full-project scan, anything other than **exactly one** live `anyio.run` call in `src/smolquint/cli.py` (excluding `if TYPE_CHECKING:` and `if False:` dead branches from the lower bound), any `anyio.run` call in `cli.py` that does not pass literal `backend="asyncio"` (or uses `**mapping`), or `anyio.run` referenced as a non-call value,
  - `SC007`: any `anyio.to_thread.run_sync` call without an explicit non-`None` `limiter=` keyword argument, and
  - `SC008`: `getattr()` whose first argument resolves to the `anyio` package or one of its submodules (classes such as `anyio.abc.Process` remain allowed).
  Maintains its own `LEGACY_ALLOWLIST` (initially empty) that the final contract ticket asserts empty.
- **Wheel metadata guard (`scripts/wheel_smoke.py`):** Inspects the wheel's installed `METADATA` `Requires-Dist` entries (normalized per PEP 503) in addition to runtime import probing so a prebuilt `--wheel` declaring a dev-only dependency (`trio`, `respx`, `pytest-httpx2`, `pytest`, `mypy`, `ruff`, `coverage`, `alliumpy`) fails `just wheel-smoke` immediately.

### Known limitations

`scripts/check_structured_concurrency.py` is a syntactic guard against honest mistakes, not a security sandbox. Because it does not follow data flow, a deadline or limiter passed through a variable or parameter whose value is `None` or infinite at runtime is not caught, cross-module aliasing and dynamic `importlib.import_module` are outside static single-file AST scope, comprehension targets and class-local bindings are not modelled as separate lexical scopes, and local rebinding of the `anyio` alias (as opposed to parameter shadowing) can produce a false positive. With `run_command` in place ([decision 0027](0027-command-boundary-and-check.md)), `SC006` enforces both lower and upper bounds — requiring canonical `src/smolquint/cli.py` on full-project scans and exactly one live `anyio.run(..., backend="asyncio")` call (excluding `if TYPE_CHECKING:` and `if False:` from the lower bound).

## Consequences

- Every migration ticket lands under the exact same offline, both-backend, 95%-coverage, banned-API, AST-gate, and wheel-metadata checks, preventing accidental regressions into raw subprocesses, unowned tasks, unbounded shields, or backend-specific assumptions.
- Running both `asyncio` and `trio` locally doubles `just coverage` wall-clock time when `SMOLQUINT_ANYIO_BACKEND` is unset, while CI runs the six legs in parallel and keeps per-leg runtime close to baseline.
- Requiring each backend leg to independently meet the 95% branch-coverage floor keeps CI simple (no cross-job coverage artifact merging) and catches backend-only dead code early.
- Adding `anyio` and `httpx2` expands the runtime dependency closure (`anyio`, `idna`, `httpx2`, `httpcore2`, `h11`, `truststore`, `typer`), which stays audited by `just audit` and smoke-tested offline by `just wheel-smoke` and the install-route fixture tests.
