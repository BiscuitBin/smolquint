# Copyright 2026 Steven Cutting
"""Read-only `smolquint doctor` diagnostics and report formatting (decision 0018)."""

import json
from dataclasses import dataclass
from pathlib import Path

import smolquint
from smolquint.cache import CacheState, ToolCache, resolve_cache_dir
from smolquint.capabilities import (
    HostCapabilities,
    SystemVirtualizationProbe,
    VirtualizationProbe,
    assess_capabilities,
)
from smolquint.download import UrllibDownloader
from smolquint.pins import SHIPPED_PINS, HostPlatform, PinSet, detect_host_platform

DOCTOR_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DoctorRuntime:
    """Injected host, cache, virtualization probe, and pin set seams for `smolquint doctor`."""

    host: HostPlatform
    cache_dir: Path
    virtualization_probe: VirtualizationProbe
    pins: PinSet = SHIPPED_PINS


def default_doctor_runtime() -> DoctorRuntime:
    """Build the production runtime for `smolquint doctor` on the current host."""
    host = detect_host_platform()
    return DoctorRuntime(
        host=host,
        cache_dir=resolve_cache_dir(system=host.system),
        virtualization_probe=SystemVirtualizationProbe(),
        pins=SHIPPED_PINS,
    )


@dataclass(frozen=True)
class ToolReport:
    """Installation and pin-verification status of one pinned tool in the per-user cache."""

    name: str
    pinned_version: str
    pinned_sha256: str
    path: Path
    state: CacheState

    @property
    def installed(self) -> bool:
        """Return True when a cache entry exists at the pinned tool path."""
        return self.state is not CacheState.MISSING

    @property
    def matches_pin(self) -> bool:
        """Return True only when the installed copy is regular, executable, and matches SHA-256."""
        return self.state is CacheState.VALID

    def to_dict(self) -> dict[str, object]:
        """Serialize this tool report to a JSON-compatible dictionary."""
        return {
            "name": self.name,
            "pinned_version": self.pinned_version,
            "pinned_sha256": self.pinned_sha256,
            "path": str(self.path),
            "installed": self.installed,
            "matches_pin": self.matches_pin,
            "state": self.state.value,
        }


@dataclass(frozen=True)
class DoctorReport:
    """Complete read-only diagnostic report emitted by `smolquint doctor`."""

    smolquint_version: str
    cache_dir: Path
    capabilities: HostCapabilities
    tools: tuple[ToolReport, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize the full doctor report to a JSON-compatible dictionary."""
        host = self.capabilities.host
        virt = self.capabilities.virtualization
        return {
            "schema_version": DOCTOR_SCHEMA_VERSION,
            "smolquint_version": self.smolquint_version,
            "platform": {
                "id": host.platform.value if host.platform is not None else None,
                "system": host.system,
                "machine": host.machine,
                "supported": host.supported,
            },
            "virtualization": {
                "available": virt.available,
                "detail": virt.detail,
            },
            "cache_dir": str(self.cache_dir),
            "tools": [tool.to_dict() for tool in self.tools],
            "features": {
                item.feature.value: {
                    "available": item.available,
                    "reason": item.reason,
                }
                for item in self.capabilities.features()
            },
        }


def run_doctor(runtime: DoctorRuntime) -> DoctorReport:
    """Inspect host capabilities and cached pinned tools without downloading or mutating files."""
    capabilities = assess_capabilities(
        host=runtime.host,
        virtualization_probe=runtime.virtualization_probe,
    )
    cache = ToolCache(cache_dir=runtime.cache_dir, downloader=UrllibDownloader())

    tools = (
        tuple(
            ToolReport(
                name=pin.name,
                pinned_version=pin.version,
                pinned_sha256=pin.sha256,
                path=cache.binary_path(pin),
                state=cache.inspect_binary(pin),
            )
            for pin in runtime.pins.tools_for(runtime.host.platform)
        )
        if runtime.host.platform is not None
        else ()
    )

    return DoctorReport(
        smolquint_version=smolquint.__version__,
        cache_dir=cache.cache_dir,
        capabilities=capabilities,
        tools=tools,
    )


def format_doctor_human(report: DoctorReport) -> str:
    """Render `report` as plain, human-readable multi-line text."""
    host = report.capabilities.host
    virt = report.capabilities.virtualization
    platform_line = (
        f"{host.platform.value} ({host.system}/{host.machine}, supported)"
        if host.platform is not None
        else f"{host.system}/{host.machine} (unsupported)"
    )
    virt_label = "available" if virt.available else "unavailable"

    lines = [
        f"smolquint {report.smolquint_version}",
        f"Platform: {platform_line}",
        f"Virtualization: {virt_label} ({virt.detail})",
        f"Cache: {report.cache_dir}",
        "",
        "Tools:",
    ]

    if report.tools:
        for tool in report.tools:
            installed_label = "yes" if tool.installed else "no"
            matches_label = "yes" if tool.matches_pin else "no"
            lines.append(
                f"  {tool.name}  pinned {tool.pinned_version}  "
                f"installed: {installed_label}  matches pin: {matches_label} "
                f"({tool.state.value})"
            )
    else:
        lines.append("  (none pinned for this platform)")

    lines.extend(["", "Features:"])
    for item in report.capabilities.features():
        status_label = "available" if item.available else "unavailable"
        lines.append(f"  {item.feature.value:<6}  {status_label:<11}  {item.reason}")

    return "\n".join(lines)


def format_doctor_json(report: DoctorReport) -> str:
    """Render `report` as formatted JSON."""
    return json.dumps(report.to_dict(), indent=2)
