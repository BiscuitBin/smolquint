# 12: Studio tracer: `smolquint studio up`, `down` and `status`

**What to build:** `smolquint studio up` boots Quint Studio in a smolvm VM with the project mounted and prints its local URL with its token. `down` stops it and `status` reports it. Needs the maintainer, because Studio needs Google and AI-provider sign-in.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Follow 02's decision record. Studio runs on macOS arm64 only, and smolvm is a hard requirement. Without virtualization, Studio commands refuse with a clear message using the check from 06. Never read, print or commit credentials; the Studio URL token is printed only to the user's terminal.

**Blocked by:** 02 (Spike: Studio in smolvm, and how specs get in and out), 03 (Tracer bullet: `smolquint init`, a pinned Quint install, and `smolquint check` that typechecks), 06 (`smolquint doctor`)

**Status:** needs-maintainer

- [ ] smolvm and Studio are pinned and checksum-verified in the shipped pin set
- [ ] `studio up` boots the VM with the project mounted and prints the local URL with its token
- [ ] Studio data stays per project outside the repo, so sign-in survives a restart
- [ ] `studio down` stops the VM and `studio status` reports whether it is running
- [ ] Studio commands refuse clearly on Linux and where there is no virtualization
- [ ] Tests run offline against a fake smolvm seam; the live recipe boots a real VM
