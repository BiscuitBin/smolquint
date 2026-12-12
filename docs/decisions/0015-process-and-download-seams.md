# 0015: Process and download seams with in-memory fakes

## Status

Accepted — amended by [decision 0024](0024-structured-concurrency-on-anyio.md) and [decision 0025](0025-httpx2-downloader-and-async-cache.md) (async `ProcessRunner` / `AnyioProcessRunner` on AnyIO and `HttpxDownloader` on `httpx2` replace `SubprocessRunner` and `UrllibDownloader`; see also [decision 0026](0026-async-process-core.md))

## Context

`smolquint` downloads large binaries over HTTPS and invokes external processes (`quint`, and later `java` and `apalache-mc`) with strict environment isolation and process-group teardown ([decision 0011](0011-quint-java-apalache-toolchain.md)). At the same time, `just check` must remain completely offline, deterministic, fast, and above its 95% line-and-branch coverage floor ([decision 0007](0007-coverage-and-wheel-smoke.md), [decision 0008](0008-ci-workflow-and-check-gate.md)). Testing against real downloads or real Quint runs inside `just check` would break offline execution, flake on third-party network availability, and slow every local check and CI leg.

## Decision

- Place every external network transfer behind the `Downloader` protocol (`smolquint.download.Downloader`) and every external child process behind the `ProcessRunner` protocol (`smolquint.process.ProcessRunner`), bundled with platform, cache root, and pin set inside an injected `Runtime` container (`smolquint.workflows.Runtime`).
- Provide stdlib-only production implementations:
  - `UrllibDownloader`: HTTPS-only downloads (including HTTPS-only redirects) over TLS 1.2+ with chunked streaming.
  - `SubprocessRunner`: no-shell `subprocess.Popen` in a dedicated session (`start_new_session=True`), explicit environment passing, timeout enforcement, process-group-bounded `SIGTERM`-then-`SIGKILL` teardown (escalating even when the leader exits before a descendant), and a bounded final pipe drain. Launch failures, timeouts, and signal exits are recorded per spec so every configured spec is checked and reported.
- Provide in-memory fakes (`smolquint.fakes.FakeDownloader` and `smolquint.fakes.FakeProcessRunner`) that record every request and return scripted payloads, errors, or dynamic handler results so unit and CLI tests exercise all workflows and failure modes offline.
- Keep real network downloads and real Quint executions exclusively in a separate `just live` recipe (`scripts/live_smoke.py`) and a separate, non-required `.github/workflows/live.yml` workflow covering Linux x86_64 and macOS arm64; `just check` never invokes `just live`.

## Consequences

- `just check` stays 100% offline, deterministic, and fast while maintaining 95%+ combined line-and-branch coverage across config, cache, seams, Quint invocation, and CLI logic.
- Later tickets (`smolquint quint` passthrough, `doctor`, Apalache `verify`, canaries, witnesses, mutants, and split verify) extend the same `Downloader` and `ProcessRunner` seams without adding network dependencies to `just check` or mocking `subprocess` internals across tests.
- Real upstream binary and CLI contract drift is caught by `just live` and `.github/workflows/live.yml` without letting transient GitHub release outages block the required `check` status gate.
- Fakes can drift from real Quint behaviour if tests rely on invented stdout/stderr shapes; the live workflow and decision 0011's structured exit-code/`--out` contracts keep fakes anchored to reality.
