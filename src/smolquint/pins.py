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


@dataclass(frozen=True)
class PinSet:
    """Single curated, tested set of pinned tool artifacts shipped by a smolquint release."""

    quint_version: str
    quint: Mapping[Platform, ArtifactPin]
    evaluator_version: str
    evaluator: Mapping[Platform, ArtifactPin]

    @classmethod
    def create(
        cls,
        *,
        quint_version: str,
        quint: Mapping[Platform, ArtifactPin],
        evaluator_version: str,
        evaluator: Mapping[Platform, ArtifactPin],
    ) -> "PinSet":
        """Construct an immutable PinSet wrapping its platform tables in MappingProxyType."""
        return cls(
            quint_version=quint_version,
            quint=MappingProxyType(dict(quint)),
            evaluator_version=evaluator_version,
            evaluator=MappingProxyType(dict(evaluator)),
        )

    def quint_for(self, target_platform: Platform) -> ArtifactPin:
        """Return the pinned Quint binary descriptor for `target_platform`."""
        return self.quint[target_platform]

    def evaluator_for(self, target_platform: Platform) -> ArtifactPin:
        """Return the pinned Rust evaluator archive descriptor for `target_platform`."""
        return self.evaluator[target_platform]


QUINT_VERSION = "0.35.0"
EVALUATOR_VERSION = "v0.8.0"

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
    evaluator_version=EVALUATOR_VERSION,
    evaluator={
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
        ),
    },
)
