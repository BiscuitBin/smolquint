# 04: `smolquint quint` passthrough on anyio

**What to build:** Move the `smolquint quint ...` passthrough onto the command boundary and the async runner with inherited stdio. stdin, stdout and stderr pass through byte for byte. The signal-receiver task forwards SIGINT, SIGTERM and SIGHUP to the child's process group instead of cancelling, and the command exits with 128+signal as today. Drop this command's use of the old signal-forwarding helper; delete the helper only if nothing else uses it (ticket 08 deletes the rest). Tickets 05 and 06 run in parallel and also touch `cli.py`, the Allium spec and the allowlists: keep your edits to the passthrough's parts.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record, using only the number reserved for this ticket: 0024 for 01, 0025 for 07, 0026 for 02, 0027 for 03, 0028 for 04, 0029 for 05, 0030 for 06 and 0031 for 08, because sibling tickets run in parallel.

**Blocked by:** 03 (Command boundary and check)

**Status:** ready-for-agent

- [x] `smolquint quint` runs through the command boundary on the async runner with inherited stdio, and stdin, stdout and stderr pass through byte for byte
- [x] SIGINT, SIGTERM and SIGHUP are forwarded to the child group, and the exit code is 128+signal
- [x] The passthrough tests, including the real-signal ones, pass on both backends
- [x] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [x] The PR body maps every removed or rewritten test to the test that replaces it
