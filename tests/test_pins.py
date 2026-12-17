# Copyright 2026 Steven Cutting
"""Tests for the single release-shipped pin set and platform detection."""

import re
from pathlib import Path

import pytest

from smolquint.errors import UnsupportedPlatformError
from smolquint.pins import (
    SHIPPED_PINS,
    ArtifactKind,
    HostPlatform,
    Platform,
    detect_host_platform,
    detect_platform,
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EXPECTED_QUINT_VERSION = "0.35.0"
EXPECTED_LINUX_SHA256 = "97168714b661bda7383383f1104e1482d2fc5bda245ac8f49d292c17464c0b39"
EXPECTED_DARWIN_SHA256 = "1d4a83e1a13d6b13a35a8b51a952ab16419e372ee7c3507b69e869abd1b0d7aa"
EXPECTED_EVALUATOR_VERSION = "v0.8.0"
EXPECTED_LINUX_EVAL_SHA256 = "774020b648a887f511d040fd564a8223c62a996b80f8dc50ea24d8630235be51"
EXPECTED_DARWIN_EVAL_SHA256 = "cc016a73031f8717f7c7b9f2a54eb21b15d58b2a1f1ee7f1750a225e00a76672"
EXPECTED_JRE_VERSION = "jdk-21.0.13.1+2"
EXPECTED_LINUX_JRE_SHA256 = "18f44fab9065217f3ba61d0eef8a7b5f3c3713aa7293001b0d4ac10ede3850f0"
EXPECTED_DARWIN_JRE_SHA256 = "848feb1906c7de79de4f8391636042193fbd46eff86e26299506c4656f62c260"
EXPECTED_APALACHE_VERSION = "0.62.4"
EXPECTED_APALACHE_SHA256 = "8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2"


def test_shipped_pins_cover_linux_x86_64_and_darwin_arm64() -> None:
    """The shipped pin set pins Quint and Rust evaluator URLs and SHA-256s for both platforms."""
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

    assert SHIPPED_PINS.evaluator_version == EXPECTED_EVALUATOR_VERSION
    assert set(SHIPPED_PINS.evaluator) == {Platform.LINUX_X86_64, Platform.DARWIN_ARM64}

    linux_eval = SHIPPED_PINS.evaluator_for(Platform.LINUX_X86_64)
    assert linux_eval.name == "rust-evaluator"
    assert linux_eval.version == EXPECTED_EVALUATOR_VERSION
    assert linux_eval.platform is Platform.LINUX_X86_64
    assert linux_eval.sha256 == EXPECTED_LINUX_EVAL_SHA256
    assert SHA256_RE.fullmatch(linux_eval.sha256)
    assert linux_eval.url == (
        "https://github.com/quint-co/quint/releases/download/"
        "evaluator/v0.8.0/quint_evaluator-x86_64-unknown-linux-gnu.tar.gz"
    )
    assert linux_eval.filename == "quint_evaluator-x86_64-unknown-linux-gnu.tar.gz"

    darwin_eval = SHIPPED_PINS.evaluator_for(Platform.DARWIN_ARM64)
    assert darwin_eval.name == "rust-evaluator"
    assert darwin_eval.version == EXPECTED_EVALUATOR_VERSION
    assert darwin_eval.platform is Platform.DARWIN_ARM64
    assert darwin_eval.sha256 == EXPECTED_DARWIN_EVAL_SHA256
    assert SHA256_RE.fullmatch(darwin_eval.sha256)
    assert darwin_eval.url == (
        "https://github.com/quint-co/quint/releases/download/"
        "evaluator/v0.8.0/quint_evaluator-aarch64-apple-darwin.tar.gz"
    )
    assert darwin_eval.filename == "quint_evaluator-aarch64-apple-darwin.tar.gz"


def test_shipped_pins_include_jre_and_apalache_in_tools_for() -> None:
    """The shipped pin set pins Temurin 21 JRE and Apalache archives for both platforms."""
    assert SHIPPED_PINS.jre_version == EXPECTED_JRE_VERSION
    assert set(SHIPPED_PINS.jre) == {Platform.LINUX_X86_64, Platform.DARWIN_ARM64}

    linux_jre = SHIPPED_PINS.jre_for(Platform.LINUX_X86_64)
    assert linux_jre.name == "jre"
    assert linux_jre.version == EXPECTED_JRE_VERSION
    assert linux_jre.platform is Platform.LINUX_X86_64
    assert linux_jre.kind is ArtifactKind.ARCHIVE
    assert linux_jre.sha256 == EXPECTED_LINUX_JRE_SHA256
    assert SHA256_RE.fullmatch(linux_jre.sha256)
    assert linux_jre.url.startswith(
        "https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/"
    )
    assert linux_jre.url.endswith("/OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz")
    assert linux_jre.required_executables == (Path("jdk-21.0.13.1+2-jre/bin/java"),)

    darwin_jre = SHIPPED_PINS.jre_for(Platform.DARWIN_ARM64)
    assert darwin_jre.name == "jre"
    assert darwin_jre.version == EXPECTED_JRE_VERSION
    assert darwin_jre.platform is Platform.DARWIN_ARM64
    assert darwin_jre.kind is ArtifactKind.ARCHIVE
    assert darwin_jre.sha256 == EXPECTED_DARWIN_JRE_SHA256
    assert SHA256_RE.fullmatch(darwin_jre.sha256)
    assert darwin_jre.url.startswith(
        "https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/"
    )
    assert darwin_jre.url.endswith("/OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz")
    assert darwin_jre.required_executables == (Path("jdk-21.0.13.1+2-jre/Contents/Home/bin/java"),)

    assert SHIPPED_PINS.apalache_version == EXPECTED_APALACHE_VERSION
    apalache = SHIPPED_PINS.apalache
    assert apalache.name == "apalache"
    assert apalache.version == EXPECTED_APALACHE_VERSION
    assert apalache.platform is None
    assert apalache.kind is ArtifactKind.ARCHIVE
    assert apalache.sha256 == EXPECTED_APALACHE_SHA256
    assert SHA256_RE.fullmatch(apalache.sha256)
    assert apalache.url == (
        "https://github.com/apalache-mc/apalache/releases/download/v0.62.4/apalache.tgz"
    )
    assert apalache.required_executables == (Path("apalache/bin/apalache-mc"),)

    assert SHIPPED_PINS.tools_for(Platform.LINUX_X86_64) == (
        SHIPPED_PINS.quint_for(Platform.LINUX_X86_64),
        SHIPPED_PINS.evaluator_for(Platform.LINUX_X86_64),
        linux_jre,
        apalache,
    )
    assert SHIPPED_PINS.tools_for(Platform.DARWIN_ARM64) == (
        SHIPPED_PINS.quint_for(Platform.DARWIN_ARM64),
        SHIPPED_PINS.evaluator_for(Platform.DARWIN_ARM64),
        darwin_jre,
        apalache,
    )


def test_shipped_pins_mapping_is_immutable() -> None:
    """The shipped pin tables cannot be mutated at runtime."""
    with pytest.raises(TypeError):
        SHIPPED_PINS.quint[Platform.LINUX_X86_64] = SHIPPED_PINS.quint_for(  # type: ignore[index]
            Platform.DARWIN_ARM64
        )
    with pytest.raises(TypeError):
        SHIPPED_PINS.evaluator[Platform.LINUX_X86_64] = SHIPPED_PINS.evaluator_for(  # type: ignore[index]
            Platform.DARWIN_ARM64
        )
    with pytest.raises(TypeError):
        SHIPPED_PINS.jre[Platform.LINUX_X86_64] = SHIPPED_PINS.jre_for(  # type: ignore[index]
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
