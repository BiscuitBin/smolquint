# 05: Both ways of installing smolquint work

**What to build:** A project can use smolquint through `uvx` or `pipx` without adding it as a dependency, or as a Python dev dependency. Both routes are equally supported and both are tested.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 03 (Tracer bullet: `smolquint init`, a pinned Quint install, and `smolquint check` that typechecks)

**Status:** ready-for-agent

- [x] A fixture non-Python project runs `init` and `check` through `uvx`, using a locally built wheel
- [x] A fixture Python project with smolquint as a dev dependency runs `init` and `check`
- [x] Both fixtures run offline in `just check` against the fakes, and for real in the live recipe
- [x] The docs show both routes, including `pipx`, with the same commands
