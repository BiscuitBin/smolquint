# 02: Agent and contributor guide

**What to build:** An agent or person new to the repo can learn what smolquint is for, set it up, make a change and know when it is done.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 01 (Installable command behind one green check)

**Status:** ready-for-agent

- [ ] `AGENTS.md` is the single source of agent instructions and `CLAUDE.md` only points to it
- [ ] It covers the purpose, the check as definition of done, one worktree per ticket, where tickets live, scratch space, and which actions need authorization
- [ ] It points to the recipe list instead of repeating it, and stays short enough to read in full every session
- [ ] The README states the goal, that Quint features are not built yet, and how to run the command from source
- [ ] A contributing guide covers setup, the check and secondary worktrees
- [ ] A decisions folder has a short format and records for: the toolchain, the Python floor, the dependency pinning policy, and not using biscuit-games-tooling
- [ ] Following only these docs in a fresh clone reaches a green `just check`
