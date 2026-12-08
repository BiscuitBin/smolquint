# 11: PyPI release workflow

**What to build:** Pushing a version tag builds, tests and publishes smolquint to PyPI with no stored credentials.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 03 (Coverage floor and wheel smoke test), 07 (CI on Linux and macOS)

**Status:** ready-for-agent

- [ ] Only a version tag can publish; a manual run does everything except publish
- [ ] The workflow fails if the tag and package version differ, or the tagged commit is not on `main`
- [ ] The full check runs first, and the files published are the same ones that were smoke-tested
- [ ] Publishing uses PyPI trusted publishing in a `release` environment, and only that job can request the publishing token
- [ ] A running release is never cancelled by another
- [ ] A changelog exists, and a short release guide covers versioning, tagging and what to do when a release fails
- [ ] The hand-back links a green manual run
