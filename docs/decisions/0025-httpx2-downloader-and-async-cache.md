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
  - **Identity encoding and raw streaming:** Send `Accept-Encoding: identity` and stream via `response.aiter_raw(chunk_size=...)` rather than `response.aiter_bytes()`. Pinned `.tar.gz`/`.tgz` archives served with `Content-Encoding: gzip` are therefore written and SHA-256 verified byte-for-byte without transparent decompression, matching the base `urllib.request` behaviour.
  - **TLS trust store and proxy parity (`trust_env=False`):**
    - Build TLS contexts with `ssl.create_default_context()` and `minimum_version = ssl.TLSVersion.TLSv1_2`, so OpenSSL loads both `SSL_CERT_FILE` and `SSL_CERT_DIR` simultaneously (matching the base; `httpcore2.default_ssl_context()` returns early when `SSL_CERT_FILE` is set and ignores `SSL_CERT_DIR`).
    - Construct `httpx2.AsyncClient` with `trust_env=False` and resolve the proxy for each request URL inside a custom `AsyncBaseTransport` using `urllib.request.getproxies_environment` and `urllib.request.proxy_bypass_environment` (imported once with `# noqa: TID251  pure env parsing for parity; no blocking I/O`). This preserves base proxy semantics: unused `HTTP_PROXY=socks5://...` never triggers a `socksio` `ImportError`; `NO_PROXY=.example` bypasses the apex host `example` as well as subdomains; `ALL_PROXY` does not proxy HTTPS requests; and redirects resolve proxy bypass per hop. Any proxy or client construction failure (`ImportError`, `ValueError`) is wrapped in `DownloadError`.
  - **HTTPS-only enforcement and redirect cap (`max_redirects=10`):**
    - Enforce HTTPS-only downloads at three layers: initial URL scheme validation before opening a client, a `response` event hook rejecting any redirect target whose resolved scheme is not `https` (before consuming redirect bodies), and a `request` event hook refusing any non-HTTPS outbound request as defense in depth. All three keep the base refusal wording `Refusing non-HTTPS download URL: ...`.
    - Cap redirects at `max_redirects=10`, matching `urllib.request.HTTPRedirectHandler.max_redirections`.
  - **Shielded, time-bounded transport/stream teardown and backend parity:**
    - Upstream `httpcore2`'s `AnyIOStream.start_tls` and `TrioStream.start_tls` catch `Exception` rather than `BaseException`, so cancelling after `ClientHello` and before `ServerHello` leaks the underlying TCP socket; additionally, `TrioStream.start_tls` maps `ssl.SSLCertVerificationError` through `trio.BrokenResourceError("")`, dropping the OpenSSL cause on Trio.
    - Pass a custom `_ClosingNetworkBackend` wrapping `httpcore2.AnyIOBackend()` to `httpcore2.AsyncConnectionPool` and `httpcore2.AsyncHTTPProxy`. Each `_ClosingNetworkStream` closes its underlying stream inside a finite shielded scope (`anyio.move_on_after(..., shield=True)`) on any `BaseException` during `start_tls`, and `HttpxDownloader.download` closes the `AsyncClient` and tracks/sweeps any still-open streams inside a finite shielded scope on every exit. Running `AnyIOBackend` on both `asyncio` and `trio` also preserves full OpenSSL error causes on Trio.
  - **Error message parity:**
    - Format HTTP status failures on a single line as `HTTP Error <code>: <reason>` without `httpx2`'s multi-line MDN link.
    - Preserve underlying causes on network and timeout failures (mapping empty `ReadTimeout` / `ConnectTimeout` / `WriteTimeout` / `PoolTimeout` messages to clear `timed out` diagnostics).
  - **Atomic chunked temp-file streaming:** Stream raw chunks into a private sibling temporary file using limited non-abandoned `anyio.to_thread.run_sync` writes, close the descriptor synchronously in `finally`, replace `destination` atomically only after streaming completes and a cancellation checkpoint passes, and remove the temporary file on any error or mid-download cancellation.
- **Accepted difference — strict `Content-Length` framing:**
  - `httpx2` / `h11` enforces declared `Content-Length` framing strictly and rejects a response body shorter than its declared `Content-Length` (`RemoteProtocolError` wrapped in `DownloadError`), even if the truncated bytes would match the expected SHA-256 pin, whereas `urllib.request` read to EOF without validating `Content-Length`. This behavioural difference is deliberate and safer; no code workaround is added.
- **Mock `httpx2` streaming downloads with `pytest-httpx2`:**
  - Use `pytest-httpx2` (`1.0.0`, already pinned in `[dependency-groups].dev` by decision 0024), whose `httpx2_mock` fixture wraps `respx` with an `HTTPCore2Mocker` (`using="httpcore2"`).
  - Verified on both `asyncio` and `trio` that `pytest-httpx2` mocks chunked raw streaming (`client.stream("GET", ...)` + `aiter_raw`), `AsyncIterable[bytes]` async generators (running `finally` stream cleanup on mid-download cancellation), HTTPS and non-HTTPS redirect responses, status codes, and `httpx2` transport exceptions — so `httpx2-respx` is not needed. Local TLS fixtures complement `pytest-httpx2` for TLS handshake cancellation, hostname-mismatch causes, stalled reads, and dual `SSL_CERT_FILE`/`SSL_CERT_DIR` trust.
- **Make `ToolCache` natively async with cancellable `flock` and limited worker threads:**
  - Replace blocking `fcntl.flock(fd, LOCK_EX)` in `ToolCache._artifact_lock` with an async context manager polling non-blocking `fcntl.flock(fd, LOCK_EX | LOCK_NB)` with bounded exponential `anyio.sleep` back-off (`0.01` s doubling up to `0.1` s by default). Contended lock errors (`BlockingIOError`, `EAGAIN`, `EWOULDBLOCK`) sleep cancellably; other `OSError`s still wrap in `CacheError`. Closing and unlocking the descriptor happen synchronously in `finally`.
  - Offload heavy disk work inside `ToolCache` — SHA-256 hashing (`_use_valid_existing`, `_verify_digest`, `_inspect_binary_path`, `_inspect_archive_dir`), archive extraction (`_extract_archive_safely`), corrupt-entry removal (`_remove_corrupt_entry`), and staging tree cleanup in `ensure_archive`'s `finally` block (inside a finite shielded `anyio.move_on_after(..., shield=True)` scope) — through `anyio.to_thread.run_sync` with an explicit non-`None` `CapacityLimiter` (shared from `runtime.async_process_runner.thread_limiter()`, or lazily created inside the active event loop on standalone `ToolCache` instances) and default `abandon_on_cancel=False`, followed by a cancellation checkpoint.
  - Keep pure path computation and fast atomic metadata operations (`link_into_quint_home`, staging creation, single-file unlink) synchronous.
  - Delete all transitional `to_thread` cache bridges from tickets 03–06 (`_prepare_quint_toolchain_async`, `_prepare_verify_toolchain_async`, and `doctor.py`'s cache-inspect `to_thread` offload).
  - Replace thread-based lock-contention tests in `tests/test_cache.py` with AnyIO tasks and scope-owned subprocesses, removing `tests/test_cache.py` from `ruff.toml`'s `TID251` allowlist.

## Consequences

- `SIGINT`, `SIGTERM`, and `SIGHUP` delivered to `smolquint check`, `smolquint quint`, `smolquint verify` (including `--part`), or `smolquint doctor` while blocked on a slow download, a stalled TLS handshake, or waiting for an artifact lock held by another process cancel promptly on the first signal (no second signal needed), leaving no partial artifacts, staging files, or leaked file descriptors (`ResourceWarning`-free), while preserving every exit code, error message, and receipt guarantee.
- Heavy SHA-256 hashing, archive extraction, and recursive directory deletes remain bounded by a shared `CapacityLimiter` without blocking the event loop and never abandon worker threads on cancellation.
- Proxy resolution, TLS trust stores (`SSL_CERT_FILE` + `SSL_CERT_DIR`), `Accept-Encoding: identity` raw streaming, `max_redirects=10`, and user-facing error messages retain parity with the base `urllib.request` downloader, with strict `Content-Length` framing explicitly accepted as a safer improvement.
- Download and cache tests run offline on both `asyncio` and `trio` using `pytest-httpx2` and local TLS fixtures, while `just live` exercises real HTTPS downloads against upstream GitHub and Adoptium endpoints.
- Ticket 08 will update decision 0015's status header to cite both decisions 0024 and 0025 alongside removing the remaining synchronous `SubprocessRunner`.
