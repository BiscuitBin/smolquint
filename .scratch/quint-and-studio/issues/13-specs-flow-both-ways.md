# 13: Specs flow both ways between the repo and Studio

**What to build:** Hand-written specs in the repo show up in Studio, and specs Studio writes land in the repo, where `smolquint check` and `smolquint verify` pick them up. Needs the maintainer, because Studio needs sign-in.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Use the mechanism recommended in 02's decision record.

**Blocked by:** 12 (Studio tracer: `smolquint studio up`, `down` and `status`)

**Status:** needs-maintainer

- [ ] A hand-written spec configured in `smolquint.toml` appears in Studio
- [ ] A spec Studio writes lands in the repo where the user can review and commit it
- [ ] `smolquint check` and `smolquint verify` pick up Studio's specs without hand-editing config
- [ ] The docs show the round trip
