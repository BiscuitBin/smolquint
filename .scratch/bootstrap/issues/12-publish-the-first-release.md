# 12: Publish the first release

**What to build:** Anyone with uv can run `uvx smolquint --version`. This also claims the PyPI name, which is not reserved until the first upload. The release has no Quint features, so the README must say so; if you would rather not publish a placeholder, hold this ticket until the first feature lands.

**Blocked by:** 11 (PyPI release workflow)

**Status:** ready-for-human

- [ ] A pending trusted publisher for `smolquint` is registered on PyPI
- [ ] The `release` environment exists, requires the maintainer's approval, and accepts only version tags
- [ ] Version 0.0.1 is tagged, approved and published
- [ ] `uvx smolquint --version` prints 0.0.1 on a machine or cache that has never seen the project
- [ ] The PyPI page shows the README and the Apache-2.0 licence
