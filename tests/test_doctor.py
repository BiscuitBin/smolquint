# Copyright 2026 Steven Cutting
"""Offline tests for `smolquint doctor`, virtualization probing, and Studio capability checks."""

import gzip
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import sys
import tarfile
from pathlib import Path

import anyio
import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint
import smolquint.cli as cli_module
from process_helpers import STUBBORN_GROUP, assert_all_gone, python_tool, wait_for_file
from smolquint.cache import CacheInspection, CacheState, ToolCache
from smolquint.capabilities import (
    Feature,
    SystemVirtualizationProbe,
    VirtualizationStatus,
    assess_capabilities,
    check_studio_capability,
    require_studio_capability,
)
from smolquint.command import CommandCancelledError
from smolquint.doctor import DoctorRuntime, ToolState, run_doctor
from smolquint.errors import SmolquintError, StudioUnavailableError, ToolExecutionError
from smolquint.fakes import FakeDownloader, FakeProcessRunner, FakeVirtualizationProbe
from smolquint.pins import ArtifactKind, ArtifactPin, HostPlatform, PinSet, Platform
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
FAKE_QUINT_SHA256 = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
NON_EXEC_FILE_MODE = 0o644
EXPECTED_PINNED_TOOL_COUNT = 4
REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_tar_gz(
    files: dict[str, tuple[bytes, int]],
    *,
    symlinks: dict[str, str] | None = None,
) -> bytes:
    """Create a `.tar.gz` archive containing regular files and optional relative symlinks."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for rel, (content, mode) in files.items():
            info = tarfile.TarInfo(name=rel)
            info.type = tarfile.REGTYPE
            info.size = len(content)
            info.mode = mode
            tf.addfile(info, io.BytesIO(content))
        for rel, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name=rel)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


FAKE_LINUX_JRE_TAR = _build_tar_gz(
    {
        "jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755),
        "jdk-21.0.13.1+2-jre/legal/java.base/LICENSE": (b"GPLv2+CE\n", 0o644),
    },
    symlinks={
        "jdk-21.0.13.1+2-jre/legal/java.compiler/LICENSE": "../java.base/LICENSE",
    },
)
FAKE_LINUX_JRE_SHA256 = hashlib.sha256(FAKE_LINUX_JRE_TAR).hexdigest()

FAKE_DARWIN_JRE_TAR = _build_tar_gz(
    {
        "jdk-21.0.13.1+2-jre/Contents/Home/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755),
        "jdk-21.0.13.1+2-jre/Contents/Home/release": (b'JAVA_VERSION="21.0.13.1"\n', 0o644),
    }
)
FAKE_DARWIN_JRE_SHA256 = hashlib.sha256(FAKE_DARWIN_JRE_TAR).hexdigest()

FAKE_APALACHE_TAR = _build_tar_gz(
    {
        "apalache/bin/apalache-mc": (b"#!/bin/sh\nexit 0\n", 0o755),
        "apalache/lib/apalache.jar": (b"fake-apalache-jar-bytes", 0o644),
    }
)
FAKE_APALACHE_SHA256 = hashlib.sha256(FAKE_APALACHE_TAR).hexdigest()


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


def _test_pin_set() -> PinSet:
    linux_pin = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/v0.35.0/quint-linux-amd64",
        sha256=FAKE_QUINT_SHA256,
        filename="quint-linux-amd64",
    )
    darwin_pin = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/v0.35.0/quint-macos-arm64",
        sha256=FAKE_QUINT_SHA256,
        filename="quint-macos-arm64",
    )
    eval_linux = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-linux.tar.gz",
        sha256=FAKE_QUINT_SHA256,
        filename="quint_evaluator-linux.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    eval_darwin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-darwin.tar.gz",
        sha256=FAKE_QUINT_SHA256,
        filename="quint_evaluator-darwin.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    jre_linux = ArtifactPin(
        name="jre",
        version="jdk-21.0.13.1+2",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/jre/jdk-21.0.13.1+2/jre-linux.tar.gz",
        sha256=FAKE_LINUX_JRE_SHA256,
        filename="jre-linux.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
    )
    jre_darwin = ArtifactPin(
        name="jre",
        version="jdk-21.0.13.1+2",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/jre/jdk-21.0.13.1+2/jre-darwin.tar.gz",
        sha256=FAKE_DARWIN_JRE_SHA256,
        filename="jre-darwin.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("jdk-21.0.13.1+2-jre/Contents/Home/bin/java"),),
    )
    apalache = ArtifactPin(
        name="apalache",
        version="0.62.4",
        platform=None,
        url="https://example.invalid/apalache/0.62.4/apalache.tgz",
        sha256=FAKE_APALACHE_SHA256,
        filename="apalache.tgz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("apalache/bin/apalache-mc"),),
    )
    return PinSet.create(
        quint_version="0.35.0",
        quint={Platform.LINUX_X86_64: linux_pin, Platform.DARWIN_ARM64: darwin_pin},
        evaluator_version="v0.8.0",
        evaluator={Platform.LINUX_X86_64: eval_linux, Platform.DARWIN_ARM64: eval_darwin},
        jre={Platform.LINUX_X86_64: jre_linux, Platform.DARWIN_ARM64: jre_darwin},
        apalache=apalache,
    )


def _make_doctor_runtime(
    tmp_path: Path,
    *,
    host: HostPlatform,
    virt_available: bool,
    virt_detail: str | None = None,
) -> tuple[DoctorRuntime, FakeVirtualizationProbe]:
    probe = FakeVirtualizationProbe(available=virt_available, detail=virt_detail)
    runtime = DoctorRuntime(
        host=host,
        cache_dir=tmp_path / "user-cache",
        virtualization_probe=probe,
        pins=_test_pin_set(),
    )
    return runtime, probe


def _install_fake_quint(cache_dir: Path, pins: PinSet, platform: Platform) -> Path:
    pin = pins.quint_for(platform)
    cache = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    target = cache.binary_path(pin)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(FAKE_QUINT_BYTES)
    target.chmod(0o755)
    return target


def _install_fake_archive(cache_dir: Path, pin: ArtifactPin, archive_bytes: bytes) -> Path:
    import smolquint.cache as cache_module  # noqa: PLC0415  Seed extracted archive synchronously.

    cache = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    target = cache.archive_dir(pin)
    target.mkdir(parents=True, exist_ok=True)
    archive_file = cache_dir / f".seed-{pin.name}-{pin.sha256[:8]}.tar.gz"
    archive_file.write_bytes(archive_bytes)
    try:
        cache_module._extract_archive_safely(  # noqa: SLF001  Sync archive seed for CLI tests.
            archive_file,
            target,
            pin=pin,
            required_executables=pin.required_executables,
        )
    finally:
        archive_file.unlink(missing_ok=True)
    return target


# ---------------------------------------------------------------------------
# Virtualization probe seam & production probe tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_fake_virtualization_probe_records_calls_and_returns_scripted_status() -> None:
    """FakeVirtualizationProbe records every probed system and returns the scripted status."""
    probe_on = FakeVirtualizationProbe(available=True)
    status_on = await probe_on.probe(system="Darwin")
    assert status_on.available is True
    assert status_on.detail
    assert probe_on.calls == ["Darwin"]

    probe_off = FakeVirtualizationProbe(available=False, detail="nested VM disabled")
    status_off = await probe_off.probe(system="Linux")
    assert status_off == VirtualizationStatus(available=False, detail="nested VM disabled")
    assert probe_off.calls == ["Linux"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("result", "expected_available", "detail_fragment"),
    [
        (ProcessResult(returncode=0, stdout="1\n", stderr=""), True, "kern.hv_support=1"),
        (ProcessResult(returncode=0, stdout="0\n", stderr=""), False, "kern.hv_support=0"),
        (ProcessResult(returncode=0, stdout="unexpected\n", stderr=""), False, "unexpected"),
        (ProcessResult(returncode=1, stdout="", stderr="unknown oid"), False, "unknown oid"),
        (ProcessResult(returncode=1, stdout="", stderr=""), False, "exit 1"),
        (ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True), False, "timed out"),
    ],
)
async def test_system_virtualization_probe_darwin_uses_process_runner_seam(
    result: ProcessResult,
    *,
    expected_available: bool,
    detail_fragment: str,
) -> None:
    """On macOS, the probe queries `sysctl -n kern.hv_support` via AnyioProcessRunner."""
    runner = FakeProcessRunner(lambda _req: result)
    probe = SystemVirtualizationProbe(process_runner=runner)

    status = await probe.probe(system="Darwin")

    assert status.available is expected_available
    assert detail_fragment in status.detail
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call.argv == ("/usr/sbin/sysctl", "-n", "kern.hv_support")
    assert call.env is not None
    assert "PATH" in call.env
    assert call.timeout_seconds is not None


@pytest.mark.anyio
async def test_system_virtualization_probe_darwin_handles_launch_error() -> None:
    """If `sysctl` cannot be started on macOS, the probe reports unavailable with the cause."""

    def fail_launch(_request: ProcessRequest) -> ProcessResult:
        msg = "Failed to start /usr/sbin/sysctl: No such file"
        raise ToolExecutionError(msg)

    probe = SystemVirtualizationProbe(process_runner=FakeProcessRunner(fail_launch))

    status = await probe.probe(system="Darwin")

    assert status.available is False
    assert "No such file" in status.detail


@pytest.mark.anyio
async def test_signal_during_a_hanging_probe_stops_it_and_prints_no_report(
    tmp_path: Path,
) -> None:
    """Interrupting `doctor` while `sysctl` hangs kills the probe's whole process group."""
    ready = tmp_path / "pids"
    sysctl = tmp_path / "sysctl"
    sysctl.write_bytes(python_tool(STUBBORN_GROUP, ready=ready))
    sysctl.chmod(0o755)
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.DARWIN_ARM64),
        cache_dir=tmp_path / "cache",
        virtualization_probe=SystemVirtualizationProbe(
            process_runner=AnyioProcessRunner(terminate_grace_seconds=0.1),
            sysctl_bin=str(sysctl),
        ),
        pins=_test_pin_set(),
    )

    async def _signal_when_ready() -> None:
        await wait_for_file(ready)
        os.kill(os.getpid(), signal.SIGINT)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_signal_when_ready)
        with pytest.raises(CommandCancelledError, match=r"^Doctor interrupted by SIGINT\.$"):
            await cli_module.run_command_async(
                lambda _ctx: run_doctor(runtime), command_label="Doctor"
            )
    await assert_all_gone(ready)


@pytest.mark.anyio
async def test_system_virtualization_probe_linux_kvm_states() -> None:
    """On Linux, SystemVirtualizationProbe checks `/dev/kvm` existence, device type, and access."""
    chr_stat = os.stat_result((stat.S_IFCHR | 0o660, 0, 0, 1, 0, 0, 0, 0, 0, 0))
    reg_stat = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    # Character device + RW accessible -> available.
    kvm_ok = SystemVirtualizationProbe(
        stat_fn=lambda _p: chr_stat,
        access_fn=lambda _p, _m: True,
    )
    ok_status = await kvm_ok.probe(system="Linux")
    assert ok_status.available is True
    assert "/dev/kvm" in ok_status.detail

    # Character device but not RW accessible -> unavailable.
    kvm_denied = SystemVirtualizationProbe(
        stat_fn=lambda _p: chr_stat,
        access_fn=lambda _p, _m: False,
    )
    denied_status = await kvm_denied.probe(system="Linux")
    assert denied_status.available is False
    assert "/dev/kvm" in denied_status.detail
    assert "readable/writable" in denied_status.detail

    # Missing /dev/kvm -> unavailable.
    def raise_missing(_p: Path) -> os.stat_result:
        missing_path = "/dev/kvm"
        raise FileNotFoundError(missing_path)

    kvm_missing = SystemVirtualizationProbe(stat_fn=raise_missing)
    missing_status = await kvm_missing.probe(system="Linux")
    assert missing_status.available is False
    assert "not found" in missing_status.detail

    # Non-character device -> unavailable.
    kvm_not_chr = SystemVirtualizationProbe(stat_fn=lambda _p: reg_stat)
    not_chr_status = await kvm_not_chr.probe(system="Linux")
    assert not_chr_status.available is False
    assert "character device" in not_chr_status.detail

    # OSError during stat -> unavailable.
    def raise_perm(_p: Path) -> os.stat_result:
        reason = "denied"
        raise PermissionError(reason)

    kvm_err = SystemVirtualizationProbe(stat_fn=raise_perm)
    err_status = await kvm_err.probe(system="Linux")
    assert err_status.available is False
    assert "denied" in err_status.detail


@pytest.mark.anyio
async def test_system_virtualization_probe_unsupported_os() -> None:
    """Non-Linux/non-Darwin operating systems report virtualization unavailable cleanly."""
    probe = SystemVirtualizationProbe(process_runner=FakeProcessRunner())
    status = await probe.probe(system="Windows")
    assert status.available is False
    assert "Windows" in status.detail


# ---------------------------------------------------------------------------
# Reusable capability check and Studio refusal helper
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_capabilities_macos_arm64_with_virtualization_allows_all_features() -> None:
    """MacOS arm64 with virtualization enables check, verify, and Studio."""
    host = HostPlatform.from_platform(Platform.DARWIN_ARM64)
    probe = FakeVirtualizationProbe(
        available=True,
        detail="Apple Hypervisor.framework available (kern.hv_support=1)",
    )

    caps = await assess_capabilities(host=host, virtualization_probe=probe)

    assert caps.host == host
    assert caps.virtualization.available is True
    assert caps.check.available is True
    assert caps.verify.available is True
    assert caps.studio.available is True
    assert [f.feature for f in caps.features()] == [Feature.CHECK, Feature.VERIFY, Feature.STUDIO]

    studio_cap = await check_studio_capability(
        host=Platform.DARWIN_ARM64,
        virtualization_probe=probe,
    )
    assert studio_cap.available is True

    required = await require_studio_capability(
        host=Platform.DARWIN_ARM64,
        virtualization_probe=probe,
    )
    assert required.available is True


@pytest.mark.anyio
async def test_capabilities_macos_arm64_without_virtualization_refuses_studio_but_allows_cli() -> (
    None
):
    """MacOS arm64 without virtualization keeps check and verify available but refuses Studio."""
    host = HostPlatform.from_platform(Platform.DARWIN_ARM64)
    probe = FakeVirtualizationProbe(
        available=False,
        detail="Apple Hypervisor.framework unavailable (kern.hv_support=0)",
    )

    caps = await assess_capabilities(host=host, virtualization_probe=probe)

    assert caps.virtualization.available is False
    assert caps.check.available is True
    assert caps.verify.available is True
    assert caps.studio.available is False
    assert "virtualization" in caps.studio.reason.lower()
    assert "kern.hv_support=0" in caps.studio.reason

    with pytest.raises(StudioUnavailableError, match="virtualization") as exc_info:
        await require_studio_capability(host=host, virtualization_probe=probe)
    assert isinstance(exc_info.value, SmolquintError)


@pytest.mark.anyio
@pytest.mark.parametrize("virt_available", [False, True])
async def test_capabilities_linux_allows_check_and_verify_and_refuses_studio(
    *,
    virt_available: bool,
) -> None:
    """Linux x86_64 supports check and verify directly and always refuses Studio."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    probe = FakeVirtualizationProbe(available=virt_available)

    caps = await assess_capabilities(host=host, virtualization_probe=probe)

    assert caps.virtualization.available is virt_available
    assert caps.check.available is True
    assert caps.verify.available is True
    assert caps.studio.available is False
    assert "macOS arm64" in caps.studio.reason
    assert "linux-x86_64" in caps.studio.reason

    with pytest.raises(StudioUnavailableError, match="macOS arm64"):
        await require_studio_capability(host=Platform.LINUX_X86_64, virtualization_probe=probe)


@pytest.mark.anyio
async def test_capabilities_unsupported_platform_refuses_all_features() -> None:
    """An unsupported host platform marks check, verify, and Studio unavailable."""
    host = HostPlatform(system="Darwin", machine="x86_64", platform=None)
    probe = FakeVirtualizationProbe(available=True)

    caps = await assess_capabilities(host=host, virtualization_probe=probe)

    assert caps.host.supported is False
    assert caps.check.available is False
    assert "Darwin/x86_64" in caps.check.reason
    assert caps.verify.available is False
    assert "Darwin/x86_64" in caps.verify.reason
    assert caps.studio.available is False
    assert "macOS arm64" in caps.studio.reason

    with pytest.raises(StudioUnavailableError, match="Darwin/x86_64"):
        await require_studio_capability(host=host, virtualization_probe=probe)


@pytest.mark.anyio
async def test_assess_capabilities_defaults_to_live_host_detection() -> None:
    """Calling `assess_capabilities()` with no arguments works offline on the current host."""
    caps = await assess_capabilities()
    assert caps.host.system
    assert caps.host.machine
    assert isinstance(caps.virtualization.available, bool)


# ---------------------------------------------------------------------------
# `run_doctor` and CLI `smolquint doctor` (human + --json)
# ---------------------------------------------------------------------------


def _assert_doctor_json_v1_shape(payload: dict[str, object]) -> None:
    """Assert the full pinned wire contract of `smolquint doctor --json` schema v1."""
    assert set(payload) == {
        "schema_version",
        "smolquint_version",
        "platform",
        "virtualization",
        "cache_dir",
        "cache_error",
        "tools",
        "features",
    }
    assert payload["schema_version"] == 1
    assert payload["smolquint_version"] == smolquint.__version__

    platform_obj = payload["platform"]
    assert isinstance(platform_obj, dict)
    assert set(platform_obj) == {"id", "system", "machine", "supported"}

    virt_obj = payload["virtualization"]
    assert isinstance(virt_obj, dict)
    assert set(virt_obj) == {"available", "detail"}
    assert isinstance(virt_obj["available"], bool)
    assert isinstance(virt_obj["detail"], str)

    assert payload["cache_dir"] is None or isinstance(payload["cache_dir"], str)
    assert payload["cache_error"] is None or isinstance(payload["cache_error"], str)

    tools = payload["tools"]
    assert isinstance(tools, list)
    for item in tools:
        assert isinstance(item, dict)
        assert set(item) == {
            "name",
            "pinned_version",
            "pinned_sha256",
            "path",
            "installed",
            "matches_pin",
            "state",
            "reason",
            "error",
        }
        assert item["state"] in {"missing", "valid", "corrupt", "error"}
        assert isinstance(item["installed"], bool)
        assert isinstance(item["matches_pin"], bool)
        assert item["reason"] is None or isinstance(item["reason"], str)

    features = payload["features"]
    assert isinstance(features, dict)
    assert set(features) == {"check", "verify", "studio"}
    for key in ("check", "verify", "studio"):
        entry = features[key]
        assert isinstance(entry, dict)
        assert set(entry) == {"available", "reason"}
        assert isinstance(entry["available"], bool)
        assert isinstance(entry["reason"], str)


def test_cli_help_lists_doctor_and_json_option() -> None:
    """`smolquint --help` documents `doctor` and `smolquint doctor --help` documents `--json`."""
    top_help = _cli_runner().invoke(cli_module.app, ["--help"], prog_name="smolquint")
    assert top_help.exit_code == 0, top_help.output
    assert "doctor" in top_help.stdout

    doctor_help = _cli_runner().invoke(cli_module.app, ["doctor", "--help"], prog_name="smolquint")
    assert doctor_help.exit_code == 0, doctor_help.output
    assert "--json" in doctor_help.stdout


def test_doctor_macos_arm64_with_virtualization_and_installed_valid_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MacOS arm64 + virtualization + valid cached Quint reports all features and matching pin."""
    empty_cwd = tmp_path / "empty-dir"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    host = HostPlatform.from_platform(Platform.DARWIN_ARM64)
    runtime, probe = _make_doctor_runtime(
        tmp_path,
        host=host,
        virt_available=True,
        virt_detail="Apple Hypervisor.framework available (kern.hv_support=1)",
    )
    assert runtime.cache_dir is not None
    installed_path = _install_fake_quint(runtime.cache_dir, runtime.pins, Platform.DARWIN_ARM64)
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 0, human.output
    assert human.stderr == ""
    assert "darwin-arm64" in human.stdout
    assert "Virtualization: available" in human.stdout
    assert "kern.hv_support=1" in human.stdout
    assert "quint" in human.stdout
    assert "0.35.0" in human.stdout
    assert "installed: yes" in human.stdout
    assert "matches pin: yes" in human.stdout
    assert "check" in human.stdout
    assert "verify" in human.stdout
    assert "studio" in human.stdout
    assert "unavailable" not in human.stdout.lower()

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 0, machine.output
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload == {
        "schema_version": 1,
        "smolquint_version": smolquint.__version__,
        "platform": {
            "id": "darwin-arm64",
            "system": "Darwin",
            "machine": "arm64",
            "supported": True,
        },
        "virtualization": {
            "available": True,
            "detail": "Apple Hypervisor.framework available (kern.hv_support=1)",
        },
        "cache_dir": str(runtime.cache_dir.resolve()),
        "cache_error": None,
        "tools": [
            {
                "name": "quint",
                "pinned_version": "0.35.0",
                "pinned_sha256": FAKE_QUINT_SHA256,
                "path": str(installed_path),
                "installed": True,
                "matches_pin": True,
                "state": "valid",
                "reason": None,
                "error": None,
            },
            {
                "name": "rust-evaluator",
                "pinned_version": "v0.8.0",
                "pinned_sha256": FAKE_QUINT_SHA256,
                "path": str(
                    ToolCache(
                        cache_dir=runtime.cache_dir,
                        downloader=FakeDownloader(),
                    ).artifact_path(runtime.pins.evaluator_for(Platform.DARWIN_ARM64))
                ),
                "installed": False,
                "matches_pin": False,
                "state": "missing",
                "reason": None,
                "error": None,
            },
            {
                "name": "jre",
                "pinned_version": "jdk-21.0.13.1+2",
                "pinned_sha256": FAKE_DARWIN_JRE_SHA256,
                "path": str(
                    ToolCache(
                        cache_dir=runtime.cache_dir,
                        downloader=FakeDownloader(),
                    ).artifact_path(runtime.pins.jre_for(Platform.DARWIN_ARM64))
                ),
                "installed": False,
                "matches_pin": False,
                "state": "missing",
                "reason": None,
                "error": None,
            },
            {
                "name": "apalache",
                "pinned_version": "0.62.4",
                "pinned_sha256": FAKE_APALACHE_SHA256,
                "path": str(
                    ToolCache(
                        cache_dir=runtime.cache_dir,
                        downloader=FakeDownloader(),
                    ).artifact_path(runtime.pins.apalache)
                ),
                "installed": False,
                "matches_pin": False,
                "state": "missing",
                "reason": None,
                "error": None,
            },
        ],
        "features": {
            "check": {
                "available": True,
                "reason": (
                    "Supported on darwin-arm64; runs directly on the host without virtualization."
                ),
            },
            "verify": {
                "available": True,
                "reason": (
                    "Supported on darwin-arm64; runs directly on the host without virtualization."
                ),
            },
            "studio": {
                "available": True,
                "reason": "Supported on darwin-arm64 with hardware virtualization.",
            },
        },
    }
    assert probe.calls == ["Darwin", "Darwin"]
    assert list(empty_cwd.iterdir()) == []


def test_doctor_macos_arm64_without_virtualization_and_missing_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MacOS arm64 without virtualization reports Studio unavailable and missing Quint."""
    empty_cwd = tmp_path / "empty-dir"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    host = HostPlatform.from_platform(Platform.DARWIN_ARM64)
    runtime, _probe = _make_doctor_runtime(
        tmp_path,
        host=host,
        virt_available=False,
        virt_detail="Apple Hypervisor.framework unavailable (kern.hv_support=0)",
    )
    assert runtime.cache_dir is not None
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 0, human.output
    assert human.stderr == ""
    assert "darwin-arm64" in human.stdout
    assert "Virtualization: unavailable" in human.stdout
    assert "installed: no" in human.stdout
    assert "matches pin: no" in human.stdout
    assert "studio" in human.stdout
    assert "unavailable" in human.stdout

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 0, machine.output
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["platform"]["id"] == "darwin-arm64"
    assert payload["virtualization"]["available"] is False
    assert payload["cache_error"] is None
    assert payload["tools"][0]["installed"] is False
    assert payload["tools"][0]["matches_pin"] is False
    assert payload["tools"][0]["state"] == "missing"
    assert payload["tools"][0]["error"] is None
    assert payload["features"]["check"]["available"] is True
    assert payload["features"]["verify"]["available"] is True
    assert payload["features"]["studio"]["available"] is False
    assert "virtualization" in payload["features"]["studio"]["reason"].lower()
    # Read-only guarantee: doctor never creates the cache directory or downloads tools.
    assert not runtime.cache_dir.exists()


def test_doctor_linux_without_virtualization_and_corrupt_cached_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux without virtualization reports check/verify runnable, Studio off, and corrupt pin."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(
        tmp_path,
        host=host,
        virt_available=False,
        virt_detail="/dev/kvm not found",
    )
    assert runtime.cache_dir is not None
    installed_path = _install_fake_quint(runtime.cache_dir, runtime.pins, Platform.LINUX_X86_64)
    # Tamper with the cached binary so it is installed but no longer matches the pin.
    installed_path.write_bytes(b"tampered-binary-bytes")
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 0, human.output
    assert human.stderr == ""
    assert "linux-x86_64" in human.stdout
    assert "Virtualization: unavailable" in human.stdout
    assert "installed: yes" in human.stdout
    assert "matches pin: no" in human.stdout
    assert "corrupt:" in human.stdout
    assert "checksum" in human.stdout.lower()

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["platform"]["id"] == "linux-x86_64"
    assert payload["virtualization"]["available"] is False
    assert payload["cache_error"] is None
    assert payload["tools"][0]["installed"] is True
    assert payload["tools"][0]["matches_pin"] is False
    assert payload["tools"][0]["state"] == "corrupt"
    assert isinstance(payload["tools"][0]["reason"], str)
    assert "checksum" in payload["tools"][0]["reason"].lower()
    assert payload["tools"][0]["error"] is None
    assert payload["features"]["check"]["available"] is True
    assert payload["features"]["verify"]["available"] is True
    assert payload["features"]["studio"]["available"] is False
    assert "macOS arm64" in payload["features"]["studio"]["reason"]
    # Read-only guarantee: corrupt file is inspected, never modified or replaced.
    assert installed_path.read_bytes() == b"tampered-binary-bytes"


def test_doctor_linux_with_virtualization_still_reports_studio_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux with KVM available still reports Studio unavailable (Studio is macOS arm64 only)."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(
        tmp_path,
        host=host,
        virt_available=True,
        virt_detail="KVM available (/dev/kvm is accessible)",
    )
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["virtualization"]["available"] is True
    assert payload["features"]["check"]["available"] is True
    assert payload["features"]["verify"]["available"] is True
    assert payload["features"]["studio"]["available"] is False
    assert "macOS arm64" in payload["features"]["studio"]["reason"]


def test_doctor_unsupported_platform_reports_no_tools_and_all_features_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsupported host platform reports cleanly in both human and JSON output."""
    host = HostPlatform(system="Linux", machine="aarch64", platform=None)
    runtime, _probe = _make_doctor_runtime(
        tmp_path,
        host=host,
        virt_available=False,
        virt_detail="/dev/kvm not found",
    )
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 0, human.output
    assert human.stderr == ""
    assert "Linux/aarch64" in human.stdout
    assert "unsupported" in human.stdout
    assert "none pinned" in human.stdout

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["platform"] == {
        "id": None,
        "system": "Linux",
        "machine": "aarch64",
        "supported": False,
    }
    assert payload["cache_error"] is None
    assert payload["tools"] == []
    assert payload["features"]["check"]["available"] is False
    assert payload["features"]["verify"]["available"] is False
    assert payload["features"]["studio"]["available"] is False


@pytest.mark.anyio
async def test_doctor_non_exec_cached_binary_is_reported_corrupt_without_chmod(
    tmp_path: Path,
) -> None:
    """A cached binary missing `+x` reports installed=True, matches_pin=False without chmodding."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    assert runtime.cache_dir is not None
    installed_path = _install_fake_quint(runtime.cache_dir, runtime.pins, Platform.LINUX_X86_64)
    installed_path.chmod(NON_EXEC_FILE_MODE)

    report = await run_doctor(runtime)

    assert len(report.tools) == EXPECTED_PINNED_TOOL_COUNT
    tool = report.tools[0]
    assert tool.installed is True
    assert tool.matches_pin is False
    assert tool.state is ToolState.CORRUPT
    assert stat.S_IMODE(installed_path.stat().st_mode) == NON_EXEC_FILE_MODE


@pytest.mark.anyio
async def test_doctor_symlink_at_cache_path_is_reported_corrupt_without_modifying_target(
    tmp_path: Path,
) -> None:
    """A symlink at the managed cache path reports corrupt without modifying the target."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    assert runtime.cache_dir is not None
    pin = runtime.pins.quint_for(Platform.LINUX_X86_64)
    cache = ToolCache(cache_dir=runtime.cache_dir, downloader=FakeDownloader())
    target = cache.artifact_path(pin)
    outside = tmp_path / "outside-binary"
    outside.write_bytes(FAKE_QUINT_BYTES)
    outside.chmod(NON_EXEC_FILE_MODE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(outside)

    report = await run_doctor(runtime)

    assert len(report.tools) == EXPECTED_PINNED_TOOL_COUNT
    assert report.tools[0].installed is True
    assert report.tools[0].matches_pin is False
    assert report.tools[0].state is ToolState.CORRUPT
    assert target.is_symlink()
    assert stat.S_IMODE(outside.stat().st_mode) == NON_EXEC_FILE_MODE


def test_doctor_fifo_at_cache_path_reports_corrupt_without_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A FIFO at the pinned cache path reports state 'corrupt' immediately without blocking."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    assert runtime.cache_dir is not None
    pin = runtime.pins.quint_for(Platform.LINUX_X86_64)
    cache = ToolCache(cache_dir=runtime.cache_dir, downloader=FakeDownloader())
    target = cache.artifact_path(pin)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(target)
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")

    assert machine.exit_code == 0, machine.output
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["tools"][0]["installed"] is True
    assert payload["tools"][0]["matches_pin"] is False
    assert payload["tools"][0]["state"] == "corrupt"
    assert payload["tools"][0]["error"] is None
    assert stat.S_ISFIFO(os.lstat(target).st_mode)


@pytest.mark.anyio
async def test_doctor_routes_inspection_through_tool_cache_inspect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_doctor` inspects pins exclusively through `ToolCache.inspect(pin)`."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    observed: list[str] = []

    async def fake_inspect(self: ToolCache, pin: ArtifactPin) -> CacheInspection:
        del self
        observed.append(pin.name)
        if pin.name == "rust-evaluator":
            return CacheInspection(
                state=CacheState.CORRUPT,
                reason="unexpected file in archive: stray.txt",
            )
        return CacheInspection(state=CacheState.VALID)

    monkeypatch.setattr(ToolCache, "inspect", fake_inspect)

    report = await run_doctor(runtime)

    assert observed == ["quint", "rust-evaluator", "jre", "apalache"]
    assert report.tools[0].state is ToolState.VALID
    assert report.tools[0].reason is None
    assert report.tools[1].state is ToolState.CORRUPT
    assert report.tools[1].reason == "unexpected file in archive: stray.txt"
    assert report.tools[2].state is ToolState.VALID
    assert report.tools[3].state is ToolState.VALID
    assert report.has_errors is False


def _doctor_json_tools_by_name() -> dict[str, dict[str, object]]:
    """Invoke `smolquint doctor --json`, validate schema v1, and index tools by name."""
    result = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    _assert_doctor_json_v1_shape(payload)
    tools = payload["tools"]
    assert isinstance(tools, list)
    return {str(entry["name"]): entry for entry in tools}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("platform", "jre_archive"),
    [
        (Platform.LINUX_X86_64, FAKE_LINUX_JRE_TAR),
        (Platform.DARWIN_ARM64, FAKE_DARWIN_JRE_TAR),
    ],
)
async def test_tool_cache_inspect_reports_jre_and_apalache_missing_valid_and_corrupt(
    tmp_path: Path,
    platform: Platform,
    jre_archive: bytes,
) -> None:
    """Async `ToolCache.inspect` reports JRE and Apalache missing, valid, and corrupt read-only."""
    pins = _test_pin_set()
    cache_dir = tmp_path / "user-cache"
    jre_pin = pins.jre_for(platform)
    apalache_pin = pins.apalache
    readonly_cache = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())

    assert await readonly_cache.inspect(jre_pin) == CacheInspection(state=CacheState.MISSING)
    assert await readonly_cache.inspect(apalache_pin) == CacheInspection(state=CacheState.MISSING)
    assert not cache_dir.exists()

    jre_dir = _install_fake_archive(cache_dir, jre_pin, jre_archive)
    apalache_dir = _install_fake_archive(cache_dir, apalache_pin, FAKE_APALACHE_TAR)
    assert await readonly_cache.inspect(jre_pin) == CacheInspection(state=CacheState.VALID)
    assert await readonly_cache.inspect(apalache_pin) == CacheInspection(state=CacheState.VALID)

    java_exe = jre_dir / jre_pin.required_executables[0]
    java_exe.chmod(NON_EXEC_FILE_MODE)
    jar_path = apalache_dir / "apalache" / "lib" / "apalache.jar"
    jar_path.write_bytes(b"corrupted-jar")

    jre_corrupt = await readonly_cache.inspect(jre_pin)
    assert jre_corrupt.state is CacheState.CORRUPT
    assert jre_corrupt.reason is not None
    assert "not executable" in jre_corrupt.reason

    ap_corrupt = await readonly_cache.inspect(apalache_pin)
    assert ap_corrupt.state is CacheState.CORRUPT
    assert ap_corrupt.reason is not None
    assert "checksum" in ap_corrupt.reason.lower()


@pytest.mark.parametrize(
    ("platform", "jre_archive"),
    [
        (Platform.LINUX_X86_64, FAKE_LINUX_JRE_TAR),
        (Platform.DARWIN_ARM64, FAKE_DARWIN_JRE_TAR),
    ],
)
def test_doctor_reports_jre_and_apalache_missing_and_valid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: Platform,
    jre_archive: bytes,
) -> None:
    """`smolquint doctor` reports JRE and Apalache missing and valid read-only."""
    host = HostPlatform.from_platform(platform)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    assert runtime.cache_dir is not None
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    jre_pin = runtime.pins.jre_for(platform)
    apalache_pin = runtime.pins.apalache

    # 1. Missing: fresh cache reports both JRE and Apalache missing without creating cache_dir.
    missing_by_name = _doctor_json_tools_by_name()
    for name in ("jre", "apalache"):
        assert missing_by_name[name]["state"] == "missing"
        assert missing_by_name[name]["installed"] is False
        assert missing_by_name[name]["matches_pin"] is False
        assert missing_by_name[name]["reason"] is None
        assert missing_by_name[name]["error"] is None
    assert not runtime.cache_dir.exists()

    # 2. Valid: install JRE and Apalache into cache -> valid in doctor.
    jre_dir = _install_fake_archive(runtime.cache_dir, jre_pin, jre_archive)
    apalache_dir = _install_fake_archive(runtime.cache_dir, apalache_pin, FAKE_APALACHE_TAR)

    valid_human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert valid_human.exit_code == 0, valid_human.output
    assert valid_human.stderr == ""
    assert "jre" in valid_human.stdout
    assert "apalache" in valid_human.stdout

    valid_by_name = _doctor_json_tools_by_name()
    assert valid_by_name["jre"]["state"] == "valid"
    assert valid_by_name["jre"]["installed"] is True
    assert valid_by_name["jre"]["matches_pin"] is True
    assert valid_by_name["jre"]["path"] == str(jre_dir)
    assert valid_by_name["apalache"]["state"] == "valid"
    assert valid_by_name["apalache"]["installed"] is True
    assert valid_by_name["apalache"]["matches_pin"] is True
    assert valid_by_name["apalache"]["path"] == str(apalache_dir)


@pytest.mark.parametrize(
    ("platform", "jre_archive"),
    [
        (Platform.LINUX_X86_64, FAKE_LINUX_JRE_TAR),
        (Platform.DARWIN_ARM64, FAKE_DARWIN_JRE_TAR),
    ],
)
def test_doctor_reports_jre_and_apalache_corrupt_without_mutating_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: Platform,
    jre_archive: bytes,
) -> None:
    """`smolquint doctor` flags corrupt JRE and Apalache read-only without mutating cache."""
    host = HostPlatform.from_platform(platform)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    assert runtime.cache_dir is not None
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)

    jre_pin = runtime.pins.jre_for(platform)
    apalache_pin = runtime.pins.apalache
    jre_dir = _install_fake_archive(runtime.cache_dir, jre_pin, jre_archive)
    apalache_dir = _install_fake_archive(runtime.cache_dir, apalache_pin, FAKE_APALACHE_TAR)

    java_exe = jre_dir / jre_pin.required_executables[0]
    java_exe.chmod(NON_EXEC_FILE_MODE)
    jar_path = apalache_dir / "apalache" / "lib" / "apalache.jar"
    jar_path.write_bytes(b"corrupted-jar")

    corrupt_human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert corrupt_human.exit_code == 0, corrupt_human.output
    assert corrupt_human.stderr == ""
    assert "corrupt:" in corrupt_human.stdout

    corrupt_by_name = _doctor_json_tools_by_name()
    assert corrupt_by_name["jre"]["state"] == "corrupt"
    assert corrupt_by_name["jre"]["installed"] is True
    assert corrupt_by_name["jre"]["matches_pin"] is False
    assert isinstance(corrupt_by_name["jre"]["reason"], str)
    assert "not executable" in corrupt_by_name["jre"]["reason"]
    assert corrupt_by_name["apalache"]["state"] == "corrupt"
    assert corrupt_by_name["apalache"]["installed"] is True
    assert corrupt_by_name["apalache"]["matches_pin"] is False
    assert isinstance(corrupt_by_name["apalache"]["reason"], str)
    assert "checksum" in corrupt_by_name["apalache"]["reason"].lower()
    # Read-only guarantee: doctor never chmods or repairs corrupt archive trees.
    assert stat.S_IMODE(java_exe.stat().st_mode) == NON_EXEC_FILE_MODE
    assert jar_path.read_bytes() == b"corrupted-jar"


@pytest.mark.anyio
async def test_doctor_reports_corrupt_jre_symlink_and_stray_apalache_file(tmp_path: Path) -> None:
    """`ToolCache.inspect` and `run_doctor` flag tampered JRE symlinks and stray Apalache files."""
    host = HostPlatform.from_platform(Platform.LINUX_X86_64)
    runtime, _probe = _make_doctor_runtime(tmp_path, host=host, virt_available=False)
    assert runtime.cache_dir is not None

    jre_pin = runtime.pins.jre_for(Platform.LINUX_X86_64)
    apalache_pin = runtime.pins.apalache
    jre_dir = _install_fake_archive(runtime.cache_dir, jre_pin, FAKE_LINUX_JRE_TAR)
    apalache_dir = _install_fake_archive(runtime.cache_dir, apalache_pin, FAKE_APALACHE_TAR)

    # Retarget the Linux JRE relative symlink to an unexpected target.
    license_link = jre_dir / "jdk-21.0.13.1+2-jre" / "legal" / "java.compiler" / "LICENSE"
    license_link.unlink()
    license_link.symlink_to("../../bin/java")

    # Drop an unexpected stray file into the Apalache archive directory.
    stray = apalache_dir / "apalache" / "unexpected.txt"
    stray.write_text("stray\n", encoding="utf-8")

    report = await run_doctor(runtime)
    by_name = {tool.name: tool for tool in report.tools}
    assert by_name["jre"].state is ToolState.CORRUPT
    assert by_name["jre"].installed is True
    assert by_name["jre"].matches_pin is False
    assert by_name["jre"].reason is not None
    assert "symlink" in by_name["jre"].reason
    assert by_name["apalache"].state is ToolState.CORRUPT
    assert by_name["apalache"].installed is True
    assert by_name["apalache"].matches_pin is False
    assert by_name["apalache"].reason is not None
    assert "unexpected file" in by_name["apalache"].reason
    assert stray.is_file()


def test_doctor_cli_unresolvable_cache_dir_reports_error_and_exits_nonzero_on_supported_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a supported host, `SMOLQUINT_CACHE_DIR=~nonexistent` prints an error report & exits 1."""
    monkeypatch.setenv("SMOLQUINT_CACHE_DIR", "~smolquint-no-such-user-999999")

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 1
    assert human.stderr == ""
    assert "Platform:" in human.stdout
    assert "Cache: unavailable" in human.stdout
    assert "quint" in human.stdout
    assert "error:" in human.stdout
    assert "Features:" in human.stdout

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 1
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["platform"]["supported"] is True
    assert payload["cache_dir"] is None
    assert isinstance(payload["cache_error"], str)
    assert payload["cache_error"]
    assert len(payload["tools"]) == EXPECTED_PINNED_TOOL_COUNT
    assert payload["tools"][0]["state"] == "error"
    assert payload["tools"][0]["installed"] is False
    assert payload["tools"][0]["matches_pin"] is False
    assert payload["tools"][0]["path"] is None
    assert payload["tools"][0]["error"] == payload["cache_error"]


def test_doctor_cli_cache_dir_regular_file_reports_error_and_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `SMOLQUINT_CACHE_DIR` points at a regular file, doctor reports tool error & exits 1."""
    cache_file = tmp_path / "cache-is-a-file"
    cache_file.write_text("not a directory\n", encoding="utf-8")
    monkeypatch.setenv("SMOLQUINT_CACHE_DIR", str(cache_file))

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 1
    assert human.stderr == ""
    assert "Platform:" in human.stdout
    assert f"Cache: {cache_file.resolve()}" in human.stdout
    assert "quint" in human.stdout
    assert "error:" in human.stdout

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 1
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["cache_dir"] == str(cache_file.resolve())
    assert payload["cache_error"] is None
    assert len(payload["tools"]) == EXPECTED_PINNED_TOOL_COUNT
    assert payload["tools"][0]["state"] == "error"
    assert payload["tools"][0]["installed"] is False
    assert payload["tools"][0]["matches_pin"] is False
    assert isinstance(payload["tools"][0]["error"], str)
    assert "Failed to inspect" in payload["tools"][0]["error"]


def test_doctor_cli_unsupported_host_with_unresolvable_cache_dir_prints_report_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On an unsupported host, cache resolution is best-effort: doctor prints report & exits 0."""
    import smolquint.doctor as doctor_module  # noqa: PLC0415  Patch host detection for CLI test.

    monkeypatch.setenv("SMOLQUINT_CACHE_DIR", "~smolquint-no-such-user-999999")
    monkeypatch.setattr(
        doctor_module,
        "detect_host_platform",
        lambda: HostPlatform(system="Linux", machine="aarch64", platform=None),
    )

    human = _cli_runner().invoke(cli_module.app, ["doctor"], prog_name="smolquint")
    assert human.exit_code == 0, human.output
    assert human.stderr == ""
    assert "Linux/aarch64 (unsupported)" in human.stdout
    assert "Cache: unavailable" in human.stdout
    assert "none pinned" in human.stdout

    machine = _cli_runner().invoke(cli_module.app, ["doctor", "--json"], prog_name="smolquint")
    assert machine.exit_code == 0, machine.output
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["platform"] == {
        "id": None,
        "system": "Linux",
        "machine": "aarch64",
        "supported": False,
    }
    assert payload["cache_dir"] is None
    assert isinstance(payload["cache_error"], str)
    assert payload["cache_error"]
    assert payload["tools"] == []
    assert payload["features"]["check"]["available"] is False
    assert payload["features"]["verify"]["available"] is False
    assert payload["features"]["studio"]["available"] is False


@pytest.mark.anyio
async def test_run_doctor_handles_cache_init_failure_on_direct_runtime() -> None:
    """Passing an unexpandable or None `cache_dir` to `run_doctor` reports tool state 'error'."""
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=Path("~smolquint-no-such-user-999999"),
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=_test_pin_set(),
    )

    report = await run_doctor(runtime)

    assert report.has_errors is True
    assert report.cache_dir is None
    assert report.cache_error is not None
    assert len(report.tools) == EXPECTED_PINNED_TOOL_COUNT
    assert report.tools[0].state is ToolState.ERROR
    assert report.tools[0].error == report.cache_error

    none_runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=None,
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=_test_pin_set(),
    )
    none_report = await run_doctor(none_runtime)
    assert none_report.has_errors is True
    assert none_report.cache_error == "Tool cache directory is unavailable."
    assert none_report.tools[0].state is ToolState.ERROR


@pytest.mark.anyio
async def test_doctor_reports_every_tool_in_multi_tool_pin_set(tmp_path: Path) -> None:
    """`run_doctor` inspects and reports every tool returned by `PinSet.tools_for(platform)`."""
    base_pins = _test_pin_set()
    extra_pin = ArtifactPin(
        name="studio-runtime",
        version="0.1.0",
        platform=None,
        url="https://example.invalid/v0.1.0/studio-runtime",
        sha256=FAKE_QUINT_SHA256,
        filename="studio-runtime",
    )

    class _MultiToolPinSet(PinSet):
        def tools_for(self, target_platform: Platform) -> tuple[ArtifactPin, ...]:
            return (*super().tools_for(target_platform), extra_pin)

    multi_pins = _MultiToolPinSet(
        quint_version=base_pins.quint_version,
        quint=base_pins.quint,
        evaluator_version=base_pins.evaluator_version,
        evaluator=base_pins.evaluator,
        jre=base_pins.jre,
        apalache=base_pins.apalache,
    )
    cache_dir = tmp_path / "multi-cache"
    _install_fake_quint(cache_dir, multi_pins, Platform.LINUX_X86_64)
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=cache_dir,
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=multi_pins,
    )

    report = await run_doctor(runtime)

    assert [(t.name, t.installed, t.matches_pin, t.state) for t in report.tools] == [
        ("quint", True, True, ToolState.VALID),
        ("rust-evaluator", False, False, ToolState.MISSING),
        ("jre", False, False, ToolState.MISSING),
        ("apalache", False, False, ToolState.MISSING),
        ("studio-runtime", False, False, ToolState.MISSING),
    ]


def test_default_doctor_runtime_uses_cache_override_and_host_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_build_doctor_runtime` wires the production probe and honours `SMOLQUINT_CACHE_DIR`."""
    override = tmp_path / "doctor-cache"
    monkeypatch.setenv("SMOLQUINT_CACHE_DIR", str(override))

    runtime = cli_module._build_doctor_runtime()  # noqa: SLF001  Direct check of CLI default factory.

    assert runtime.cache_dir == override.resolve()
    assert runtime.cache_error is None
    assert runtime.host.system
    assert runtime.host.machine


@pytest.mark.anyio
async def test_installed_console_script_doctor_json(tmp_path: Path) -> None:
    """Out-of-process `smolquint doctor --json` emits valid JSON and exits 0."""
    script = shutil.which("smolquint", path=str(Path(sys.executable).parent))
    assert script is not None, f"no smolquint console script beside {sys.executable}"

    env = os.environ.copy()
    env["SMOLQUINT_CACHE_DIR"] = str(tmp_path / "cli-cache")
    result = await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(script, "doctor", "--json"),
            cwd=tmp_path,
            env=env,
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    _assert_doctor_json_v1_shape(payload)
    assert payload["cache_dir"] == str((tmp_path / "cli-cache").resolve())
    assert payload["cache_error"] is None


def test_decision_record_0018_exists_and_is_indexed() -> None:
    """Decision record 0018 exists and is listed in docs/decisions/README.md."""
    decisions_dir = REPO_ROOT / "docs" / "decisions"
    record = decisions_dir / "0018-doctor-and-capability-checks.md"
    index = (decisions_dir / "README.md").read_text(encoding="utf-8")
    assert record.is_file()
    assert record.name in index
