# 0025: Async downloader on `httpx2`, `pytest-httpx2` mocking, and async `ToolCache`

## Status

Accepted — supersedes the stdlib-only `UrllibDownloader` clause of [decision 0015](0015-process-and-download-seams.md)

## Context

[Decision 0015](0015-process-and-download-seams.md) placed external artifact downloads behind the synchronous `Downloader` protocol implemented with stdlib-only `urllib.request` (`UrllibDownloader`), and [decision 0013](0013-per-user-tool-cache.md) serialized per-artifact cache mutations with blocking `fcntl.flock(LOCK_EX)`. During the AnyIO migration ([decision 0024](0024-structured-concurrency-on-anyio.md)), commands (`check`, `quint`, `doctor`, and `verify`) temporarily bridged into synchronous `ToolCache` via `anyio.to_thread.run_sync(..., abandon_on_cancel=False)` ([decision 0027](0027-command-boundary-and-check.md), [decision 0030](0030-verify-on-anyio.md)).

Because `urllib.request` and blocking `flock(LOCK_EX)` cannot be cancelled cooperatively without abandoning worker threads (forbidden by decision 0024), a real `SIGINT`, `SIGTERM`, or `SIGHUP` delivered during a slow download or while another process held an artifact lock had to wait until the blocking call finished. Migrating downloads and `ToolCache` natively onto AnyIO removes every `to_thread` cache bridge while keeping offline tests deterministic on both `asyncio` and `trio`.

## Decision

- **Replace `UrllibDownloader` with `HttpxDownloader` on `httpx2.AsyncClient`:**
  - Supersede decision 0015's stdlib-only downloader clause (`UrllibDownloader` and `HttpsOnlyRedirectHandler` are removed; `src/smolquint/download.py` leaves `ruff.toml`'s `TID251` legacy allowlist).
  - Make `Downloader.download(url, destination)` and `FakeDownloader.download(url, destination)` `async def`.
  - Build TLS contexts through `httpx2.create_ssl_context(verify=True, trust_env=True)` with `minimum_version = ssl.TLSVersion.TLSv1_2`, preserving platform trust stores (`truststore` on macOS, system CA paths and `SSL_CERT_FILE`/`SSL_CERT_DIR` on Linux) and `HTTP(S)_PROXY`/`NO_PROXY` environment support (`trust_env=True`).
  - Enforce HTTPS-only downloads at three layers: initial URL scheme validation before opening a client, a `response` event hook rejecting any redirect target whose resolved scheme is not `https` (before consuming redirect response bodies), and a `request` event hook refusing any non-HTTPS outbound request as defense in depth.
  - Stream response bodies in chunks (`response.aiter_bytes(chunk_size=...)`) into a private sibling temporary file using limited non-abandoned `anyio.to_thread.run_sync` writes, closing the descriptor synchronously in `finally`, replacing `destination` atomically only after streaming completes and a cancellation checkpoint passes, and removing the temporary file on any error or mid-download cancellation.
- **Mock `httpx2` streaming downloads with `pytest-httpx2`:**
  - Use `pytest-httpx2` (`1.0.0`, already pinned in `[dependency-groups].dev` by decision 0024), whose `httpx2_mock` fixture wraps `respx` with an `HTTPCore2Mocker` (`using="httpcore2"`).
  - Verified on both `asyncio` and `trio` that `pytest-httpx2` mocks chunked streaming (`client.stream("GET", ...)` + `aiter_bytes`), `AsyncIterable[bytes]` async generators (running `finally` stream cleanup on mid-download cancellation), HTTPS and non-HTTPS redirect responses, status codes, and `httpx2` transport exceptions — so `httpx2-respx` is not needed.
- **Make `ToolCache` natively async with cancellable `flock` and limited worker threads:**
  - Replace blocking `fcntl.flock(fd, LOCK_EX)` in `ToolCache._artifact_lock` with an async context manager polling non-blocking `fcntl.flock(fd, LOCK_EX | LOCK_NB)` with bounded exponential `anyio.sleep` back-off (`0.01` s doubling up to `0.1` s by default). Contended lock errors (`BlockingIOError`, `EAGAIN`, `EWOULDBLOCK`) sleep cancellably; other `OSError`s still wrap in `CacheError`. Closing and unlocking the descriptor happen synchronously in `finally`.
  - Offload heavy disk work inside `ToolCache` — SHA-256 hashing (`_use_valid_existing`, `_verify_digest`, `_inspect_binary_path`, `_inspect_archive_dir`) and archive extraction (`_extract_archive_safely`) — through `anyio.to_thread.run_sync` with an explicit non-`None` `CapacityLimiter` (shared from `runtime.async_process_runner.thread_limiter()`, or lazily created inside the active event loop on standalone `ToolCache` instances) and default `abandon_on_cancel=False`, followed by a cancellation checkpoint.
  - Keep pure path computation and fast atomic metadata operations (`link_into_quint_home`, staging creation, synchronous cleanup) synchronous.
  - Delete all transitional `to_thread` cache bridges from tickets 03–06 (`_prepare_quint_toolchain_async`, `_prepare_verify_toolchain_async`, and `doctor.py`'s cache-inspect `to_thread` offload).
  - Replace thread-based lock-contention tests in `tests/test_cache.py` with AnyIO tasks and scope-owned subprocesses, removing `tests/test_cache.py` from `ruff.toml`'s `TID251` allowlist.

## Consequences

- `SIGINT`, `SIGTERM`, and `SIGHUP` delivered to `smolquint check`, `smolquint quint`, `smolquint verify` (including `--part`), or `smolquint doctor` while blocked on a slow download or waiting for an artifact lock held by another process cancel promptly on the first signal (no second signal needed), leaving no partial artifacts, staging files, or leaked file descriptors, while preserving every exit code, error message, and receipt guarantee.
- Heavy SHA-256 hashing and archive extraction remain bounded by a shared `CapacityLimiter` and never abandon worker threads on cancellation.
- Download and cache tests run offline on both `asyncio` and `trio` using `pytest-httpx2`, while `just live` exercises real HTTPS downloads against upstream GitHub and Adoptium endpoints.
- Ticket 08 will update decision 0015's status header to cite both decisions 0024 and 0025 alongside removing the remaining synchronous `SubprocessRunner`.
