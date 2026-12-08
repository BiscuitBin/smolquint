# 0006: Commit hooks, secret redaction, and `just fix`

## Status

Accepted

## Context

Commit hooks and `just check` run the same read-only checks across the repository via `prek`, offline after `just initialize`. Three design choices needed explicit resolution:

1. **Secret scanner output:** Ticket 04 specifies upstream `ripsecrets` only if its output does not print the secret it found. Upstream `sirwart/ripsecrets` (`v0.1.11`, and current `main`) uses `grep::printer::StandardBuilder` to print either the full matching line or (with `--only-matching`) the secret itself, with no `--redact`, `--quiet`, or filename-only option.
2. **Repair commands:** Ticket 01 introduced `just format` for Python (`ruff check --fix-only` and `ruff format`), while Ticket 04 requires `just fix` to be the single command that repairs everything.
3. **Git worktree hook sharing:** Git stores repository hooks in the common git directory shared by all worktrees. By default, `prek install` embeds the absolute path of the installing worktree's `.venv/bin/prek`; deleting that worktree breaks commits in every remaining checkout.

## Decision

- **Use pinned upstream `gitleaks` (`v8.30.1`) instead of `ripsecrets`**, alongside `prek`'s built-in `detect-private-key`. Gitleaks runs completely offline, builds with the Go toolchain `prek` already uses for `editorconfig-checker` and `actionlint`, and supports `--redact` (100% redaction by default), replacing matched secrets with `REDACTED` across `Secret`, `Match`, and `Line`. The hook runs `gitleaks dir --redact` over the exact tracked/staged text files `prek` passes, so both `git commit` and `just check` scan the right files while ignoring untracked and gitignored files such as `.env`.
- **Make `just fix` the single repair command, delegating Python fixes to `just format`.** `just format` stays as the narrow Python-only recipe from Ticket 01 (keeping `ruff` flags in one place and preserving compatibility), while `just fix` runs `format` followed by `.pre-commit-fix.yaml` (`end-of-file-fixer`, `mixed-line-ending`, `trailing-whitespace`, and `markdownlint-cli2 --fix`). Every hook in `.pre-commit-config.yaml` is strictly read-only.
- **Install the shared hook with a worktree-independent launcher.** `scripts/install_hooks.py` runs `prek install --scope repo --force --hook-type=pre-commit --hook-command "env -u VIRTUAL_ENV uv run --frozen --offline --no-sync prek"`, so the shared Git hook (config entry on Git 2.54+, or `.git/hooks/pre-commit` shim on older Git) never contains a path into any worktree's `.venv`.

## Consequences

- Blocked commits and CI logs never print leaked credentials.
- Contributors have one repair command (`just fix`) and one gate (`just check`), while `just format` still works for Python-only formatting.
- Creating or deleting secondary git worktrees never breaks commits in any other worktree, provided each checkout has run `just initialize` to create its own `.venv`.
- Updating hook pins means updating the 40-character commit SHA in `.pre-commit-config.yaml` (and `.pre-commit-fix.yaml` for `markdownlint-cli2`, plus `LYCHEE_VERSION` for `lychee`) and rerunning `just initialize`.
