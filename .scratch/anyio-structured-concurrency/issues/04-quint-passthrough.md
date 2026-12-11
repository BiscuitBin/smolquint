# 04: `smolquint quint` passthrough on anyio

**What to build:** Move the `smolquint quint ...` passthrough onto the command boundary and the async runner with inherited stdio. stdin, stdout and stderr pass through byte for byte. The signal-receiver task forwards SIGINT, SIGTERM and SIGHUP to the child's process group instead of cancelling, and the command exits with 128+signal as today. Drop this command's use of the old signal-forwarding helper; delete the helper only if nothing else uses it (ticket 08 deletes the rest). Tickets 05 and 06 run in parallel and also touch `cli.py`, the Allium spec and the allowlists: keep your edits to the passthrough's parts.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record; ask for a number in the PR body rather than taking one, because sibling tickets run in parallel (0024 and 0025 are reserved for tickets 01 and 07).

**Blocked by:** 03 (Command boundary and check)

**Status:** ready-for-agent

- [ ] `smolquint quint` runs through the command boundary on the async runner with inherited stdio, and stdin, stdout and stderr pass through byte for byte
- [ ] SIGINT, SIGTERM and SIGHUP are forwarded to the child group, and the exit code is 128+signal
- [ ] The passthrough tests, including the real-signal ones, pass on both backends
- [ ] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [ ] The PR body maps every removed or rewritten test to the test that replaces it
