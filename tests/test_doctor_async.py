# Copyright 2026 Steven Cutting
"""Dual-backend async tests for probe cancel scopes, cache offload, and doctor signals."""

import contextlib
import functools
import json
import os
import select
import shlex
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ParamSpec

import anyio
import anyio.abc
import pytest
import typer
from typer.testing import CliRunner

import smolquint.cli as cli_module
from smolquint.async_process import AsyncProcessRunner
from smolquint.cache import CacheInspection, CacheState, ToolCache
from smolquint.capabilities import (
    SystemVirtualizationProbe,
    VirtualizationStatus,
    assess_capabilities,
    require_studio_capability,
)
from smolquint.command import CommandCancelledError
from smolquint.doctor import (
    DoctorReport,
    DoctorRuntime,
    ToolState,
    format_doctor_json,
    run_doctor,
)
from smolquint.errors import StudioUnavailableError
from smolquint.fakes import FakeAsyncProcessRunner, FakeVirtualizationProbe
from smolquint.pins import SHIPPED_PINS, ArtifactPin, HostPlatform, Platform
from smolquint.process import ProcessRequest, ProcessResult

SIGNAL_EXIT_OFFSET = 128
EXPECTED_PID_COUNT = 2
_PROBE_TIMEOUT_SECONDS = 0.05
_P = ParamSpec("_P")


def _read_nonempty_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


async def _wait_for_file(path: Path, *, timeout_seconds: float = 5.0) -> str:
    with anyio.move_on_after(timeout_seconds):
        while True:
            text = _read_nonempty_text(path)
            if text is not None:
                return text
            await anyio.sleep(0.02)
    msg = f"file {path} did not appear within {timeout_seconds}s"
    raise AssertionError(msg)


async def _assert_process_gone(pid: int, *, timeout_seconds: float = 5.0) -> None:
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await anyio.sleep(0.02)
    msg = f"process {pid} still exists after {timeout_seconds}s"
    raise AssertionError(msg)


async def _assert_process_group_gone(pgid: int, *, timeout_seconds: float = 5.0) -> None:
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return
            await anyio.sleep(0.02)
    msg = f"process group {pgid} still exists after {timeout_seconds}s"
    raise AssertionError(msg)


def _read_recorded_pids(ready_file: Path) -> list[int]:
    if not ready_file.is_file():
        return []
    return [int(line) for line in ready_file.read_text(encoding="utf-8").splitlines() if line]


def _kill_fixture_group(ready_file: Path) -> None:
    """Best-effort SIGKILL of a hanging test fixture's process group and recorded PIDs."""
    pids = _read_recorded_pids(ready_file)
    if pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pids[0], signal.SIGKILL)
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


def _write_hanging_sysctl_script(script_path: Path, ready_file: Path) -> Path:
    """Create a fast `/bin/sh` script that ignores SIGTERM, spawns a grandchild, and blocks."""
    ready_tmp = shlex.quote(str(ready_file.with_suffix(".tmp")))
    ready_dst = shlex.quote(str(ready_file))
    script = "\n".join(
        [
            "#!/bin/sh",
            "trap '' TERM",
            "(trap '' TERM; sleep 60) &",
            "grand_pid=$!",
            f'printf \'%s\\n%s\\n\' "$$" "$grand_pid" > {ready_tmp}',
            f"mv {ready_tmp} {ready_dst}",
            "sleep 60",
        ]
    )
    script_path.write_text(script + "\n", encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def _wrap_open_with_ready_file(
    open_fn: Callable[_P, Awaitable[anyio.abc.Process]],
    ready_file: Path,
) -> Callable[_P, Awaitable[anyio.abc.Process]]:
    """Wait for `ready_file` inside spawn shield so short timeouts never race process startup."""

    async def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> anyio.abc.Process:
        proc = await open_fn(*args, **kwargs)
        await _wait_for_file(ready_file)
        return proc

    return _wrapped


def _wait_fd_byte(fd: int, *, timeout_seconds: float = 5.0) -> bytes:
    """Wait up to `timeout_seconds` for one byte on `fd`, failing loudly on timeout."""
    ready, _, _ = select.select([fd], [], [], timeout_seconds)
    if not ready:
        msg = f"Timed out after {timeout_seconds}s waiting for byte on fd {fd}"
        raise TimeoutError(msg)
    return os.read(fd, 1)


def _close_fds(fds: tuple[int, ...]) -> None:
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


def _write_byte_quietly(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.write(fd, b"1")


# ---------------------------------------------------------------------------
# Probe timeout validation & cancel-scope enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_timeout", [0, 0.0, -1.0, float("inf"), float("-inf"), float("nan")])
def test_system_virtualization_probe_rejects_invalid_timeout(bad_timeout: float) -> None:
    """SystemVirtualizationProbe rejects non-positive and non-finite timeout values."""
    with pytest.raises(ValueError, match="timeout_seconds"):
        SystemVirtualizationProbe(timeout_seconds=bad_timeout)


def test_system_virtualization_probe_rejects_bool_timeout() -> None:
    """SystemVirtualizationProbe rejects boolean timeout values."""
    with pytest.raises(ValueError, match="timeout_seconds"):
        SystemVirtualizationProbe(timeout_seconds=True)


@pytest.mark.anyio
async def test_darwin_probe_cancel_scope_times_out_hanging_async_runner() -> None:
    """A hanging async runner times out via `ProcessRequest.timeout_seconds` on both backends."""
    was_cancelled = False

    async def hang_forever(_request: ProcessRequest) -> ProcessResult:
        nonlocal was_cancelled
        try:
            await anyio.sleep(60)
        except BaseException:
            was_cancelled = True
            raise
        return ProcessResult(returncode=0, stdout="1\n", stderr="")  # pragma: no cover

    runner = FakeAsyncProcessRunner(hang_forever)
    probe = SystemVirtualizationProbe(
        process_runner=runner,
        timeout_seconds=_PROBE_TIMEOUT_SECONDS,
    )

    status = await probe.probe(system="Darwin")

    assert status == VirtualizationStatus(
        available=False,
        detail="sysctl kern.hv_support timed out",
    )
    assert was_cancelled is True
    assert len(runner.calls) == 1
    assert runner.calls[0].timeout_seconds == _PROBE_TIMEOUT_SECONDS

    with pytest.raises(StudioUnavailableError, match="timed out"):
        await require_studio_capability(
            host=Platform.DARWIN_ARM64,
            virtualization_probe=probe,
        )


@pytest.mark.anyio
async def test_darwin_probe_cancel_scope_kills_hanging_real_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real hanging probe process (with SIGTERM-ignoring grandchild) is killed on timeout."""
    ready_file = tmp_path / "sysctl-ready.txt"
    fake_sysctl = _write_hanging_sysctl_script(tmp_path / "fake-sysctl.sh", ready_file)
    monkeypatch.setattr(
        anyio,
        "open_process",
        _wrap_open_with_ready_file(anyio.open_process, ready_file),
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.2, drain_timeout_seconds=0.2)
    probe = SystemVirtualizationProbe(
        process_runner=runner,
        timeout_seconds=0.3,
        sysctl_bin=str(fake_sysctl),
    )

    try:
        status = await probe.probe(system="Darwin")
        assert status == VirtualizationStatus(
            available=False,
            detail="sysctl kern.hv_support timed out",
        )
        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_PID_COUNT, f"expected 2 PIDs, got {pids!r}"
        leader_pid, grandchild_pid = pids
        await _assert_process_gone(leader_pid)
        await _assert_process_gone(grandchild_pid)
        await _assert_process_group_gone(leader_pid)
    finally:
        _kill_fixture_group(ready_file)


def _write_timely_sysctl_with_lingering_descendant_script(
    script_path: Path,
    ready_file: Path,
) -> Path:
    """Create a `/bin/sh` script that prints `1` and exits 0 while a descendant ignores SIGTERM."""
    ready_tmp = shlex.quote(str(ready_file.with_suffix(".tmp")))
    ready_dst = shlex.quote(str(ready_file))
    # Ignore SIGTERM in the parent before forking so the grandchild inherits SIG_IGN immediately
    # with zero startup race, and redirect its stdio to /dev/null so the leader's pipes hit EOF.
    script = "\n".join(
        [
            "#!/bin/sh",
            "trap '' TERM",
            "(trap '' TERM; exec sleep 60) </dev/null >/dev/null 2>&1 &",
            "grand_pid=$!",
            f'printf \'%s\\n%s\\n\' "$$" "$grand_pid" > {ready_tmp}',
            f"mv {ready_tmp} {ready_dst}",
            "printf '1\\n'",
            "exit 0",
        ]
    )
    script_path.write_text(script + "\n", encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


@pytest.mark.anyio
async def test_darwin_probe_timely_answer_with_lingering_descendant_reports_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timely `sysctl` answer stays available even when descendant teardown exceeds timeout."""
    ready_file = tmp_path / "sysctl-timely-ready.txt"
    fake_sysctl = _write_timely_sysctl_with_lingering_descendant_script(
        tmp_path / "fake-sysctl-timely.sh",
        ready_file,
    )
    monkeypatch.setattr(
        anyio,
        "open_process",
        _wrap_open_with_ready_file(anyio.open_process, ready_file),
    )
    # Teardown grace (0.8s) deliberately exceeds probe timeout (0.4s) to prove the deadline
    # covers only the probe wait, never post-exit group teardown.
    runner = AsyncProcessRunner(terminate_grace_seconds=0.8, drain_timeout_seconds=0.2)
    probe = SystemVirtualizationProbe(
        process_runner=runner,
        timeout_seconds=0.4,
        sysctl_bin=str(fake_sysctl),
    )
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.DARWIN_ARM64),
        cache_dir=tmp_path / "cache",
        virtualization_probe=probe,
        pins=SHIPPED_PINS,
        async_process_runner=runner,
    )

    try:
        report = await run_doctor(runtime)
        assert report.capabilities.virtualization == VirtualizationStatus(
            available=True,
            detail="Apple Hypervisor.framework available (kern.hv_support=1)",
        )
        assert report.capabilities.studio.available is True
        payload = json.loads(format_doctor_json(report))
        assert payload["virtualization"]["available"] is True
        assert payload["features"]["studio"]["available"] is True
        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_PID_COUNT, f"expected 2 PIDs, got {pids!r}"
        leader_pid, grandchild_pid = pids
        await _assert_process_gone(leader_pid)
        await _assert_process_gone(grandchild_pid)
        await _assert_process_group_gone(leader_pid)
    finally:
        _kill_fixture_group(ready_file)


@pytest.mark.anyio
async def test_darwin_probe_propagates_outer_cancellation_instead_of_timeout() -> None:
    """Outer cancellation while probing is never swallowed or converted into a timeout status."""
    started = anyio.Event()
    result_holder: list[VirtualizationStatus] = []

    async def block_until_cancelled(_request: ProcessRequest) -> ProcessResult:
        started.set()
        await anyio.sleep(60)
        return ProcessResult(returncode=0, stdout="1\n", stderr="")  # pragma: no cover

    probe = SystemVirtualizationProbe(
        process_runner=FakeAsyncProcessRunner(block_until_cancelled),
        timeout_seconds=5.0,
    )

    async def _run_probe() -> None:
        result_holder.append(await probe.probe(system="Darwin"))

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_probe)
        await started.wait()
        tg.cancel_scope.cancel()

    assert result_holder == []


@pytest.mark.anyio
async def test_darwin_probe_outer_cancel_during_timeout_teardown_not_swallowed() -> None:
    """Outer cancellation arriving during shielded timeout teardown still propagates."""
    teardown_started = anyio.Event()
    result_holder: list[VirtualizationStatus] = []

    async def hang_with_shielded_teardown(_request: ProcessRequest) -> ProcessResult:
        try:
            await anyio.sleep(60)
        finally:
            with anyio.move_on_after(2.0, shield=True):
                teardown_started.set()
                await anyio.sleep(0.1)
        return ProcessResult(returncode=0, stdout="1\n", stderr="")  # pragma: no cover

    probe = SystemVirtualizationProbe(
        process_runner=FakeAsyncProcessRunner(hang_with_shielded_teardown),
        timeout_seconds=0.05,
    )

    async def _run_probe() -> None:
        result_holder.append(await probe.probe(system="Darwin"))

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_probe)
        await teardown_started.wait()
        tg.cancel_scope.cancel()

    assert result_holder == []


@pytest.mark.anyio
async def test_assess_capabilities_reports_unavailable_when_darwin_probe_hangs() -> None:
    """`assess_capabilities` maps a cancel-scope probe timeout cleanly into studio refusal."""

    async def hang(_request: ProcessRequest) -> ProcessResult:
        await anyio.sleep(60)
        return ProcessResult(returncode=0, stdout="1\n", stderr="")  # pragma: no cover

    probe = SystemVirtualizationProbe(
        process_runner=FakeAsyncProcessRunner(hang),
        timeout_seconds=0.05,
    )
    caps = await assess_capabilities(host=Platform.DARWIN_ARM64, virtualization_probe=probe)

    assert caps.virtualization.available is False
    assert "timed out" in caps.virtualization.detail
    assert caps.check.available is True
    assert caps.verify.available is True
    assert caps.studio.available is False
    assert "timed out" in caps.studio.reason


# ---------------------------------------------------------------------------
# Cache inspection thread offload: runner limiter & non-abandonment on cancel
# ---------------------------------------------------------------------------


@dataclass
class _BlockingInspectState:
    """Observed worker-thread state during a blocking `ToolCache.inspect` call."""

    started: bool = False
    finished: bool = False
    borrowed_tokens: int = 0


@pytest.mark.anyio
async def test_doctor_cache_inspect_uses_runner_thread_limiter_and_never_abandons_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_doctor` runs `ToolCache.inspect` hashing on the runner's limiter without abandoning."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Patch internal hashing worker.

    runner = FakeAsyncProcessRunner(thread_limiter_tokens=2)
    limiter = runner.thread_limiter()
    state = _BlockingInspectState()
    started_r, started_w = os.pipe()
    release_r, release_w = os.pipe()

    def blocking_inspect_binary(target: Path, pin: ArtifactPin) -> CacheInspection:
        del target, pin
        state.started = True
        state.borrowed_tokens = limiter.borrowed_tokens
        _write_byte_quietly(started_w)
        _wait_fd_byte(release_r, timeout_seconds=5.0)
        state.finished = True
        return CacheInspection(state=CacheState.MISSING)

    monkeypatch.setattr(cache_module, "_inspect_binary_path", blocking_inspect_binary)

    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=tmp_path / "cache",
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=SHIPPED_PINS,
        async_process_runner=runner,
    )

    exited_before_release = False
    cancelled_observed = False

    try:

        async def _worker() -> None:
            nonlocal exited_before_release, cancelled_observed
            try:
                await run_doctor(runtime)
            except anyio.get_cancelled_exc_class():
                cancelled_observed = True
                if not state.finished:
                    exited_before_release = True
                raise

        wait_limiter = anyio.CapacityLimiter(1)

        async def _cancel_and_release(target_scope: anyio.CancelScope) -> None:
            await anyio.to_thread.run_sync(_wait_fd_byte, started_r, limiter=wait_limiter)
            target_scope.cancel()
            await anyio.sleep(0.05)
            # Worker must still be waiting (not abandoned) until release_w is written.
            assert state.finished is False
            _write_byte_quietly(release_w)

        async with anyio.create_task_group() as outer_tg:
            with anyio.CancelScope() as worker_scope:
                outer_tg.start_soon(_cancel_and_release, worker_scope)
                await _worker()
    finally:
        _write_byte_quietly(release_w)
        _close_fds((started_r, started_w, release_r, release_w))

    assert state.started is True
    assert state.borrowed_tokens == 1
    assert state.finished is True
    assert exited_before_release is False
    assert cancelled_observed is True
    assert limiter.borrowed_tokens == 0


# ---------------------------------------------------------------------------
# Command boundary: real signals & settle_signals before rendering
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_doctor_signal_cancels_hanging_probe_and_tears_down_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """SIGINT/SIGTERM/SIGHUP cancels `doctor`, kills the probe group, and emits no report."""
    ready_file = tmp_path / f"doctor-sig-{sig.name}.txt"
    fake_sysctl = _write_hanging_sysctl_script(tmp_path / f"sysctl-{sig.name}.sh", ready_file)
    runner = AsyncProcessRunner(terminate_grace_seconds=0.2, drain_timeout_seconds=0.2)
    probe = SystemVirtualizationProbe(
        process_runner=runner,
        timeout_seconds=30.0,
        sysctl_bin=str(fake_sysctl),
    )
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.DARWIN_ARM64),
        cache_dir=tmp_path / "cache",
        virtualization_probe=probe,
        pins=SHIPPED_PINS,
        async_process_runner=runner,
    )
    echoed: list[str] = []
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)
    monkeypatch.setattr(typer, "echo", lambda msg, **_kw: echoed.append(str(msg)))

    async def _send_signal_once_ready() -> None:
        await _wait_for_file(ready_file)
        os.kill(os.getpid(), sig)

    captured_exc: CommandCancelledError | None = None
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_send_signal_once_ready)
            try:
                await cli_module.run_command_async(
                    functools.partial(
                        cli_module._doctor_command_body,  # noqa: SLF001  Drive production body.
                        json_output=False,
                    ),
                    command_label="Doctor",
                )
            except CommandCancelledError as exc:
                captured_exc = exc

        assert captured_exc is not None
        assert captured_exc.sig is sig
        assert str(captured_exc) == f"Doctor interrupted by {sig.name}."
        assert echoed == []

        with pytest.raises(typer.Exit) as exit_info:
            cli_module.handle_command_cancelled(captured_exc)
        assert exit_info.value.exit_code == SIGNAL_EXIT_OFFSET + int(sig)

        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_PID_COUNT
        leader_pid, grandchild_pid = pids
        await _assert_process_gone(leader_pid)
        await _assert_process_gone(grandchild_pid)
        await _assert_process_group_gone(leader_pid)
    finally:
        _kill_fixture_group(ready_file)


@pytest.mark.anyio
async def test_doctor_settle_signals_before_render_suppresses_output_on_late_signal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late signal as `run_doctor` returns prevents rendering in production call order."""
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=tmp_path / "cache",
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=SHIPPED_PINS,
    )
    inspected: list[str] = []

    async def record_inspect(self: ToolCache, pin: ArtifactPin) -> CacheInspection:
        del self
        inspected.append(pin.name)
        return CacheInspection(state=CacheState.MISSING)

    real_run_doctor = run_doctor

    async def run_doctor_then_signal(rt: DoctorRuntime) -> DoctorReport:
        report = await real_run_doctor(rt)
        os.kill(os.getpid(), signal.SIGTERM)
        return report

    echoed: list[str] = []
    monkeypatch.setattr(ToolCache, "inspect", record_inspect)
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)
    monkeypatch.setattr(cli_module, "run_doctor", run_doctor_then_signal)
    monkeypatch.setattr(typer, "echo", lambda msg, **_kw: echoed.append(str(msg)))

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            functools.partial(
                cli_module._doctor_command_body,  # noqa: SLF001  Drive production body.
                json_output=True,
            ),
            command_label="Doctor",
        )

    assert exc_info.value.sig is signal.SIGTERM
    assert str(exc_info.value) == "Doctor interrupted by SIGTERM."
    assert inspected == ["quint", "rust-evaluator", "jre", "apalache"]
    assert echoed == []


@pytest.mark.parametrize("extra_args", [[], ["--json"]])
def test_doctor_command_late_signal_suppresses_output_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
) -> None:
    """Real `cli.doctor_command` settles a late signal before rendering human or JSON output."""
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=tmp_path / "cache",
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=SHIPPED_PINS,
    )
    inspected: list[str] = []

    async def record_inspect(self: ToolCache, pin: ArtifactPin) -> CacheInspection:
        del self
        inspected.append(pin.name)
        return CacheInspection(state=CacheState.MISSING)

    real_run_doctor = run_doctor

    async def run_doctor_then_signal(rt: DoctorRuntime) -> DoctorReport:
        report = await real_run_doctor(rt)
        os.kill(os.getpid(), signal.SIGTERM)
        return report

    monkeypatch.setattr(ToolCache, "inspect", record_inspect)
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)
    monkeypatch.setattr(cli_module, "run_doctor", run_doctor_then_signal)

    result = CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"}).invoke(
        cli_module.app,
        ["doctor", *extra_args],
        prog_name="smolquint",
    )

    assert result.exit_code == SIGNAL_EXIT_OFFSET + int(signal.SIGTERM)
    assert result.stdout == ""
    assert result.stderr == "Error: Doctor interrupted by SIGTERM.\n"
    assert inspected == ["quint", "rust-evaluator", "jre", "apalache"]


@pytest.mark.anyio
async def test_doctor_console_script_respects_inherited_sig_ign(tmp_path: Path) -> None:
    """`smolquint doctor --json` succeeds when SIGHUP is inherited as SIG_IGN (`nohup`)."""
    script = shutil.which("smolquint", path=str(Path(sys.executable).parent))
    assert script is not None, f"no smolquint console script beside {sys.executable}"

    wrapper = "\n".join(
        [
            "import os, signal, sys",
            "signal.signal(signal.SIGHUP, signal.SIG_IGN)",
            f"os.execv({script!r}, [{script!r}, 'doctor', '--json'])",
        ]
    )
    env = os.environ.copy()
    env["SMOLQUINT_CACHE_DIR"] = str(tmp_path / "nohup-cache")
    result = await AsyncProcessRunner().run(
        ProcessRequest(
            argv=(sys.executable, "-c", wrapper),
            cwd=tmp_path,
            env=env,
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert payload["cache_dir"] == str((tmp_path / "nohup-cache").resolve())
    assert payload["tools"] == [
        {**tool, "state": "missing"} for tool in payload["tools"] if tool["state"] == "missing"
    ]


@pytest.mark.anyio
async def test_doctor_error_report_sets_exit_code_1_inside_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache errors inside `_doctor_command_body` raise `typer.Exit(1)` via `run_command_async`."""
    runtime = DoctorRuntime(
        host=HostPlatform.from_platform(Platform.LINUX_X86_64),
        cache_dir=None,
        virtualization_probe=FakeVirtualizationProbe(available=False),
        pins=SHIPPED_PINS,
        cache_error="broken cache override",
    )
    echoed: list[str] = []
    monkeypatch.setattr(cli_module, "_build_doctor_runtime", lambda: runtime)
    monkeypatch.setattr(typer, "echo", lambda msg, **_kw: echoed.append(str(msg)))

    with pytest.raises(typer.Exit) as exit_info:
        await cli_module.run_command_async(
            functools.partial(
                cli_module._doctor_command_body,  # noqa: SLF001  Drive production body.
                json_output=True,
            ),
            command_label="Doctor",
        )

    assert exit_info.value.exit_code == 1
    assert len(echoed) == 1
    payload = json.loads(echoed[0])
    assert payload["cache_error"] == "broken cache override"
    assert all(tool["state"] == ToolState.ERROR.value for tool in payload["tools"])
