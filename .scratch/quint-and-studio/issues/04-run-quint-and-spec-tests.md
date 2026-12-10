# 04: Run Quint and spec tests through smolquint

**What to build:** `smolquint quint …` passes any command through to the pinned Quint, and `smolquint check` also runs the project's spec tests.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Keep the process seams and the offline `just check` from 03.

**Blocked by:** 03 (Tracer bullet: `smolquint init`, a pinned Quint install, and `smolquint check` that typechecks)

**Status:** ready-for-agent

- [x] `smolquint quint …` passes its arguments, exit code and output through unchanged
- [x] Quint runs with a clean environment and the project's `QUINT_HOME`, so no user-level Quint state leaks in
- [x] The pinned Rust evaluator is installed ahead of time and Quint never downloads it at run time
- [x] `smolquint check` runs the `quint test` targets configured in `smolquint.toml` after typechecking
- [x] A failing spec test fails `check` and names the test
- [x] The live recipe covers a passing and a failing spec test
