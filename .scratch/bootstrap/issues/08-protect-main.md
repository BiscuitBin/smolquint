# 08: Protect `main`

**What to build:** Changes reach `main` only through a pull request with a green check.

**Blocked by:** 07 (CI on Linux and macOS)

**Status:** ready-for-human

- [ ] `main` requires a pull request and the `check` job, and only that job
- [ ] Force pushes to `main` and deleting it are blocked
- [ ] Merged branches are deleted automatically
- [ ] A direct push to `main` is refused, and a pull request with a red check cannot merge
