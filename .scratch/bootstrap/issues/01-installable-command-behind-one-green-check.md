# 01: Installable command behind one green check

**What to build:** A contributor clones the repo, runs `just initialize`, then `just check`, and gets a green result. The project installs a Typer command, `smolquint`, whose only behaviour is help and version output. rove is the reference for the project shape.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

- [ ] `smolquint --version` prints the version, which is written in exactly one place; `smolquint --help` works
- [ ] The package uses a src layout, ships type information, supports Python 3.11 and later, and carries the Apache-2.0 licence file and metadata
- [ ] Typer is the only direct runtime dependency; `smolmachines` is not added yet
- [ ] Development tools are exact-pinned at the stable version current when the ticket is done, and the lockfile is committed
- [ ] `just check` runs the lockfile check, ruff lint and format check, mypy strict and pytest, and stops at the first failure
- [ ] `just check` fails if a step changes the worktree, and still works when there were uncommitted changes before it started
- [ ] `just format` applies automatic fixes; no check does
- [ ] After `just initialize`, `just check` passes with no network
- [ ] Both commands work in a fresh clone and in a secondary git worktree, and two worktrees do not share an environment
- [ ] The hand-back shows each check failing on a deliberate violation, then passing once it is removed
