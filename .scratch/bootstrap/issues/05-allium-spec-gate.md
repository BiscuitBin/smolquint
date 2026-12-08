# 05: Allium spec gate

**What to build:** Specs live in the repo and `just check` verifies them, so product behaviour can be specified before it is built. The checker is the `alliumpy` package from PyPI, whose `alliumpy gate` command runs both check and analyse.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 01 (Installable command behind one green check)

**Status:** ready-for-agent

- [ ] `alliumpy` is an exact-pinned development dependency, not a runtime one
- [ ] One root spec describes only the existing version behaviour, with no Quint or VM behaviour
- [ ] `just check` runs the spec gate, offline, and it also runs alone as its own recipe
- [ ] The gate fails if no spec files are found
- [ ] A decision record says what specs decide, when one is required, and that `alliumpy` shares Typer with smolquint, so its Typer range limits ours during development
- [ ] No Allium skills are vendored
- [ ] The hand-back shows the gate failing on a spec with a warning, then passing
