# 0020: Verify server lifecycle, port allocation, archive cache, and exit codes

## Status

Accepted

## Context

`smolquint verify` manages three pinned artifacts (Quint, Eclipse Temurin 21 JRE, and Apalache) and runs Quint against an Apalache gRPC server per verification check ([decision 0011](0011-quint-java-apalache-toolchain.md)). Five operational details need explicit contracts so runs stay isolated, never connect to foreign servers, leak zero background JVM processes, distinguish model-checking violations from tool failures, and remain 100% testable offline ([decision 0015](0015-process-and-download-seams.md)):

1. **Archive extraction and cache integrity:** JRE and Apalache ship as `.tar.gz` / `.tgz` archives rather than single binaries; once unpacked, re-checking integrity cannot hash the original archive file.
2. **Server ownership and TOCTOU port race:** Quint 0.35 connects to an already-running compatible server at `--server-endpoint` before starting its own, and closing a probe socket leaves a window where another process can grab the port. Letting Quint manage the server cannot prove our pinned Apalache process owns the listener.
3. **Per-instance deadline across retries:** Retrying fresh ports on a bind conflict must not multiply the configured per-instance timeout, and process teardown must remain separately bounded even when the run deadline expires.
4. **Whole-command cancellation and uninterruptible teardown:** Apalache runs as a managed process group alongside Quint. Default `SIGTERM` kills Python immediately without unwinding cleanup handlers, and raising immediately from a signal handler can interrupt process registration or the `SIGTERM`-to-`SIGKILL` grace period, skipping `SIGKILL`.
5. **Distinct violation vs. tool-error exit codes and per-instance resilience:** Ticket 07 requires a distinct exit code for violations versus tool errors (while Typer/Click reserves `2` for usage errors), counterexamples must carry a non-empty trace, and per-instance setup failures (port allocation or temp-workspace `OSError`) must never escape as exit `1` or abort later instances.

## Decision

- **Verified archive bundles in the per-user cache:** Extend `ToolCache` ([decision 0013](0013-per-user-tool-cache.md)) with `ensure_archive` and `inspect_archive` storing extracted archives at `<cache_root>/tools/<tool>/<version>/<platform>/<sha256>/bundle/` containing `tree/` (exact upstream files) and `manifest.json` (archive SHA-256, directory list, relative symlinks, and per-file SHA-256 digests and executable flags).
  - Verify the downloaded archive's SHA-256 before extraction, enforce Decision 0011's safe-extraction rules in private staging, verify the pinned entrypoint, write `manifest.json`, and atomically publish `bundle/` via `os.rename`.
- **Direct Apalache server ownership, port seam, and single monotonic deadline:**
  - Add a `PortAllocator` protocol (`LoopbackPortAllocator` / `FakePortAllocator`) and `ProcessRunner.start` returning a `ManagedProcess` handle in its own session (`start_new_session=True`), redirecting server stdio to temporary capture files to prevent pipe-buffer deadlock.
  - For each verify instance, compute one monotonic deadline (`start + instance.timeout_seconds`). Each attempt allocates a fresh loopback port, starts the pinned `apalache-mc server --port=<port>` directly with pinned JRE first on `PATH` inside a dedicated temporary `cwd`, `HOME`, `TMPDIR`, and read-only `QUINT_HOME`, and waits (within the remaining deadline) until a process in that server's process group owns the TCP `LISTEN` socket on `<port>` (verified via `/proc/net/tcp{,6}` + `/proc/<pid>/fd` on Linux and `lsof` on macOS).
  - On a bind conflict before listener ownership (such as a competing listener on `<port>`), tear down the failed server process group and retry with a fresh port up to 3 attempts total (`DEFAULT_MAX_PORT_ATTEMPTS = 3`) while the single monotonic deadline still has time remaining; stop immediately if the deadline expires.
  - Once our server process group owns `<port>`, run `quint verify --backend=apalache --apalache-version=<pinned> --server-endpoint=127.0.0.1:<port> --out=<fresh_json> ...` with the remaining deadline as `timeout_seconds`, and always tear down both Quint's and Apalache's process groups using separately bounded `SIGTERM`-then-`SIGKILL` grace windows.
- **Whole-command cancellation with deferred registration/teardown critical sections:** Install a scoped `SIGTERM`/`SIGINT` cancellation handler around the entire `smolquint verify` command. Inside process spawn/registration and process-group teardown (`SIGTERM` grace period + `SIGKILL` escalation + pipe drain), defer raising the signal-triggered `CancellationError` until the critical section finishes so a signal arriving during registration or teardown can never skip `SIGKILL` or orphan Apalache. After cleanup unwinds, exit `3`.
- **Strict `--out` validation, per-instance setup resilience, and exit codes:**
  - Require a non-empty `trace` in `--out` JSON for `status == "violation"` with `message == "found a counterexample"`; missing or empty traces classify as `TOOL_ERROR`.
  - Convert per-instance port-allocation and temporary-workspace setup `OSError` failures into per-instance `TOOL_ERROR` results naming the failed operation and continue verifying remaining instances.
  - Exit codes: `0` (all checks held), `1` (one or more checks violated, zero tool errors), `2` (Typer/Click CLI usage error), `3` (any tool, config, missing-spec, cache, platform, download, checksum, archive, setup, timeout, cancellation, or unexpected-status error, even alongside a violation).

## Consequences

- `smolquint verify` never connects to a foreign Apalache server on a contested port, never multiplies timeouts across port retries, leaves the project directory clean of `_apalache-out/`, and guarantees Apalache `SIGKILL` escalation completes even if `SIGTERM` arrives mid-teardown.
- Per-instance setup failures are attributed to the failing instance without masking subsequent instances or colliding with violation exit code `1`.
- Scripts and CI workflows can reliably distinguish "all invariants held" (`0`), "specification violation found" (`1`), "CLI misuse" (`2`), and "tooling/config/infrastructure failure" (`3`) without scraping console prose.
