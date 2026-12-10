# 11: Reproduce pachinko's verify results with smolquint

**What to build:** The acceptance test for the verify pipeline. A `smolquint.toml` for the model on pachinko's `quint-spec` branch reproduces the canary, pass, witness and mutant results recorded in its `verify.txt`.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Local only: nothing is committed or pushed to pachinko. Gaps are filed as follow-up tickets here, not patched in this ticket.

**Blocked by:** 08 (Canary and witness checks), 09 (Mutant checks)

**Status:** ready-for-agent

- [x] A `smolquint.toml` covers every instance, canary, witness and mutant in pachinko's verify run
- [x] Each result matches `verify.txt`, or the difference is explained
- [x] The hand-back compares run time with pachinko's scripts
- [x] Each gap found is filed as a follow-up ticket
