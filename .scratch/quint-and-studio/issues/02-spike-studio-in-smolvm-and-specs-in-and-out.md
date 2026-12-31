# 02: Spike: Studio in smolvm, and how specs get in and out

**What to build:** A decision record, from named experiments, on how Quint Studio runs in a smolvm VM and how specs move between a project and Studio. Pachinko mounted its repo into Studio correctly, but nobody checked whether Studio shows hand-written specs. Studio writes specs from code and keeps them in its own data folder or in a tracked `quint-specs/` folder with a `quint.lock`. This spike is time-boxed and needs the maintainer, because Studio needs Google and AI-provider sign-in.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Experiments are throwaway and stay out of the package and its tests; only the decision record lands. No smolquint behaviour. Studio runs on macOS arm64 only, and smolvm is a hard requirement. Never read, print or commit credentials or sign-in tokens.

**Blocked by:** None (can start immediately)

**Status:** needs-maintainer

- [ ] Put a hand-written spec in `quint-specs/` with a tracked `quint.lock` and record whether Studio shows it
- [ ] Call Studio's `import_project` and `setup_project` MCP tools and record what each does
- [ ] Record what a scan writes to Studio's data folder
- [x] Find whether the working directory or the git root identifies the project
- [x] Check whether versioned Studio download URLs work, so a release can pin one
- [ ] Check whether today's smolvm (1.40.x) runs Studio under Rosetta
- [x] Compare smolvm's Python SDK (`smolmachines`) with calling its CLI, and pick one
- [ ] Check whether a macOS GitHub runner can boot smolvm
- [ ] Decide whether a read-only repo mount and blocking local-network traffic are needed
- [ ] Recommend the mechanism for specs flowing both ways, for use by 13 (Specs flow both ways between the repo and Studio)

Partial results are in [decision 0031](../../../docs/decisions/0031-studio-in-smolvm-and-spec-flow.md) (proposed). Its "Still open" table covers every unticked item.
