# 0020: Verify server lifecycle, port allocation, archive cache, and exit codes

## Status

Accepted

## Context

`smolquint verify` manages three pinned artifacts (Quint, Eclipse Temurin 21 JRE, and Apalache) and runs Quint against an Apalache gRPC server per verification check ([decision 0011](0011-quint-java-apalache-toolchain.md)). Four operational details need explicit contracts so runs stay isolated, leak zero background JVM processes, distinguish model-checking violations from tool failures, and remain 100% testable offline ([decision 0015](0015-process-and-download-seams.md)):

1. **Archive extraction and cache integrity:** JRE and Apalache ship as `.tar.gz` / `.tgz` archives rather than single binaries; once unpacked, re-checking integrity cannot hash the original archive file.
2. **Port allocation and TOCTOU port race:** `quint verify` takes `--server-endpoint=127.0.0.1:<port>`, and closing an OS probe socket leaves a window where another process can bind the port. Furthermore, passing `--out=<file.json>` suppresses Quint/Apalache console output, so an occupied-port bind failure exits `1` without writing the `--out` file.
3. **Apalache server cleanup on failure and interruption:** Apalache runs as a child JVM under Quint. On `SIGINT`, Python raises `KeyboardInterrupt` and unwinds `finally` blocks, whereas default `SIGTERM` kills Python immediately without unwinding cleanup handlers, leaving Apalache running.
4. **Distinct violation vs. tool-error exit codes:** Ticket 07 requires a distinct exit code for violations versus tool errors, while Typer/Click already reserves exit code `2` for CLI usage errors.

## Decision

- **Verified archive bundles in the per-user cache:** Extend `ToolCache` ([decision 0013](0013-per-user-tool-cache.md)) with `ensure_archive` and `inspect_archive` storing extracted archives at `<cache_root>/tools/<tool>/<version>/<platform>/<sha256>/bundle/` containing `tree/` (exact upstream files) and `manifest.json` (archive SHA-256, directory list, relative symlinks, and per-file SHA-256 digests and executable flags).
  - Verify the downloaded archive's SHA-256 before extraction.
  - Extract in private staging using one strict policy: reject absolute paths, `..` components, NUL bytes, hard links, device/FIFO members, symlink paths escaping the tree (including multi-hop chains and loops), and any member nested under a symlink; preserve executable bits (`0755`/`0644`) without setuid/setgid/world-write bits; verify the pinned entrypoint exists and is executable; write `manifest.json`; and atomically publish `bundle/` via `os.rename` (falling back to reusing a concurrently published valid bundle on `ENOTEMPTY`/`EEXIST` or transient `DownloadError`).
  - On subsequent runs, inspect `bundle/` without following symlinks and verify `manifest.json` against `tree/`; remove corrupt or tampered bundles and re-download.
- **Port allocation seam and bounded port-race retries:** Add a `PortAllocator` protocol (`LoopbackPortAllocator` binding `("127.0.0.1", 0)` without `SO_REUSEADDR`, and `FakePortAllocator` for offline tests) to `Runtime`.
  - Each verify attempt allocates a fresh port, prepares a fresh temporary `cwd`, `HOME`, `TMPDIR`, `--out` JSON path, and read-only `QUINT_HOME` exposing `<apalache-dist-<version>>` via symlink, and runs `quint verify --backend=apalache --apalache-version=<pinned> --server-endpoint=127.0.0.1:<port> --out=<fresh_json> ...`.
  - When `quint verify` exits with a positive non-zero return code without timing out and without creating the `--out` file (the pre-gRPC Apalache startup/bind-failure signature), retry with a fresh port up to 3 attempts total (`DEFAULT_MAX_PORT_ATTEMPTS = 3`). Any run that writes `--out` (holding, violation, deadlock, parse/type/loading error, or Apalache backend failure), times out, is signaled, or fails to launch does not retry. Exhausting all port attempts reports a `TOOL_ERROR`.
- **Process-group teardown on failure, timeout, `SIGINT`, and `SIGTERM`:** Keep `SubprocessRunner`'s `start_new_session=True` and `SIGTERM`-then-`SIGKILL` process-group teardown on normal exit, non-zero exit, timeout, and `BaseException`. During `smolquint verify` on the main thread, install a scoped `SIGTERM` handler that raises a cancellation exception so `SubprocessRunner` tears down the Quint+Apalache process group and temporary directories unwind cleanly before `smolquint verify` reports cancellation as a tool error.
- **Explicit verify exit codes:**
  - `0`: all configured checks held.
  - `1`: one or more checks were violated (counterexample or deadlock), with zero tool errors.
  - `2`: CLI usage / argument error (Typer/Click default).
  - `3`: tool, configuration, missing-spec, cache, platform, download, checksum, archive, timeout, cancellation, or unexpected-status error — including runs where both a violation and a tool error occur, so tool errors are never masked as clean violations.

## Consequences

- Every verify run uses its own loopback port, leaves the project directory clean of `_apalache-out/`, and leaves zero lingering Apalache JVM processes after passing, failing, timing out, or receiving `SIGINT`/`SIGTERM`.
- Re-verifying the extracted JRE and Apalache manifest hashes takes a fraction of a second on warm runs in exchange for detecting post-install tampering or partial corruption and supporting `smolquint doctor`.
- Scripts and CI workflows can reliably tell "all invariants held" (`0`), "specification violation found" (`1`), "CLI misuse" (`2`), and "tooling/config/infrastructure failure" (`3`) apart without scraping console output.
- Because `quint verify --out=...` suppresses stderr on pre-gRPC failures, a broken JRE or Apalache launch that produces no `--out` file triggers up to 2 extra retry attempts before reporting `TOOL_ERROR`; preflighting the verified JRE and Apalache entrypoints in `ToolCache` ensures broken installations fail before invoking Quint.
