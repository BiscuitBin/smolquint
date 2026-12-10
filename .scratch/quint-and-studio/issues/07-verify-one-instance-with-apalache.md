# 07: Verify one instance with Apalache

**What to build:** `smolquint verify` model-checks each instance listed in `smolquint.toml` with Apalache and reports, for each one, whether it held, was violated, or hit a tool error. Instances are declared with explicit config, not pachinko's `Rule`, `witness_` or `Canary` naming conventions.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Use the pass/fail signal chosen in 01's decision record. Keep the process seams and the offline `just check` from 03.

**Blocked by:** 03 (Tracer bullet: `smolquint init`, a pinned Quint install, and `smolquint check` that typechecks)

**Status:** ready-for-agent

- [x] The pinned Java runtime and Apalache install into the user cache with verified checksums
- [x] Each instance names its main module, init, step, max steps and the invariants to check
- [x] Every run gets its own free port, and its Apalache server is stopped even when the run fails or is interrupted
- [x] A violation is reported distinctly from a tool error, with its own exit code
- [x] The live recipe verifies a fixture with one holding and one violated instance
- [x] A decision record for explicit verify config over naming conventions
