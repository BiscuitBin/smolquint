# 06: `smolquint doctor`

**What to build:** `smolquint doctor` reports the platform, whether virtualization is available, the installed and pinned tools, and which features can run here. Studio runs only on macOS arm64; the Quint CLI and verify also run on Linux. Where there is no virtualization, as in many cloud agents, the CLI and verify still run directly on the machine.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline.

**Blocked by:** 03 (Tracer bullet: `smolquint init`, a pinned Quint install, and `smolquint check` that typechecks)

**Status:** ready-for-agent

- [ ] Reports the platform and whether virtualization is available
- [ ] Reports each pinned tool, whether it is installed, and whether the installed copy matches the pin
- [ ] Reports which features can run here: check, verify and Studio
- [ ] Has a machine-readable output as well as the human one
- [ ] Exposes the capability check so Studio commands can reuse it to refuse with a clear message
- [ ] Tests cover macOS arm64 with and without virtualization, and Linux, through fakes
