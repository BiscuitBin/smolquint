# 03: Coverage floor and wheel smoke test

**What to build:** `just check` proves the built wheel installs and runs outside the source tree, and that tests cover the package.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 01 (Installable command behind one green check)

**Status:** ready-for-agent

- [ ] The check fails when combined line and branch coverage falls below 95%, with the floor set in one place
- [ ] Code run through the installed command in a subprocess counts towards coverage
- [ ] The check builds the wheel and source distribution, installs the wheel with its locked dependencies into a clean environment, and runs `smolquint --version` there
- [ ] The smoke test cannot import the package from the source tree and cannot pick up an old wheel
- [ ] The source distribution leaves out tickets, CI config and scratch files
- [ ] `just check` still needs no network after `just initialize`
- [ ] The hand-back shows the smoke test failing on a deliberately broken wheel and the floor failing on an untested branch
