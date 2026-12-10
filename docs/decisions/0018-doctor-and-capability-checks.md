# 0018: `smolquint doctor`, virtualization probe seam, and Studio capability checks

## Status

Accepted

## Context

`smolquint` must diagnose the host environment (`smolquint doctor`) across macOS arm64 (with and without hardware virtualization), Linux x86_64 (including cloud agents without virtualization), and unsupported platforms, reporting platform support, virtualization availability, pinned tool cache state, and which features (`check`, `verify`, `studio`) can run here in both human-readable and machine-readable formats. Future Quint Studio commands (ticket 12) must reuse the exact same capability check to refuse cleanly on Linux, unsupported platforms, and hosts without virtualization. Meanwhile, `just check` must remain completely offline and deterministic ([decision 0015](0015-process-and-download-seams.md)), and `doctor` must reuse the per-user tool cache's checksum inspection without downloading or modifying files ([decision 0013](0013-per-user-tool-cache.md)).

## Decision

- **Virtualization probe seam (`smolquint.capabilities.VirtualizationProbe`):** Place hardware virtualization detection behind a `VirtualizationProbe` protocol returning `VirtualizationStatus(available, detail)`, with an in-memory `FakeVirtualizationProbe` in `smolquint.fakes` for offline tests.
  - On macOS (`Darwin`), `SystemVirtualizationProbe` invokes `/usr/sbin/sysctl -n kern.hv_support` through the existing `ProcessRunner` seam ([decision 0015](0015-process-and-download-seams.md)) with a minimal `PATH` and bounded timeout; stdout `"1"` reports Apple Hypervisor.framework available, `"0"` reports unavailable, and launch failures, timeouts, or non-zero exits report unavailable with the diagnostic cause.
  - On Linux (`Linux`), `SystemVirtualizationProbe` checks whether `/dev/kvm` exists as a character device (`stat.S_ISCHR`) and is readable and writable by the current user (`os.R_OK | os.W_OK`), with injectable `stat_fn`/`access_fn` hooks so unit tests cover every KVM state without root privileges.
  - Other operating systems report virtualization detection unsupported (`available=False`).
- **Reusable capability functions (`smolquint.capabilities`):**
  - `assess_capabilities(host=..., virtualization_probe=...)` evaluates `check`, `verify`, and `studio` against `HostPlatform` (from `smolquint.pins.detect_host_platform`, which represents both supported and unsupported hosts without raising) and `VirtualizationStatus`.
  - `check` and `verify` are available on every supported platform (`linux-x86_64` and `darwin-arm64`) regardless of virtualization, because the Quint CLI and Apalache run directly on the host.
  - `studio` is available only on `darwin-arm64` with `virtualization.available == True`.
  - `check_studio_capability(...)` returns the `FeatureCapability` for Studio, and `require_studio_capability(...)` raises `StudioUnavailableError` (subclass of `SmolquintError`) with the refusal reason so future `smolquint studio` commands refuse with one call.
- **Read-only `smolquint doctor` (`smolquint.doctor`, `smolquint.cli`):**
  - Inspects every pin returned by `PinSet.tools_for(platform)` via `ToolCache.inspect_binary(pin)` (`missing`, `valid`, or `corrupt`) without downloading, creating cache directories, or `chmod`-ing files. Works outside any project directory and exits `0` after emitting the report (human-readable by default, or versioned JSON via `--json` with `schema_version = 1`).
  - Unsupported platforms report `platform.supported = false`, an empty tool list, and all three features unavailable with clear reasons instead of aborting.

## Consequences

- `smolquint doctor` and future `smolquint studio` commands share one source of truth for platform and virtualization gating, preventing drift between diagnostic reporting and command refusal.
- Adding new tools to `PinSet.tools_for(platform)` (Rust evaluator, Temurin 21 JRE, Apalache, smolvm, Studio) automatically surfaces them in `smolquint doctor` without changing doctor's inspection logic.
- Both human and `--json` outputs stay stable and script-friendly even on Linux, unsupported platforms, or uninitialized caches because `doctor` is strictly read-only and exits `0` whenever inspection succeeds.
- On macOS, `kern.hv_support=1` verifies kernel hypervisor availability without booting a VM; if a later Studio spike finds an additional entitlement or OS-version prerequisite on macOS, `SystemVirtualizationProbe` and `_evaluate_studio_feature` are the single place to add it.
