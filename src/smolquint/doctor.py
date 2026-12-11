# Copyright 2026 Steven Cutting
"""Read-only `smolquint doctor` diagnostics and report formatting (decision 0018)."""

import functools
import json
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import anyio

import smolquint
from smolquint.async_process import AsyncProcessRunner, AsyncProcessRunnerProtocol
from smolquint.cache import ToolCache, resolve_cache_dir
from smolquint.capabilities import (
    HostCapabilities,
    SystemVirtualizationProbe,
    VirtualizationProbe,
    assess_capabilities,
)
from smolquint.download import UrllibDownloader
from smolquint.errors import SmolquintError
from smolquint.pins import SHIPPED_PINS, ArtifactPin, HostPlatform, PinSet, detect_host_platform

DOCTOR_SCHEMA_VERSION = 1


async def _cancel_checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


class ToolState(StrEnum):
    """Reported diagnostic state of a pinned tool in `smolquint doctor`."""

    MISSING = "missing"
    VALID = "valid"
    CORRUPT = "corrupt"
    ERROR = "error"


@dataclass(frozen=True)
class DoctorRuntime:
    """Injected host, cache, virtualization probe, pin set, and async runner seams."""

    host: HostPlatform
    cache_dir: Path | None
    virtualization_probe: VirtualizationProbe
    pins: PinSet = SHIPPED_PINS
    cache_error: str | None = None
    async_process_runner: AsyncProcessRunnerProtocol = field(default_factory=AsyncProcessRunner)


def default_doctor_runtime() -> DoctorRuntime:
    """Build the production runtime for `smolquint doctor` without crashing on cache errors."""
    host = detect_host_platform()
    cache_dir: Path | None
    cache_error: str | None
    try:
        cache_dir = resolve_cache_dir(system=host.system)
        cache_error = None
    except (OSError, RuntimeError, SmolquintError) as exc:
        cache_dir = None
        cache_error = f"Failed to resolve tool cache directory: {exc}"

    runner = AsyncProcessRunner()
    return DoctorRuntime(
        host=host,
        cache_dir=cache_dir,
        virtualization_probe=SystemVirtualizationProbe(process_runner=runner),
        pins=SHIPPED_PINS,
        cache_error=cache_error,
        async_process_runner=runner,
    )


@dataclass(frozen=True)
class ToolReport:
    """Installation and pin-verification status of one pinned tool in the per-user cache."""

    name: str
    pinned_version: str
    pinned_sha256: str
    path: Path | None
    state: ToolState
    reason: str | None = None
    error: str | None = None

    @property
    def installed(self) -> bool:
        """Return True when a cache entry exists at the pinned tool path."""
        return self.state in {ToolState.VALID, ToolState.CORRUPT}

    @property
    def matches_pin(self) -> bool:
        """Return True only when the installed copy passes cache pin verification."""
        return self.state is ToolState.VALID

    def to_dict(self) -> dict[str, object]:
        """Serialize this tool report to a JSON-compatible dictionary."""
        return {
            "name": self.name,
            "pinned_version": self.pinned_version,
            "pinned_sha256": self.pinned_sha256,
            "path": str(self.path) if self.path is not None else None,
            "installed": self.installed,
            "matches_pin": self.matches_pin,
            "state": self.state.value,
            "reason": self.reason,
            "error": self.error,
        }


@dataclass(frozen=True)
class DoctorReport:
    """Complete read-only diagnostic report emitted by `smolquint doctor`."""

    smolquint_version: str
    cache_dir: Path | None
    cache_error: str | None
    capabilities: HostCapabilities
    tools: tuple[ToolReport, ...]

    @property
    def has_errors(self) -> bool:
        """Return True when any pinned tool could not be inspected due to a cache error."""
        return any(tool.state is ToolState.ERROR for tool in self.tools)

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
            "cache_dir": str(self.cache_dir) if self.cache_dir is not None else None,
            "cache_error": self.cache_error,
            "tools": [tool.to_dict() for tool in self.tools],
            "features": {
                item.feature.value: {
                    "available": item.available,
                    "reason": item.reason,
                }
                for item in self.capabilities.features()
            },
        }


def _open_cache_best_effort(runtime: DoctorRuntime) -> tuple[ToolCache | None, str | None]:
    """Construct a ToolCache if possible, returning `(None, reason)` on cache-dir errors."""
    if runtime.cache_error is not None:
        return None, runtime.cache_error
    if runtime.cache_dir is None:
        return None, "Tool cache directory is unavailable."
    try:
        return ToolCache(cache_dir=runtime.cache_dir, downloader=UrllibDownloader()), None
    except (OSError, RuntimeError, SmolquintError) as exc:
        return None, f"Failed to resolve tool cache directory: {exc}"


async def _inspect_pin(
    cache: ToolCache | None,
    cache_error: str | None,
    pin: ArtifactPin,
    *,
    limiter: anyio.CapacityLimiter,
) -> ToolReport:
    """Inspect one pinned tool through `ToolCache.inspect(pin)` on a limited worker thread."""
    if cache is None:
        return ToolReport(
            name=pin.name,
            pinned_version=pin.version,
            pinned_sha256=pin.sha256,
            path=None,
            state=ToolState.ERROR,
            error=cache_error,
        )

    tool_path = cache.artifact_path(pin)
    try:
        inspection = await anyio.to_thread.run_sync(
            functools.partial(cache.inspect, pin),
            limiter=limiter,
        )
    except (OSError, SmolquintError) as exc:
        await _cancel_checkpoint()
        return ToolReport(
            name=pin.name,
            pinned_version=pin.version,
            pinned_sha256=pin.sha256,
            path=tool_path,
            state=ToolState.ERROR,
            error=f"Failed to inspect cached tool: {exc}",
        )

    await _cancel_checkpoint()
    return ToolReport(
        name=pin.name,
        pinned_version=pin.version,
        pinned_sha256=pin.sha256,
        path=tool_path,
        state=ToolState(inspection.state.value),
        reason=inspection.reason,
        error=None,
    )


async def run_doctor(runtime: DoctorRuntime) -> DoctorReport:
    """Inspect host capabilities and cached pinned tools without downloading or mutating files."""
    capabilities = await assess_capabilities(
        host=runtime.host,
        virtualization_probe=runtime.virtualization_probe,
    )
    cache, cache_error = _open_cache_best_effort(runtime)

    tools: tuple[ToolReport, ...]
    if runtime.host.platform is not None:
        limiter = runtime.async_process_runner.thread_limiter()
        tools = tuple(
            [
                await _inspect_pin(cache, cache_error, pin, limiter=limiter)
                for pin in runtime.pins.tools_for(runtime.host.platform)
            ]
        )
    else:
        tools = ()

    return DoctorReport(
        smolquint_version=smolquint.__version__,
        cache_dir=cache.cache_dir if cache is not None else None,
        cache_error=cache_error,
        capabilities=capabilities,
        tools=tools,
    )


def _format_tool_detail(tool: ToolReport) -> str:
    """Format the parenthesized state/reason/error detail for a tool row in human output."""
    if tool.error is not None:
        return f"error: {tool.error}"
    if tool.reason is not None:
        return f"{tool.state.value}: {tool.reason}"
    return tool.state.value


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
    cache_line = (
        str(report.cache_dir)
        if report.cache_dir is not None
        else f"unavailable ({report.cache_error})"
    )

    lines = [
        f"smolquint {report.smolquint_version}",
        f"Platform: {platform_line}",
        f"Virtualization: {virt_label} ({virt.detail})",
        f"Cache: {cache_line}",
        "",
        "Tools:",
    ]

    if report.tools:
        for tool in report.tools:
            installed_label = "yes" if tool.installed else "no"
            matches_label = "yes" if tool.matches_pin else "no"
            detail = _format_tool_detail(tool)
            lines.append(
                f"  {tool.name}  pinned {tool.pinned_version}  "
                f"installed: {installed_label}  matches pin: {matches_label} ({detail})"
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
