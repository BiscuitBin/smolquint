# 05: `doctor` and capability probes on anyio

**What to build:** Move `smolquint doctor` and the capability probes (`capabilities.py`, `doctor.py`) onto the command boundary and the async runner. Probe timeouts become cancel scopes. JSON and human output stay exactly the same. Any public capability-check function that later Studio commands will call keeps a stable signature; if it must become async, say so in the PR and keep a thin synchronous wrapper only if a caller outside the command boundary needs one. Tickets 04 and 06 run in parallel and also touch `cli.py`, the Allium spec and the allowlists: keep your edits to doctor's parts.

**Constraints:** Follow decision 0024 (written by ticket 01) and its Allium invariants. Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Checks stay sequential, and exit codes, messages and receipts are unchanged. `just check` passes offline on both the asyncio and trio backends with the 95% branch-coverage floor; never weaken, skip or disable a check, and never mark a test skip or xfail on one backend to make it pass. Remove a module from the banned-API or AST-gate legacy allowlist as soon as it no longer needs it. New ruff suppressions carry a reason. Record any consequential choice in a decision record, using only the number reserved for this ticket: 0024 for 01, 0025 for 07, 0026 for 02, 0027 for 03, 0028 for 04, 0029 for 05, 0030 for 06 and 0031 for 08, because sibling tickets run in parallel.

**Blocked by:** 03 (Command boundary and check)

**Status:** ready-for-agent

- [ ] Capability probes and `smolquint doctor` run async on the async runner through the command boundary
- [ ] Doctor's JSON and human output are unchanged, shown by the existing golden or snapshot tests passing unmodified (or a mapped replacement)
- [ ] Probe timeouts use cancel scopes, with tests for a probe that hangs past its limit on both backends
- [ ] The Allium spec was updated before the code and `just spec-gate` passes
- [ ] `just check` passes on both backends (asyncio and trio) with the 95% coverage floor, and CI's six gate legs are green
- [ ] The PR body maps every removed or rewritten test to the test that replaces it
