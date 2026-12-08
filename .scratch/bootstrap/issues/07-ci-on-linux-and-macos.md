# 07: CI on Linux and macOS

**What to build:** Every pull request and every push to `main` runs the same `just check` a contributor runs.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 01 (Installable command behind one green check), 06 (Create the GitHub repository)

**Status:** ready-for-agent

- [ ] The full check runs on Linux with Python 3.11 and 3.14, and on Apple Silicon macOS with 3.14; logs show the Python version used
- [ ] CI sets up through `just initialize` and has no check logic of its own
- [ ] One job named `check` summarises the rest, and fails if any of them failed, was cancelled or was skipped
- [ ] Actions are pinned to commits, the token is read-only, and no secrets are used
- [ ] A newer push cancels the older run on a pull request, but never on `main`
- [ ] Dependencies and any hook environments are cached
- [ ] No job starts a VM
- [ ] The hand-back links a green pull request run and one that a deliberate failure turned red
