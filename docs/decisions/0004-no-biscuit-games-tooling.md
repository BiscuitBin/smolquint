# 0004: Self-contained tooling without biscuit-games-tooling

## Status

Accepted

## Context

Sibling BiscuitBin repositories (such as `rove`) route their check runner and validators through an external Git-sourced package, `biscuit-games-tooling`. That package requires Python 3.14, forces a split 3.14-only dependency group (so the full check gate cannot run on older supported Python versions), and pulls in repository-wide conventions that do not fit `smolquint`.

## Decision

Do not depend on or copy from `biscuit-games-tooling`. Keep `smolquint`'s orchestration scripts (`scripts/check.py`, `scripts/initialize.sh`) and `Justfile` self-contained in this repository, written against Python 3.11+ and POSIX `sh`.

## Consequences

- The entire `just check` gate runs identically on Python 3.11 and Python 3.14 with no split tooling group or external Git dependency.
- Contributors and agents can inspect and update the check runner directly in this repository without coordinating releases across another repo.
- Shared conventions with sibling repositories are maintained independently rather than enforced by a shared checker package.
