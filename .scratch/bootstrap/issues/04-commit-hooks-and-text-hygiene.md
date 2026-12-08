# 04: Commit hooks and text hygiene

**What to build:** Committing runs fast checks on the change, and `just check` runs the same checks across the repo, so problems surface before CI.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. No Quint, Quint Studio or VM behaviour. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization.

**Blocked by:** 01 (Installable command behind one green check)

**Status:** ready-for-agent

- [ ] prek runs the hooks, with third-party hooks pinned to a commit
- [ ] Hooks cover Python lint and types, file basics (merge markers, large files, valid TOML, YAML and JSON), EditorConfig, markdown, spelling, offline links, shell scripts, GitHub workflows and secrets
- [ ] The secrets hook is upstream ripsecrets, and its output does not print the secret it found; if upstream cannot do that, choose another scanner and record why
- [ ] Hooks only report; `just fix` is the one command that repairs
- [ ] `just initialize` prepares everything the hooks need, so `just check` stays offline
- [ ] Commits from the primary checkout and from a secondary worktree both run the hooks, and deleting a worktree does not break commits elsewhere
- [ ] The existing tickets pass the text hooks
- [ ] The hand-back shows a commit blocked by a lint error and one blocked by a fake secret
