# 07: CI on Linux and macOS

**What to build:** Every pull request and every push to `main` runs the same `just check` a contributor runs.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 01 (Installable command behind one green check), 06 (Create the GitHub repository)

**Status:** done

- [x] The full check runs on Linux with Python 3.11 and 3.14, and on Apple Silicon macOS with 3.14; logs show the Python version used
- [x] CI sets up through `just initialize` and has no check logic of its own
- [x] One job named `check` summarises the rest, and fails if any of them failed, was cancelled or was skipped
- [x] Actions are pinned to commits, the token is read-only, and no secrets are used
- [x] A newer push cancels the older run on a pull request, but never on `main`
- [x] Dependencies and any hook environments are cached
- [x] No job starts a VM
- [x] The hand-back links a green pull request run and one that a deliberate failure turned red
