# 0025: Downloads on httpx2 and a cancellable cache lock

## Status

Accepted — replaces the `UrllibDownloader` part of [decision 0015](0015-process-and-download-seams.md)

## Context

`urllib.request` and a blocking `flock` cannot be cancelled, so Ctrl-C during a slow download, or while another process held a cache lock, did nothing until the call returned. [Decision 0024](0024-structured-concurrency-on-anyio.md) requires one Ctrl-C to be enough.

## Decision

- **Use the stock `httpx2.AsyncClient`.** One request hook refuses anything but HTTPS, and `httpx2` runs it before every redirect. We add no transport or proxy code of our own.
- **Certificates** are checked with `ssl.create_default_context()`, which honours `SSL_CERT_FILE` and `SSL_CERT_DIR`.
- **Raw bytes.** Ask for `identity` encoding and save the response undecoded, because the pinned SHA-256 covers the published bytes.
- **Staging belongs to the cache.** The downloader writes straight to the cache's staging file. The cache deletes it on failure or cancellation and publishes it only after the checksum matches.
- **Poll the cache lock.** Retry a non-blocking `flock` at a fixed interval, so waiting can be cancelled.
- **Mock downloads in tests** with `pytest-httpx2`, plus a few tests against a local TLS server and proxy.

## Consequences

- Proxy settings come from `httpx2`. It reads the same variables and macOS system settings as `urllib`, but matches `NO_PROXY` slightly differently and also applies `ALL_PROXY`.
- Any SOCKS proxy variable makes downloads fail with a clear error, because we do not ship SOCKS support. This includes `ALL_PROXY`, even when `HTTPS_PROXY` names a working HTTP proxy, because `httpx2` sets up every configured proxy at once. Unset it, or add the `httpx2[socks]` extra if this turns out to matter.
- Cancelling in the middle of a TLS handshake leaves a socket open until the process exits.
- A response shorter than its declared `Content-Length` is now an error.
