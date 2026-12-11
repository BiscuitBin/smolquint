# 07: Cache and downloads on anyio with httpx2

**What to build:** Move the tool cache and downloads onto anyio and remove the `to_thread` cache bridges added by tickets 03-06. The downloader becomes an `httpx2.AsyncClient`: HTTPS only, TLS 1.2 or later, redirects followed only to HTTPS, and the body streamed in chunks to a temporary file. It replaces `UrllibDownloader`, and the fake downloader becomes async. The artifact lock becomes cancellable: a non-blocking `flock` polled with `anyio.sleep` back-off instead of a blocking `LOCK_EX`. Hashing and archive extraction run in `anyio.to_thread.run_sync` with a limiter, never abandoned. Cancelling mid-download leaves no partial artifact in the cache. Download tests mock httpx2 with `pytest-httpx2`; if it cannot mock httpx2 streaming downloads, use `httpx2-respx` instead and record why in decision 0025. Thread-based lock-contention tests become anyio tasks or subprocesses. Decision 0025 records httpx2 and the mocking library and supersedes the stdlib-only clause of decision 0015.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record, using only the number reserved for this ticket: 0024 for 01, 0025 for 07, 0026 for 02, 0027 for 03, 0028 for 04, 0029 for 05, 0030 for 06 and 0031 for 08, because sibling tickets run in parallel.

**Blocked by:** 04 (quint passthrough), 05 (doctor), 06 (verify)

**Status:** ready-for-agent

- [ ] An `httpx2.AsyncClient` downloader enforces HTTPS only, TLS 1.2 or later and HTTPS-only redirects, streams chunks, and replaces `UrllibDownloader`; the fake downloader is async
- [ ] The artifact lock uses non-blocking `flock` with `anyio.sleep` back-off, and a test shows a waiter being cancelled while another holder keeps the lock
- [ ] Hashing and extraction run in limited worker threads that are never abandoned on cancel
- [ ] A test cancels mid-download and shows no partial artifact remains in the cache
- [ ] A real SIGINT, SIGTERM or SIGHUP sent to `smolquint check`, `smolquint quint`, `smolquint verify` (including `--part`) or `smolquint doctor` while it is blocked on a slow download, or waiting for an artifact lock held by another process, ends the command promptly (within the bounded teardown) with the interrupt exit code and message; a second signal is never needed. This removes the waits accepted in ticket 03 for the `to_thread` cache bridge
- [ ] Download tests use `pytest-httpx2` (or `httpx2-respx` with the reason in decision 0025); lock-contention tests use anyio tasks or subprocesses, not threads
- [ ] Decision 0025 records httpx2 and the mocking library and supersedes decision 0015's stdlib-only clause; the `to_thread` cache bridges from tickets 03-06 are gone
- [ ] `just live` passes on Linux in this ticket's environment (the coordinator reruns it on macOS)
- [ ] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [ ] The PR body maps every removed or rewritten test to the test that replaces it
