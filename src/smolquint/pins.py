# Copyright 2026 Steven Cutting
"""Shipped tool pin set and host platform detection (decisions 0011 and 0014)."""

import platform as _platform
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from smolquint.errors import UnsupportedPlatformError


class Platform(StrEnum):
    """Supported host platforms for shipped tool binaries."""

    LINUX_X86_64 = "linux-x86_64"
    DARWIN_ARM64 = "darwin-arm64"


_SYSTEM_MACHINE_TO_PLATFORM: Mapping[tuple[str, str], Platform] = MappingProxyType(
    {
        ("Linux", "x86_64"): Platform.LINUX_X86_64,
        ("Darwin", "arm64"): Platform.DARWIN_ARM64,
    }
)


def detect_platform(*, system: str | None = None, machine: str | None = None) -> Platform:
    """Detect the host platform or raise UnsupportedPlatformError if unsupported."""
    resolved_system = _platform.system() if system is None else system
    resolved_machine = _platform.machine() if machine is None else machine
    detected = _SYSTEM_MACHINE_TO_PLATFORM.get((resolved_system, resolved_machine))
    if detected is None:
        supported = ", ".join(p.value for p in Platform)
        msg = (
            f"Unsupported platform: {resolved_system}/{resolved_machine}. "
            f"Supported platforms: {supported}."
        )
        raise UnsupportedPlatformError(msg)
    return detected


@dataclass(frozen=True)
class ArtifactPin:
    """One pinned downloadable tool artifact with its exact HTTPS URL and SHA-256 digest."""

    name: str
    version: str
    platform: Platform | None
    url: str
    sha256: str
    filename: str
    entrypoint: str | None = None


QUINT_VERSION = "0.35.0"
JRE_VERSION = "jdk-21.0.13.1+2"
APALACHE_VERSION = "0.62.4"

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
        entrypoint="jdk-21.0.13.1+2-jre/bin/java",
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
        entrypoint="jdk-21.0.13.1+2-jre/Contents/Home/bin/java",
    ),
}

_SHIPPED_APALACHE_PIN: ArtifactPin = ArtifactPin(
    name="apalache",
    version=APALACHE_VERSION,
    platform=None,
    url=f"https://github.com/apalache-mc/apalache/releases/download/v{APALACHE_VERSION}/apalache.tgz",
    sha256="8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2",
    filename="apalache.tgz",
    entrypoint="apalache/bin/apalache-mc",
)


@dataclass(frozen=True)
class PinSet:
    """Single curated, tested set of pinned tool artifacts shipped by a smolquint release."""

    quint_version: str
    quint: Mapping[Platform, ArtifactPin]
    jre: Mapping[Platform, ArtifactPin]
    apalache: ArtifactPin

    @classmethod
    def create(
        cls,
        *,
        quint_version: str,
        quint: Mapping[Platform, ArtifactPin],
        jre: Mapping[Platform, ArtifactPin] | None = None,
        apalache: ArtifactPin | None = None,
    ) -> "PinSet":
        """Construct an immutable PinSet wrapping platform tables in MappingProxyType."""
        return cls(
            quint_version=quint_version,
            quint=MappingProxyType(dict(quint)),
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

    def jre_for(self, target_platform: Platform) -> ArtifactPin:
        """Return the pinned Temurin JRE archive descriptor for `target_platform`."""
        return self.jre[target_platform]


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
        ),
    },
    jre=_SHIPPED_JRE_PINS,
    apalache=_SHIPPED_APALACHE_PIN,
)
