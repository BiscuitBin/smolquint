# Copyright 2026 Steven Cutting
"""Host virtualization probing and feature capability checks (decision 0018)."""

import math
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

import anyio

from smolquint.async_process import AsyncProcessRunner, AsyncProcessRunnerProtocol
from smolquint.errors import StudioUnavailableError, ToolExecutionError
from smolquint.pins import HostPlatform, Platform, detect_host_platform
from smolquint.process import ProcessRequest, ProcessResult

_SYSCTL_BINARY = "/usr/sbin/sysctl"
_SYSCTL_TIMEOUT_SECONDS = 5.0
_SYSCTL_ENV: dict[str, str] = {"PATH": "/usr/sbin:/usr/bin:/bin"}
_DEFAULT_KVM_PATH = Path("/dev/kvm")


async def _cancel_checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


@dataclass(frozen=True)
class VirtualizationStatus:
    """Outcome of probing whether hardware virtualization is available on the host."""

    available: bool
    detail: str


class VirtualizationProbe(Protocol):
    """Seam for probing whether host hardware virtualization is available."""

    async def probe(self, *, system: str) -> VirtualizationStatus:
        """Return virtualization availability and a human-readable detail for `system`."""


class SystemVirtualizationProbe:
    """Production virtualization probe using `sysctl` on macOS and `/dev/kvm` on Linux."""

    def __init__(  # noqa: PLR0913  Explicit seams for async runner, timeout, sysctl, and KVM hooks.
        self,
        *,
        process_runner: AsyncProcessRunnerProtocol | None = None,
        timeout_seconds: float = _SYSCTL_TIMEOUT_SECONDS,
        sysctl_bin: str = _SYSCTL_BINARY,
        kvm_path: Path = _DEFAULT_KVM_PATH,
        stat_fn: Callable[[Path], os.stat_result] = os.stat,
        access_fn: Callable[[Path, int], bool] = os.access,
    ) -> None:
        """Configure the async process runner seam, probe timeout, and Linux KVM hooks."""
        if (
            isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            msg = f"timeout_seconds must be a positive finite number, got {timeout_seconds!r}"
            raise ValueError(msg)
        self._process_runner: AsyncProcessRunnerProtocol = (
            AsyncProcessRunner() if process_runner is None else process_runner
        )
        self._timeout_seconds = timeout_seconds
        self._sysctl_bin = sysctl_bin
        self._kvm_path = kvm_path
        self._stat_fn = stat_fn
        self._access_fn = access_fn

    async def probe(self, *, system: str) -> VirtualizationStatus:
        """Detect hardware virtualization availability for `system`."""
        await _cancel_checkpoint()
        if system == "Darwin":
            return await self._probe_darwin()
        if system == "Linux":
            return self._probe_linux()
        return VirtualizationStatus(
            available=False,
            detail=f"Virtualization detection is not supported on {system}",
        )

    async def _probe_darwin(self) -> VirtualizationStatus:
        """Query `kern.hv_support` on macOS through the async runner under a cancel scope."""
        request = ProcessRequest(
            argv=(self._sysctl_bin, "-n", "kern.hv_support"),
            env=_SYSCTL_ENV,
        )
        result: ProcessResult | None = None
        try:
            with anyio.move_on_after(self._timeout_seconds) as probe_scope:
                result = await self._process_runner.run(request)
        except ToolExecutionError as exc:
            await _cancel_checkpoint()
            return VirtualizationStatus(
                available=False,
                detail=f"Unable to probe macOS virtualization ({exc})",
            )

        await _cancel_checkpoint()

        if probe_scope.cancelled_caught or result is None or result.timed_out:
            return VirtualizationStatus(
                available=False,
                detail="sysctl kern.hv_support timed out",
            )
        if result.returncode != 0:
            err = result.stderr.strip()
            suffix = f": {err}" if err else ""
            return VirtualizationStatus(
                available=False,
                detail=f"sysctl kern.hv_support failed (exit {result.returncode}){suffix}",
            )

        raw_value = result.stdout.strip()
        if raw_value == "1":
            return VirtualizationStatus(
                available=True,
                detail="Apple Hypervisor.framework available (kern.hv_support=1)",
            )
        if raw_value == "0":
            return VirtualizationStatus(
                available=False,
                detail="Apple Hypervisor.framework unavailable (kern.hv_support=0)",
            )
        return VirtualizationStatus(
            available=False,
            detail=f"Unexpected sysctl kern.hv_support output: {raw_value!r}",
        )

    def _probe_linux(self) -> VirtualizationStatus:
        """Check whether `/dev/kvm` exists as a character device accessible to the current user."""
        try:
            st = self._stat_fn(self._kvm_path)
        except FileNotFoundError:
            return VirtualizationStatus(
                available=False,
                detail=f"{self._kvm_path} not found",
            )
        except OSError as exc:
            return VirtualizationStatus(
                available=False,
                detail=f"Cannot inspect {self._kvm_path}: {exc}",
            )

        if not stat.S_ISCHR(st.st_mode):
            return VirtualizationStatus(
                available=False,
                detail=f"{self._kvm_path} is not a character device",
            )

        if self._access_fn(self._kvm_path, os.R_OK | os.W_OK):
            return VirtualizationStatus(
                available=True,
                detail=f"KVM available ({self._kvm_path} is accessible)",
            )
        return VirtualizationStatus(
            available=False,
            detail=f"{self._kvm_path} exists but is not readable/writable by the current user",
        )


class Feature(StrEnum):
    """High-level smolquint features evaluated for host compatibility."""

    CHECK = "check"
    VERIFY = "verify"
    STUDIO = "studio"


@dataclass(frozen=True)
class FeatureCapability:
    """Whether one smolquint feature can run on the host and why."""

    feature: Feature
    available: bool
    reason: str


@dataclass(frozen=True)
class HostCapabilities:
    """Aggregated host platform, virtualization, and feature capability report."""

    host: HostPlatform
    virtualization: VirtualizationStatus
    check: FeatureCapability
    verify: FeatureCapability
    studio: FeatureCapability

    def features(self) -> tuple[FeatureCapability, ...]:
        """Return all evaluated feature capabilities in display order."""
        return (self.check, self.verify, self.studio)


def _resolve_host(host: HostPlatform | Platform | None) -> HostPlatform:
    if host is None:
        return detect_host_platform()
    if isinstance(host, Platform):
        return HostPlatform.from_platform(host)
    return host


def _evaluate_cli_feature(feature: Feature, host: HostPlatform) -> FeatureCapability:
    if host.platform is not None:
        return FeatureCapability(
            feature=feature,
            available=True,
            reason=(
                f"Supported on {host.platform.value}; runs directly on the host "
                "without virtualization."
            ),
        )
    supported = ", ".join(p.value for p in Platform)
    return FeatureCapability(
        feature=feature,
        available=False,
        reason=(
            f"Unsupported platform: {host.system}/{host.machine}. "
            f"Supported platforms: {supported}."
        ),
    )


def _evaluate_studio_feature(
    host: HostPlatform,
    virtualization: VirtualizationStatus,
) -> FeatureCapability:
    if host.platform is not Platform.DARWIN_ARM64:
        return FeatureCapability(
            feature=Feature.STUDIO,
            available=False,
            reason=(
                "Quint Studio requires macOS arm64 (darwin-arm64); "
                f"current platform is {host.label}."
            ),
        )
    if not virtualization.available:
        return FeatureCapability(
            feature=Feature.STUDIO,
            available=False,
            reason=(
                "Quint Studio requires hardware virtualization on macOS arm64, "
                f"but virtualization is unavailable ({virtualization.detail})."
            ),
        )
    return FeatureCapability(
        feature=Feature.STUDIO,
        available=True,
        reason=f"Supported on {host.platform.value} with hardware virtualization.",
    )


async def assess_capabilities(
    *,
    host: HostPlatform | Platform | None = None,
    virtualization_probe: VirtualizationProbe | None = None,
) -> HostCapabilities:
    """Assess host platform, virtualization, and check/verify/studio feature availability."""
    resolved_host = _resolve_host(host)
    probe: VirtualizationProbe = (
        SystemVirtualizationProbe() if virtualization_probe is None else virtualization_probe
    )
    virtualization = await probe.probe(system=resolved_host.system)
    return HostCapabilities(
        host=resolved_host,
        virtualization=virtualization,
        check=_evaluate_cli_feature(Feature.CHECK, resolved_host),
        verify=_evaluate_cli_feature(Feature.VERIFY, resolved_host),
        studio=_evaluate_studio_feature(resolved_host, virtualization),
    )


async def check_studio_capability(
    *,
    host: HostPlatform | Platform | None = None,
    virtualization_probe: VirtualizationProbe | None = None,
) -> FeatureCapability:
    """Return whether Quint Studio can run on this host, with a clear reason if not."""
    return (await assess_capabilities(host=host, virtualization_probe=virtualization_probe)).studio


async def require_studio_capability(
    *,
    host: HostPlatform | Platform | None = None,
    virtualization_probe: VirtualizationProbe | None = None,
) -> FeatureCapability:
    """Verify Quint Studio can run here or raise StudioUnavailableError with a clear message."""
    capability = await check_studio_capability(
        host=host,
        virtualization_probe=virtualization_probe,
    )
    if not capability.available:
        raise StudioUnavailableError(capability.reason)
    return capability
