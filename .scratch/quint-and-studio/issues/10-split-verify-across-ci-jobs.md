# 10: Split verify across CI jobs

**What to build:** A project can spread verify over several CI jobs. `smolquint verify --part N/M` runs one share of the checks and writes a receipt, and a join step proves every check ran exactly once and passed.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 08 (Canary and witness checks), 09 (Mutant checks)

**Status:** ready-for-agent

- [ ] Instance, canary, witness and mutant checks are split into stable, deterministic parts
- [ ] Each part writes a receipt naming the checks it ran, their results, and the config and pin set they ran against
- [ ] The join step fails on a missing, duplicated or failed check, or receipts from different configs or pin sets
- [ ] A documented GitHub Actions example shows a project using smolquint with split verify
