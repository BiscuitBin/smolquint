# 0005: Allium specifications and the `alliumpy` gate

## Status

Accepted

## Context

`smolquint` will grow CLI commands and configuration workflows where edge cases,
refusals, and exit codes are easy to lose in prose or code refactors. We want
product behaviour stated in Allium specifications before it is implemented, and
checked mechanically offline in `just check` without depending on external
tooling wrappers or downloading binaries at check time.

## Decision

- Specifications live under `docs/specs/`, starting with the root module
  `docs/specs/smolquint.allium`.
- Specifications are the source of truth for **product behaviour**: triggers,
  guards, state transitions, outputs, exit codes, and surface guarantees.
  Implementation details (module layout, libraries, tooling, and code style)
  stay in code, guides, and decision records rather than specs.
- A specification update is **required** whenever user-visible product
  behaviour is added or changed — update the spec first, derive or update tests
  from it, then change the code. Pure refactors, documentation edits, and
  developer-tooling or CI changes that do not alter product behaviour do not
  require a spec change.
- `alliumpy` is exact-pinned in `[dependency-groups].dev` (never as a runtime
  dependency). Its wheel bundles upstream's Allium checker and analyser as a
  native extension, so `just initialize` populates everything needed and
  `just spec-gate` / `just check` run `alliumpy gate docs/specs` completely
  offline.
- No Allium skills are vendored into this repository.

## Consequences

- Every behaviour change edits the spec alongside tests and code, catching
  syntax, reference, and warning issues before merge and failing if no `.allium`
  files are found.
- `alliumpy` depends on `typer` (for `alliumpy gate`), and `smolquint` also
  depends on `typer` at runtime. Because both resolve together in the
  development environment (`uv.lock`), `alliumpy`'s `typer` version range
  constrains `smolquint`'s `typer` range during development: upgrading
  `smolquint` to a newer `typer` minor requires `alliumpy` to support that range
  first (or running the gate in a separate environment).
- Passing `just spec-gate` proves the specs are well-formed and warning-free;
  matching implementation behaviour to the spec still relies on tests and
  review.
