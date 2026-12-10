# Copyright 2026 Steven Cutting
"""Tests for the single release-shipped pin set and platform detection."""

import re

import pytest

from smolquint.errors import UnsupportedPlatformError
from smolquint.pins import (
    SHIPPED_PINS,
    HostPlatform,
    Platform,
    detect_host_platform,
    detect_platform,
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EXPECTED_QUINT_VERSION = "0.35.0"
EXPECTED_LINUX_SHA256 = "97168714b661bda7383383f1104e1482d2fc5bda245ac8f49d292c17464c0b39"
EXPECTED_DARWIN_SHA256 = "1d4a83e1a13d6b13a35a8b51a952ab16419e372ee7c3507b69e869abd1b0d7aa"


def test_shipped_pins_cover_linux_x86_64_and_darwin_arm64() -> None:
    """The shipped pin set pins Quint version, HTTPS URL, and SHA-256 for both platforms."""
    assert SHIPPED_PINS.quint_version == EXPECTED_QUINT_VERSION
    assert set(SHIPPED_PINS.quint) == {Platform.LINUX_X86_64, Platform.DARWIN_ARM64}

    linux_pin = SHIPPED_PINS.quint_for(Platform.LINUX_X86_64)
    assert linux_pin.name == "quint"
    assert linux_pin.version == EXPECTED_QUINT_VERSION
    assert linux_pin.platform is Platform.LINUX_X86_64
    assert linux_pin.sha256 == EXPECTED_LINUX_SHA256
    assert SHA256_RE.fullmatch(linux_pin.sha256)
    assert linux_pin.url.startswith("https://github.com/quint-co/quint/releases/download/v0.35.0/")
    assert linux_pin.url.endswith("/quint-linux-amd64")

    darwin_pin = SHIPPED_PINS.quint_for(Platform.DARWIN_ARM64)
    assert darwin_pin.name == "quint"
    assert darwin_pin.version == EXPECTED_QUINT_VERSION
    assert darwin_pin.platform is Platform.DARWIN_ARM64
    assert darwin_pin.sha256 == EXPECTED_DARWIN_SHA256
    assert SHA256_RE.fullmatch(darwin_pin.sha256)
    assert darwin_pin.url.startswith(
        "https://github.com/quint-co/quint/releases/download/v0.35.0/"
    )
    assert darwin_pin.url.endswith("/quint-macos-arm64")

    assert SHIPPED_PINS.tools_for(Platform.LINUX_X86_64) == (linux_pin,)
    assert SHIPPED_PINS.tools_for(Platform.DARWIN_ARM64) == (darwin_pin,)


def test_shipped_pins_mapping_is_immutable() -> None:
    """The shipped pin table cannot be mutated at runtime."""
    with pytest.raises(TypeError):
        SHIPPED_PINS.quint[Platform.LINUX_X86_64] = SHIPPED_PINS.quint_for(  # type: ignore[index]
            Platform.DARWIN_ARM64
        )


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Linux", "x86_64", Platform.LINUX_X86_64),
        ("Darwin", "arm64", Platform.DARWIN_ARM64),
    ],
)
def test_detect_platform_supported(system: str, machine: str, expected: Platform) -> None:
    """Supported OS and CPU architecture pairs map to the corresponding Platform enum."""
    assert detect_platform(system=system, machine=machine) is expected
    host = detect_host_platform(system=system, machine=machine)
    assert host == HostPlatform(system=system, machine=machine, platform=expected)
    assert host.supported is True
    assert host.label == expected.value
    assert HostPlatform.from_platform(expected) == host


@pytest.mark.parametrize(
    ("system", "machine"),
    [
        ("Linux", "aarch64"),
        ("Darwin", "x86_64"),
        ("Windows", "AMD64"),
        ("FreeBSD", "amd64"),
    ],
)
def test_detect_platform_rejects_unsupported(system: str, machine: str) -> None:
    """Unsupported OS/architecture combinations raise UnsupportedPlatformError."""
    with pytest.raises(UnsupportedPlatformError, match=f"{system}/{machine}"):
        detect_platform(system=system, machine=machine)
    host = detect_host_platform(system=system, machine=machine)
    assert host == HostPlatform(system=system, machine=machine, platform=None)
    assert host.supported is False
    assert host.label == f"{system}/{machine}"
