# 14: Studio isolation controls

**What to build:** The project can keep chosen folders and secret files away from Studio. Hiding listed folders and refusing to start when secret files would be visible are required. A read-only repo mount and blocking local-network traffic are added only if 02's decision record recommends them, and then as config options.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Never read, print or commit the contents of a secret file; detection names the file only.

**Blocked by:** 12 (Studio tracer: `smolquint studio up`, `down` and `status`)

**Status:** ready-for-agent

- [ ] Folders listed in `smolquint.toml` are not visible inside the VM
- [ ] `studio up` refuses to start when a secret file would be visible, and names it
- [ ] The secret-file patterns are documented and can be extended in config
- [ ] If 02 recommends them, a read-only repo mount and local-network blocking are config options; otherwise the ticket records that they were not needed
