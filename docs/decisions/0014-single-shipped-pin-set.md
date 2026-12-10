# 0014: One shipped pin set per release

## Status

Accepted

## Context

Quint, its Rust evaluator, Apalache, and Java form a tightly coupled toolchain ([decision 0011](0011-quint-java-apalache-toolchain.md)): a given Quint release expects a specific Rust evaluator tag and Apalache version, and `--out` JSON formats and flags vary across releases. Allowing projects to specify arbitrary Quint versions or custom download URLs in `smolquint.toml` would turn `smolquint` into an unbounded matrix of untested tool combinations and weaken supply-chain integrity by requiring runtime trust of unverified upstream hashes.

## Decision

- Each `smolquint` release ships exactly one curated, immutable, end-to-end tested pin set (`smolquint.pins.SHIPPED_PINS`) declaring the exact version, HTTPS download URL, and SHA-256 checksum for every supported platform (`linux-x86_64` and `darwin-arm64`).
- `smolquint.toml` does not allow overriding tool versions, download URLs, or checksums; projects select a toolchain version by pinning the `smolquint` package version they run.
- Updating a tool pin is a deliberate `smolquint` release change verified on both Linux x86_64 and macOS arm64 through the live smoke workflow.

## Consequences

- Every `smolquint` version corresponds to one known-good, checksum-verified combination of Quint (and later evaluator, JRE, and Apalache), eliminating version-skew failures between Quint and its companions.
- Supply-chain verification is self-contained inside the installed `smolquint` wheel: downloads are checked solely against the shipped SHA-256 digests, never against checksum files fetched from the download host at runtime.
- Users who need a newer or older Quint release upgrade or pin `smolquint` rather than editing a version field in `smolquint.toml`.
- Revisit only if a strong need emerges for opt-in preview channels or enterprise mirrors, which would require explicit trust-root and compatibility rules.
