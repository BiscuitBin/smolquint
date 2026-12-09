# 03: Tracer bullet: `smolquint init`, a pinned Quint install, and `smolquint check` that typechecks

**What to build:** The first end-to-end path. In any project, Python or not, `smolquint init` writes a `smolquint.toml` and a starter spec, and `smolquint check` installs the pinned Quint and typechecks every configured spec. Project config lives in `smolquint.toml` because non-Python projects have no `pyproject.toml`.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Update the Allium spec first, then land tests, code and docs together. Record any consequential choice in a decision record. `just check` passes offline. Follow the installation approach from 01's decision record. Each smolquint release ships exactly one tested set of tool versions and checksums. Downloads go to a per-user cache keyed by version and checksum, never into the project or worktree. Every process smolquint starts, downloads included, sits behind a seam with a fake. `just check` stays offline and keeps its 95% branch-coverage floor; real downloads and real Quint runs live only in a separate live recipe and CI job.

**Blocked by:** 01 (Spike: how smolquint gets Quint, Java and Apalache)

**Status:** ready-for-agent

- [ ] `smolquint init` writes `smolquint.toml` and a starter spec that typechecks, and refuses to overwrite an existing config
- [ ] The shipped pin set names the Quint version and checksum for macOS arm64 and Linux x86_64
- [ ] Downloads are checksum-verified before use, a mismatch fails without leaving a usable file, and a second run reuses the cache
- [ ] `smolquint check` typechecks every configured spec and reports each failure against its spec
- [ ] `smolquint check` fails when no specs are configured or a configured spec is missing
- [ ] Tests run offline against fake download and process seams
- [ ] A live recipe and a CI job run a real Quint on a fixture project
- [ ] Decision records for `smolquint.toml` as the config file, the per-user cache, one shipped pin set per release, and process seams with fakes
