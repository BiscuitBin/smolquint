# 0018: `smolquint doctor`, virtualization probe seam, and Studio capability checks

## Status

Accepted — amended by [decision 0031](0031-studio-in-smolvm-and-spec-flow.md): smolvm uses Hypervisor.framework, so ticket 12's launcher validates host Rosetta and `smolvm` readiness instead of a Virtualization.framework backend

## Context

`smolquint` must diagnose the host environment (`smolquint doctor`) across macOS arm64 (with and without hardware virtualization), Linux x86_64 (including cloud agents without virtualization), and unsupported platforms, reporting platform support, virtualization availability, pinned tool cache state, and which features (`check`, `verify`, `studio`) can run here in both human-readable and machine-readable formats. Future Quint Studio commands (ticket 12) must reuse the exact same capability check to refuse cleanly on Linux, unsupported platforms, and hosts without virtualization. Meanwhile, `just check` must remain completely offline and deterministic ([decision 0015](0015-process-and-download-seams.md)), and `doctor` must reuse the per-user tool cache's checksum inspection without downloading, blocking, or modifying files ([decision 0013](0013-per-user-tool-cache.md)).

## Decision

- **Virtualization probe seam (`smolquint.capabilities.VirtualizationProbe`):** Place hardware virtualization detection behind an async `VirtualizationProbe` protocol returning `VirtualizationStatus(available, detail)`, with an in-memory `FakeVirtualizationProbe` in `smolquint.fakes` for offline tests.
  - On macOS (`Darwin`), `SystemVirtualizationProbe` invokes `/usr/sbin/sysctl -n kern.hv_support` through the existing `ProcessRunner` seam ([decision 0015](0015-process-and-download-seams.md)) with a minimal `PATH` and bounded timeout; stdout `"1"` reports Apple Hypervisor.framework available, `"0"` reports unavailable, and launch failures, timeouts, or non-zero exits report unavailable with the diagnostic cause. `kern.hv_support=1` shows Hypervisor.framework support only — it is a necessary but not sufficient check for running Quint Studio in a VM; ticket 12's Studio launcher must still validate host Rosetta and `smolvm` readiness (pinned version, hypervisor entitlement, and a VM that starts) and report any refusal clearly (amended by [decision 0031](0031-studio-in-smolvm-and-spec-flow.md)).
  - On Linux (`Linux`), `SystemVirtualizationProbe` checks whether `/dev/kvm` exists as a character device (`stat.S_ISCHR`) and is readable and writable by the current user (`os.R_OK | os.W_OK`), with injectable `stat_fn`/`access_fn` hooks so unit tests cover every KVM state without root privileges.
  - Other operating systems report virtualization detection unsupported (`available=False`).
- **Reusable async capability functions (`smolquint.capabilities`):**
  - `assess_capabilities(host=..., virtualization_probe=...)` evaluates `check`, `verify`, and `studio` against `HostPlatform` (from `smolquint.pins.detect_host_platform`, which represents both supported and unsupported hosts without raising) and `VirtualizationStatus`.
  - `check` and `verify` are available on every supported platform (`linux-x86_64` and `darwin-arm64`) regardless of virtualization, because the Quint CLI and Apalache run directly on the host.
  - `studio` is available only on `darwin-arm64` with `virtualization.available == True`.
  - `check_studio_capability(...)` returns the `FeatureCapability` for Studio, and `require_studio_capability(...)` raises `StudioUnavailableError` (subclass of `SmolquintError`) with the refusal reason so future `smolquint studio` commands refuse with one call.
- **Read-only `smolquint doctor` (`smolquint.doctor`, `smolquint.cli`):**
  - Routes all pinned tool inspection through one read-only `ToolCache.inspect(pin) -> CacheState` entry point (and `ToolCache.artifact_path(pin)`), keeping standalone-binary inspection behind it so later tickets adding archive-backed tools (Rust evaluator, Temurin 21 JRE, Apalache) only extend `ToolCache`, not `doctor`.
  - Hardens cache inspection against non-regular entries including FIFOs by calling `os.lstat` first, rejecting non-regular entries, opening with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, and checking `os.fstat` before hashing.
  - Always prints a report (human-readable by default, or versioned JSON via `--json` with `schema_version = 1`), working outside any project directory without downloading or mutating files:
    - On unsupported hosts, cache-dir resolution is best-effort and `doctor` reports `platform.supported = false`, an empty tool list, and all three features unavailable, exiting `0`.
    - On supported hosts, cache-dir resolution failures (such as `SMOLQUINT_CACHE_DIR=~nonexistent-user`) or cache inspection `OSError`s (such as an override pointing at a regular file) are reported in the diagnostic output with tool state `"error"` and the diagnostic reason, and `doctor` exits `1`.

## Consequences

- `smolquint doctor` and future `smolquint studio` commands share one source of truth for platform and virtualization gating, preventing drift between diagnostic reporting and command refusal.
- Adding new binary or archive-backed tools to `PinSet.tools_for(platform)` and `ToolCache.inspect(pin)` automatically surfaces them in `smolquint doctor` without changing doctor's inspection logic.
- `smolquint doctor` always emits a structured report even when the cache override is broken or a FIFO occupies a cache path, while signaling genuine cache errors on supported hosts with tool state `"error"` and a non-zero exit code.
- Because `kern.hv_support=1` proves Hypervisor.framework support only, ticket 12's Studio launcher remains responsible for validating host Rosetta and `smolvm` readiness, and for refusing with a clear message if VM startup prerequisites fail (amended by [decision 0031](0031-studio-in-smolvm-and-spec-flow.md)).
