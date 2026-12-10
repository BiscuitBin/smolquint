# Copyright 2026 Steven Cutting
"""Shipped tool pin set and host platform detection (decisions 0011 and 0014)."""

import platform as _platform
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from smolquint.errors import UnsupportedPlatformError


class Platform(StrEnum):
    """Supported host platforms for shipped tool binaries."""

    LINUX_X86_64 = "linux-x86_64"
    DARWIN_ARM64 = "darwin-arm64"


class ArtifactKind(StrEnum):
    """Packaging format of a pinned tool artifact in the per-user cache."""

    BINARY = "binary"
    ARCHIVE = "archive"


_SYSTEM_MACHINE_TO_PLATFORM: Mapping[tuple[str, str], Platform] = MappingProxyType(
    {
        ("Linux", "x86_64"): Platform.LINUX_X86_64,
        ("Darwin", "arm64"): Platform.DARWIN_ARM64,
    }
)

_PLATFORM_TO_SYSTEM_MACHINE: Mapping[Platform, tuple[str, str]] = MappingProxyType(
    {
        Platform.LINUX_X86_64: ("Linux", "x86_64"),
        Platform.DARWIN_ARM64: ("Darwin", "arm64"),
    }
)


@dataclass(frozen=True)
class HostPlatform:
    """Detected host OS, CPU architecture, and supported Platform if shipped."""

    system: str
    machine: str
    platform: Platform | None

    @property
    def supported(self) -> bool:
        """Return True when the host matches a supported shipped platform."""
        return self.platform is not None

    @property
    def label(self) -> str:
        """Return the canonical platform id if supported, otherwise `<system>/<machine>`."""
        if self.platform is not None:
            return self.platform.value
        return f"{self.system}/{self.machine}"

    @classmethod
    def from_platform(cls, target_platform: Platform) -> "HostPlatform":
        """Build a HostPlatform corresponding to a known supported Platform."""
        system, machine = _PLATFORM_TO_SYSTEM_MACHINE[target_platform]
        return cls(system=system, machine=machine, platform=target_platform)


def detect_host_platform(*, system: str | None = None, machine: str | None = None) -> HostPlatform:
    """Detect host OS/architecture and resolve its supported Platform if available."""
    resolved_system = _platform.system() if system is None else system
    resolved_machine = _platform.machine() if machine is None else machine
    detected = _SYSTEM_MACHINE_TO_PLATFORM.get((resolved_system, resolved_machine))
    return HostPlatform(system=resolved_system, machine=resolved_machine, platform=detected)


def detect_platform(*, system: str | None = None, machine: str | None = None) -> Platform:
    """Detect the host platform or raise UnsupportedPlatformError if unsupported."""
    host = detect_host_platform(system=system, machine=machine)
    if host.platform is None:
        supported = ", ".join(p.value for p in Platform)
        msg = (
            f"Unsupported platform: {host.system}/{host.machine}. "
            f"Supported platforms: {supported}."
        )
        raise UnsupportedPlatformError(msg)
    return host.platform


@dataclass(frozen=True)
class ArtifactPin:
    """One pinned downloadable tool artifact with its exact HTTPS URL and SHA-256 digest."""

    name: str
    version: str
    platform: Platform | None
    url: str
    sha256: str
    filename: str
    kind: ArtifactKind = ArtifactKind.BINARY
    required_executables: tuple[Path, ...] = ()


QUINT_VERSION = "0.35.0"
EVALUATOR_VERSION = "v0.8.0"
JRE_VERSION = "jdk-21.0.13.1+2"
APALACHE_VERSION = "0.62.4"

_SHIPPED_EVALUATOR_PINS: dict[Platform, ArtifactPin] = {
    Platform.LINUX_X86_64: ArtifactPin(
        name="rust-evaluator",
        version=EVALUATOR_VERSION,
        platform=Platform.LINUX_X86_64,
        url=(
            f"https://github.com/quint-co/quint/releases/download/"
            f"evaluator/{EVALUATOR_VERSION}/quint_evaluator-x86_64-unknown-linux-gnu.tar.gz"
        ),
        sha256="774020b648a887f511d040fd564a8223c62a996b80f8dc50ea24d8630235be51",
        filename="quint_evaluator-x86_64-unknown-linux-gnu.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    ),
    Platform.DARWIN_ARM64: ArtifactPin(
        name="rust-evaluator",
        version=EVALUATOR_VERSION,
        platform=Platform.DARWIN_ARM64,
        url=(
            f"https://github.com/quint-co/quint/releases/download/"
            f"evaluator/{EVALUATOR_VERSION}/quint_evaluator-aarch64-apple-darwin.tar.gz"
        ),
        sha256="cc016a73031f8717f7c7b9f2a54eb21b15d58b2a1f1ee7f1750a225e00a76672",
        filename="quint_evaluator-aarch64-apple-darwin.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    ),
}

_SHIPPED_JRE_PINS: dict[Platform, ArtifactPin] = {
    Platform.LINUX_X86_64: ArtifactPin(
        name="jre",
        version=JRE_VERSION,
        platform=Platform.LINUX_X86_64,
        url=(
            "https://github.com/adoptium/temurin21-binaries/releases/download/"
            "jdk-21.0.13.1%2B2/OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz"
        ),
        sha256="18f44fab9065217f3ba61d0eef8a7b5f3c3713aa7293001b0d4ac10ede3850f0",
        filename="OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
    ),
    Platform.DARWIN_ARM64: ArtifactPin(
        name="jre",
        version=JRE_VERSION,
        platform=Platform.DARWIN_ARM64,
        url=(
            "https://github.com/adoptium/temurin21-binaries/releases/download/"
            "jdk-21.0.13.1%2B2/OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz"
        ),
        sha256="848feb1906c7de79de4f8391636042193fbd46eff86e26299506c4656f62c260",
        filename="OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("jdk-21.0.13.1+2-jre/Contents/Home/bin/java"),),
    ),
}

_SHIPPED_APALACHE_PIN: ArtifactPin = ArtifactPin(
    name="apalache",
    version=APALACHE_VERSION,
    platform=None,
    url=f"https://github.com/apalache-mc/apalache/releases/download/v{APALACHE_VERSION}/apalache.tgz",
    sha256="8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2",
    filename="apalache.tgz",
    kind=ArtifactKind.ARCHIVE,
    required_executables=(Path("apalache/bin/apalache-mc"),),
)


@dataclass(frozen=True)
class PinSet:
    """Single curated, tested set of pinned tool artifacts shipped by a smolquint release."""

    quint_version: str
    quint: Mapping[Platform, ArtifactPin]
    evaluator_version: str
    evaluator: Mapping[Platform, ArtifactPin]
    jre: Mapping[Platform, ArtifactPin]
    apalache: ArtifactPin

    @classmethod
    def create(  # noqa: PLR0913  Explicit keyword-only factory for all four tool families.
        cls,
        *,
        quint_version: str,
        quint: Mapping[Platform, ArtifactPin],
        evaluator_version: str = EVALUATOR_VERSION,
        evaluator: Mapping[Platform, ArtifactPin] | None = None,
        jre: Mapping[Platform, ArtifactPin] | None = None,
        apalache: ArtifactPin | None = None,
    ) -> "PinSet":
        """Construct an immutable PinSet wrapping its platform tables in MappingProxyType."""
        return cls(
            quint_version=quint_version,
            quint=MappingProxyType(dict(quint)),
            evaluator_version=evaluator_version,
            evaluator=MappingProxyType(
                dict(_SHIPPED_EVALUATOR_PINS if evaluator is None else evaluator)
            ),
            jre=MappingProxyType(dict(_SHIPPED_JRE_PINS if jre is None else jre)),
            apalache=_SHIPPED_APALACHE_PIN if apalache is None else apalache,
        )

    @property
    def jre_version(self) -> str:
        """Return the pinned JRE version from this pin set."""
        return next(iter(self.jre.values())).version

    @property
    def apalache_version(self) -> str:
        """Return the pinned Apalache version from this pin set."""
        return self.apalache.version

    def quint_for(self, target_platform: Platform) -> ArtifactPin:
        """Return the pinned Quint binary descriptor for `target_platform`."""
        return self.quint[target_platform]

    def evaluator_for(self, target_platform: Platform) -> ArtifactPin:
        """Return the pinned Rust evaluator archive descriptor for `target_platform`."""
        return self.evaluator[target_platform]

    def jre_for(self, target_platform: Platform) -> ArtifactPin:
        """Return the pinned Temurin JRE archive descriptor for `target_platform`."""
        return self.jre[target_platform]

    def tools_for(self, target_platform: Platform) -> tuple[ArtifactPin, ...]:
        """Return all pinned tool artifacts shipped for `target_platform`."""
        return (
            self.quint_for(target_platform),
            self.evaluator_for(target_platform),
            self.jre_for(target_platform),
            self.apalache,
        )


SHIPPED_PINS: PinSet = PinSet.create(
    quint_version=QUINT_VERSION,
    quint={
        Platform.LINUX_X86_64: ArtifactPin(
            name="quint",
            version=QUINT_VERSION,
            platform=Platform.LINUX_X86_64,
            url=(
                f"https://github.com/quint-co/quint/releases/download/"
                f"v{QUINT_VERSION}/quint-linux-amd64"
            ),
            sha256="97168714b661bda7383383f1104e1482d2fc5bda245ac8f49d292c17464c0b39",
            filename="quint-linux-amd64",
            kind=ArtifactKind.BINARY,
        ),
        Platform.DARWIN_ARM64: ArtifactPin(
            name="quint",
            version=QUINT_VERSION,
            platform=Platform.DARWIN_ARM64,
            url=(
                f"https://github.com/quint-co/quint/releases/download/"
                f"v{QUINT_VERSION}/quint-macos-arm64"
            ),
            sha256="1d4a83e1a13d6b13a35a8b51a952ab16419e372ee7c3507b69e869abd1b0d7aa",
            filename="quint-macos-arm64",
            kind=ArtifactKind.BINARY,
        ),
    },
    evaluator_version=EVALUATOR_VERSION,
    evaluator=_SHIPPED_EVALUATOR_PINS,
    jre=_SHIPPED_JRE_PINS,
    apalache=_SHIPPED_APALACHE_PIN,
)
