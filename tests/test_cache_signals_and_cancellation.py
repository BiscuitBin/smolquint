# Copyright 2026 Steven Cutting
"""Real-signal cancellation tests for slow downloads and cross-process artifact locks."""

import fcntl
import functools
import gzip
import hashlib
import io
import os
import signal
import sys
import tarfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Literal

import anyio
import pytest
import respx
import typer

import smolquint.cli as cli_module
from smolquint.async_process import AsyncProcessRunner
from smolquint.cache import CacheInspection, CacheState, ToolCache
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.doctor import DoctorRuntime, run_doctor
from smolquint.download import HttpxDownloader
from smolquint.fakes import (
    FakeAsyncProcessRunner,
    FakeDownloader,
    FakePortAllocator,
    FakeProcessRunner,
    FakeVirtualizationProbe,
)
from smolquint.pins import ArtifactKind, ArtifactPin, HostPlatform, PinSet, Platform
from smolquint.process import ProcessRequest
from smolquint.quint import SIGNAL_EXIT_OFFSET
from smolquint.split import VerifyPart
from smolquint.verify import VERIFY_EXIT_TOOL_ERROR
from smolquint.workflows import Runtime, run_check, run_quint

PROMPT_CANCEL_BOUND_SECONDS = 3.0
SMALL_CHUNK = 16
ALL_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
CommandName = Literal["check", "quint", "verify", "verify_part"]


def _dir_entries(path: Path) -> list[str]:
    """Return sorted directory entry names synchronously (empty if missing)."""
    if not path.exists():
        return []
    return sorted(entry.name for entry in path.iterdir())


def _file_ready(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


async def _wait_for_file(path: Path, *, timeout_seconds: float = 5.0) -> None:
    with anyio.fail_after(timeout_seconds):
        while not _file_ready(path):  # noqa: ASYNC110  Polls child readiness file.
            await anyio.sleep(0.01)


def _build_tar_gz(files: dict[str, tuple[bytes, int]]) -> bytes:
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
    return buf.getvalue()


def _make_pins() -> tuple[PinSet, dict[str, bytes]]:
    quint_bytes = b"#!/bin/sh\n# fake quint binary payload for signal cancel tests\nexit 0\n"
    eval_tar = _build_tar_gz({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    jre_tar = _build_tar_gz({"jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)})
    apalache_tar = _build_tar_gz({"apalache/bin/apalache-mc": (b"#!/bin/sh\nexit 0\n", 0o755)})

    quint_pin = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url="https://downloads.example.invalid/v0.35.0/quint-linux-amd64",
        sha256=hashlib.sha256(quint_bytes).hexdigest(),
        filename="quint-linux-amd64",
    )
    eval_pin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://downloads.example.invalid/eval/v0.8.0/quint_evaluator.tar.gz",
        sha256=hashlib.sha256(eval_tar).hexdigest(),
        filename="quint_evaluator.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    jre_pin = ArtifactPin(
        name="jre",
        version="jdk-21.0.13.1+2",
        platform=Platform.LINUX_X86_64,
        url="https://downloads.example.invalid/jre/jre.tar.gz",
        sha256=hashlib.sha256(jre_tar).hexdigest(),
        filename="jre.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("jre/bin/java"),),
    )
    apalache_pin = ArtifactPin(
        name="apalache",
        version="0.62.4",
        platform=None,
        url="https://downloads.example.invalid/apalache/apalache.tgz",
        sha256=hashlib.sha256(apalache_tar).hexdigest(),
        filename="apalache.tgz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("apalache/bin/apalache-mc"),),
    )
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={Platform.LINUX_X86_64: quint_pin},
        evaluator_version="v0.8.0",
        evaluator={Platform.LINUX_X86_64: eval_pin},
        jre={Platform.LINUX_X86_64: jre_pin},
        apalache=apalache_pin,
    )
    payloads = {
        quint_pin.url: quint_bytes,
        eval_pin.url: eval_tar,
        jre_pin.url: jre_tar,
        apalache_pin.url: apalache_tar,
    }
    return pins, payloads


def _make_project(project_dir: Path) -> Path:
    specs_dir = project_dir / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    (specs_dir / "counter.qnt").write_text(
        "module counter {\n"
        "  var count: int\n"
        "  action init = count' = 0\n"
        "  action step = count' = count + 1\n"
        "  val non_negative = count >= 0\n"
        "  val canary_moves = count == 0\n"
        "}\n",
        encoding="utf-8",
    )
    (project_dir / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 3\ninvariants = ["non_negative"]\ncanary = "canary_moves"\n',
        encoding="utf-8",
    )
    return project_dir


def _holder_script(lock_path: Path, ready_file: Path) -> str:
    """Return a tiny child Python snippet that holds an exclusive flock until killed."""
    return (
        "import fcntl, os, pathlib, time; "
        f"fd = os.open({str(lock_path)!r}, os.O_CREAT | os.O_RDWR, 0o644); "
        "fcntl.flock(fd, fcntl.LOCK_EX); "
        f"pathlib.Path({str(ready_file)!r}).write_text('held\\n', encoding='utf-8'); "
        "time.sleep(60)"
    )


def _driver_pins_lines(quint_pin: ArtifactPin) -> list[str]:
    """Return child-driver lines constructing a test PinSet matching `quint_pin`."""
    return [
        "q_pin = ArtifactPin(",
        f"    'quint', '0.35.0', Platform.LINUX_X86_64, {quint_pin.url!r},",
        f"    {quint_pin.sha256!r}, 'quint-linux-amd64',",
        ")",
        "e_pin = ArtifactPin(",
        "    'rust-evaluator', 'v0.8.0', Platform.LINUX_X86_64, 'https://ex.invalid/e',",
        "    '0' * 64, 'e.tgz', kind=ArtifactKind.ARCHIVE,",
        "    required_executables=(pathlib.Path('quint_evaluator'),),",
        ")",
        "j_pin = ArtifactPin(",
        "    'jre', 'jdk-21.0.13.1+2', Platform.LINUX_X86_64, 'https://ex.invalid/j',",
        "    '0' * 64, 'j.tgz', kind=ArtifactKind.ARCHIVE,",
        "    required_executables=(pathlib.Path('jre/bin/java'),),",
        ")",
        "a_pin = ArtifactPin(",
        "    'apalache', '0.62.4', None, 'https://ex.invalid/a', '0' * 64, 'a.tgz',",
        "    kind=ArtifactKind.ARCHIVE,",
        "    required_executables=(pathlib.Path('apalache/bin/apalache-mc'),),",
        ")",
        "pins = PinSet.create(",
        "    quint_version='0.35.0', quint={Platform.LINUX_X86_64: q_pin},",
        "    evaluator_version='v0.8.0', evaluator={Platform.LINUX_X86_64: e_pin},",
        "    jre={Platform.LINUX_X86_64: j_pin}, apalache=a_pin,",
        ")",
    ]


def _cli_subprocess_env() -> dict[str, str]:
    return {
        **os.environ,
        "_TYPER_FORCE_DISABLE_TERMINAL": "1",
        "COLUMNS": "200",
        "TERMINAL_WIDTH": "200",
    }


def _assert_lock_still_held(lock_path: Path, flock_fn: Callable[[int, int], None]) -> None:
    """Assert another process still holds the exclusive `flock` on `lock_path`."""
    probe_fd = os.open(lock_path, os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            flock_fn(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe_fd)


def _build_command_body(
    cmd: CommandName,
    *,
    project: Path,
    runtime: Runtime,
    receipt_path: Path,
) -> tuple[Callable[[CommandContext], Awaitable[object]], str, int | None]:
    """Build the exact async command body, label, and cancel exit code for `cmd`."""
    if cmd == "check":

        async def _check_body(ctx: CommandContext) -> None:
            report = await run_check(project, runtime)
            await ctx.settle_signals()
            cli_module._emit_check_report(report)  # noqa: SLF001  Production check renderer.

        return _check_body, "Check", None

    if cmd == "quint":

        async def _quint_body(ctx: CommandContext) -> int:
            exit_code = await run_quint(project, ["--version"], runtime, command_context=ctx)
            await ctx.settle_signals()
            return exit_code

        return _quint_body, "Quint", None

    parsed_part = VerifyPart(index=1, total=1) if cmd == "verify_part" else None
    receipt = receipt_path if cmd == "verify_part" else None
    receipt_state = cli_module._VerifyReceiptState()  # noqa: SLF001  Production receipt state.
    body = functools.partial(
        cli_module._verify_command_body,  # noqa: SLF001  Production verify command body.
        cwd=project,
        parsed_part=parsed_part,
        receipt=receipt,
        receipt_state=receipt_state,
    )
    return body, "Verification", VERIFY_EXIT_TOOL_ERROR


def _assert_cancelled_outcome(
    *,
    exc: CommandCancelledError,
    sig: signal.Signals,
    label: str,
    cancel_exit_code: int | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected_exit = SIGNAL_EXIT_OFFSET + int(sig) if cancel_exit_code is None else cancel_exit_code
    assert exc.sig is sig
    assert str(exc) == f"{label} interrupted by {sig.name}."
    with pytest.raises(typer.Exit) as exit_info:
        cli_module.handle_command_cancelled(exc, cancel_exit_code=cancel_exit_code)
    assert exit_info.value.exit_code == expected_exit
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: {label} interrupted by {sig.name}.\n"


async def _run_and_signal_on_event(
    body: Callable[[CommandContext], Awaitable[object]],
    *,
    label: str,
    ready: anyio.Event,
    sig: signal.Signals,
    post_ready_delay: float = 0.0,
) -> tuple[CommandCancelledError, float]:
    """Run `run_command_async(body)`, send one `sig` once `ready` sets, return `(exc, elapsed)`."""
    caught: CommandCancelledError | None = None
    started_at = anyio.current_time()
    async with anyio.create_task_group() as tg:

        async def _send_one_signal() -> None:
            await ready.wait()
            if post_ready_delay > 0:
                await anyio.sleep(post_ready_delay)
            os.kill(os.getpid(), sig)

        tg.start_soon(_send_one_signal)
        with anyio.fail_after(PROMPT_CANCEL_BOUND_SECONDS):
            try:
                await cli_module.run_command_async(body, command_label=label)
            except CommandCancelledError as exc:
                caught = exc

    elapsed = anyio.current_time() - started_at
    assert caught is not None
    return caught, elapsed


# ---------------------------------------------------------------------------
# 1. Real SIGINT / SIGTERM / SIGHUP during a slow HttpxDownloader download
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("cmd", ["check", "quint", "verify", "verify_part"])
@pytest.mark.parametrize("sig", ALL_SIGNALS)
async def test_signal_cancels_command_blocked_on_slow_download_without_second_signal(  # noqa: PLR0913, PLR0917  Pytest fixtures + parametrize axes.
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    httpx2_mock: respx.Router,
    cmd: CommandName,
    sig: signal.Signals,
) -> None:
    """One SIGINT/SIGTERM/SIGHUP ends check/quint/verify/verify --part promptly mid-download."""
    project = _make_project(tmp_path / f"proj-{cmd}-{sig.name}")
    cache_dir = tmp_path / f"cache-{cmd}-{sig.name}"
    receipt_path = tmp_path / f"receipt-{cmd}-{sig.name}.json"
    pins, payloads = _make_pins()
    quint_pin = pins.quint_for(Platform.LINUX_X86_64)
    quint_bytes = payloads[quint_pin.url]

    first_chunk_sent = anyio.Event()
    stream_closed = False

    async def _slow_stream() -> AsyncIterator[bytes]:
        nonlocal stream_closed
        try:
            yield quint_bytes[:SMALL_CHUNK]
            first_chunk_sent.set()
            await anyio.sleep(60)
            yield quint_bytes[SMALL_CHUNK:]
        finally:
            stream_closed = True

    httpx2_mock.get(quint_pin.url).respond(200, content=_slow_stream())

    runner = FakeAsyncProcessRunner()
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=cache_dir,
        downloader=HttpxDownloader(chunk_size=SMALL_CHUNK),
        process_runner=FakeProcessRunner(),
        async_process_runner=runner,
        pins=pins,
        port_allocator=FakePortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    body, label, cancel_exit_code = _build_command_body(
        cmd,
        project=project,
        runtime=runtime,
        receipt_path=receipt_path,
    )

    caught, elapsed = await _run_and_signal_on_event(
        body,
        label=label,
        ready=first_chunk_sent,
        sig=sig,
        post_ready_delay=0.01,
    )
    assert elapsed < PROMPT_CANCEL_BOUND_SECONDS
    _assert_cancelled_outcome(
        exc=caught,
        sig=sig,
        label=label,
        cancel_exit_code=cancel_exit_code,
        capsys=capsys,
    )
    assert stream_closed is True
    assert runner.calls == []
    assert runner.started_calls == []
    cache = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    assert await cache.inspect(quint_pin) == CacheInspection(state=CacheState.MISSING)
    assert _dir_entries(cache_dir / "staging") == []
    assert not receipt_path.exists()


# ---------------------------------------------------------------------------
# 2. Real SIGINT / SIGTERM / SIGHUP waiting for a cross-process artifact lock
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("cmd", ["check", "quint", "verify", "verify_part"])
async def test_signal_cancels_command_waiting_for_cross_process_artifact_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmd: CommandName,
) -> None:
    """One SIGINT/SIGTERM/SIGHUP ends commands promptly while another process holds flock."""
    project = _make_project(tmp_path / f"lock-proj-{cmd}")
    cache_dir = tmp_path / f"lock-cache-{cmd}"
    pins, payloads = _make_pins()
    quint_pin = pins.quint_for(Platform.LINUX_X86_64)

    locks_dir = cache_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{quint_pin.name}-{quint_pin.sha256}"
    ready_file = tmp_path / f"holder-ready-{cmd}.txt"
    real_flock = fcntl.flock
    holder_runner = AsyncProcessRunner(terminate_grace_seconds=0.2, drain_timeout_seconds=0.2)

    async with holder_runner.start(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", _holder_script(lock_path, ready_file)),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    ):
        await _wait_for_file(ready_file)
        for sig in ALL_SIGNALS:
            contended = anyio.Event()

            def _observing_flock(
                fd: int,
                operation: int,
                *,
                event: anyio.Event = contended,
            ) -> None:
                try:
                    real_flock(fd, operation)
                except BlockingIOError:
                    event.set()
                    raise

            receipt_path = tmp_path / f"lock-receipt-{cmd}-{sig.name}.json"
            downloader = FakeDownloader(payloads)
            runner = FakeAsyncProcessRunner()
            runtime = Runtime(
                platform=Platform.LINUX_X86_64,
                cache_dir=cache_dir,
                downloader=downloader,
                process_runner=FakeProcessRunner(),
                async_process_runner=runner,
                pins=pins,
                port_allocator=FakePortAllocator(),
            )
            body, label, cancel_exit_code = _build_command_body(
                cmd,
                project=project,
                runtime=runtime,
                receipt_path=receipt_path,
            )

            with monkeypatch.context() as mp:
                mp.setattr(cli_module, "_build_runtime", lambda rt=runtime: rt)
                mp.setattr(fcntl, "flock", _observing_flock)
                caught, elapsed = await _run_and_signal_on_event(
                    body,
                    label=label,
                    ready=contended,
                    sig=sig,
                )

            assert elapsed < PROMPT_CANCEL_BOUND_SECONDS
            _assert_cancelled_outcome(
                exc=caught,
                sig=sig,
                label=label,
                cancel_exit_code=cancel_exit_code,
                capsys=capsys,
            )
            assert downloader.calls == []
            assert runner.calls == []
            assert runner.started_calls == []
            assert not receipt_path.exists()
            _assert_lock_still_held(lock_path, real_flock)


# ---------------------------------------------------------------------------
# 3. `smolquint doctor`: unblocked by locks & prompt cancel on SIGINT/TERM/HUP
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_doctor_does_not_block_on_cross_process_artifact_lock_and_cancels_promptly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`doctor` stays read-only with held locks and cancels promptly on SIGINT/SIGTERM/SIGHUP."""
    cache_dir = tmp_path / "doctor-cache"
    pins, _payloads = _make_pins()
    quint_pin = pins.quint_for(Platform.LINUX_X86_64)
    locks_dir = cache_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{quint_pin.name}-{quint_pin.sha256}"
    ready_file = tmp_path / "doctor-holder-ready.txt"
    holder_runner = AsyncProcessRunner(terminate_grace_seconds=0.2, drain_timeout_seconds=0.2)

    async with holder_runner.start(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", _holder_script(lock_path, ready_file)),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    ):
        await _wait_for_file(ready_file)
        runtime = DoctorRuntime(
            host=HostPlatform.from_platform(Platform.LINUX_X86_64),
            cache_dir=cache_dir,
            virtualization_probe=FakeVirtualizationProbe(available=False),
            pins=pins,
        )
        with anyio.fail_after(PROMPT_CANCEL_BOUND_SECONDS):
            report = await run_doctor(runtime)
        assert report.has_errors is False
        assert [t.name for t in report.tools] == ["quint", "rust-evaluator", "jre", "apalache"]

    for sig in ALL_SIGNALS:
        inspect_entered = anyio.Event()
        echoed: list[str] = []

        async def _slow_inspect(
            self: ToolCache,
            pin: ArtifactPin,
            *,
            event: anyio.Event = inspect_entered,
        ) -> CacheInspection:
            del self, pin
            event.set()
            await anyio.sleep(60)
            return CacheInspection(state=CacheState.MISSING)  # pragma: no cover

        doctor_rt = DoctorRuntime(
            host=HostPlatform.from_platform(Platform.LINUX_X86_64),
            cache_dir=cache_dir,
            virtualization_probe=FakeVirtualizationProbe(available=False),
            pins=pins,
        )
        with monkeypatch.context() as mp:
            mp.setattr(ToolCache, "inspect", _slow_inspect)
            mp.setattr(cli_module, "_build_doctor_runtime", lambda rt=doctor_rt: rt)
            mp.setattr(typer, "echo", lambda msg, buf=echoed, **_kw: buf.append(str(msg)))
            caught, elapsed = await _run_and_signal_on_event(
                functools.partial(
                    cli_module._doctor_command_body,  # noqa: SLF001  Production doctor body.
                    json_output=False,
                ),
                label="Doctor",
                ready=inspect_entered,
                sig=sig,
            )

        assert elapsed < PROMPT_CANCEL_BOUND_SECONDS
        assert echoed == []
        _assert_cancelled_outcome(
            exc=caught,
            sig=sig,
            label="Doctor",
            cancel_exit_code=None,
            capsys=capsys,
        )


# ---------------------------------------------------------------------------
# 4. Real OS subprocess CLI end-to-end signal checks (single signal, no wait)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cli_subprocesses_cancel_promptly_on_single_signal_while_waiting_on_lock(
    tmp_path: Path,
) -> None:
    """Real `check`/`quint`/`verify`/`verify --part` CLIs exit promptly on ONE signal on flock."""
    cases: tuple[tuple[str, list[str], signal.Signals, int, str], ...] = (
        (
            "check",
            ["check"],
            signal.SIGTERM,
            SIGNAL_EXIT_OFFSET + int(signal.SIGTERM),
            "Check interrupted by SIGTERM.",
        ),
        (
            "quint",
            ["quint", "--version"],
            signal.SIGINT,
            SIGNAL_EXIT_OFFSET + int(signal.SIGINT),
            "Quint interrupted by SIGINT.",
        ),
        (
            "verify",
            ["verify"],
            signal.SIGHUP,
            VERIFY_EXIT_TOOL_ERROR,
            "Verification interrupted by SIGHUP.",
        ),
        (
            "verify-part",
            ["verify", "--part", "1/1", "--receipt"],
            signal.SIGTERM,
            VERIFY_EXIT_TOOL_ERROR,
            "Verification interrupted by SIGTERM.",
        ),
    )
    cache_dir = tmp_path / "shared-lock-cache"
    pins, _payloads = _make_pins()
    quint_pin = pins.quint_for(Platform.LINUX_X86_64)
    locks_dir = cache_dir / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{quint_pin.name}-{quint_pin.sha256}"
    holder_ready = tmp_path / "shared-holder-ready.txt"
    outer = AsyncProcessRunner(terminate_grace_seconds=0.3, drain_timeout_seconds=0.3)

    async def _run_case(
        label: str,
        cli_args: list[str],
        sig: signal.Signals,
        expected_exit: int,
        expected_stderr: str,
    ) -> None:
        project = _make_project(tmp_path / f"sub-lock-{label}")
        receipt_path = tmp_path / f"sub-receipt-{label}.json"
        cli_waiting = tmp_path / f"sub-waiting-{label}.txt"
        full_args = [*cli_args, str(receipt_path)] if "--receipt" in cli_args else list(cli_args)
        driver_script = "\n".join(
            [
                "import fcntl, os, pathlib",
                "import smolquint.cli as cli_module",
                "from smolquint.async_process import AsyncProcessRunner",
                "from smolquint.fakes import FakeDownloader, FakePortAllocator, FakeProcessRunner",
                "from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform",
                "from smolquint.workflows import Runtime",
                f"os.chdir({str(project)!r})",
                "real_flock = fcntl.flock",
                "notified = False",
                "def _hook_flock(fd, op):",
                "    global notified",
                "    try:",
                "        return real_flock(fd, op)",
                "    except BlockingIOError:",
                "        if not notified:",
                "            notified = True",
                f"            wait_file = pathlib.Path({str(cli_waiting)!r})",
                "            wait_file.write_text('w\\n', encoding='utf-8')",
                "        raise",
                "fcntl.flock = _hook_flock",
                *_driver_pins_lines(quint_pin),
                "rt = Runtime(",
                "    platform=Platform.LINUX_X86_64,",
                f"    cache_dir=pathlib.Path({str(cache_dir)!r}),",
                "    downloader=FakeDownloader(),",
                "    process_runner=FakeProcessRunner(),",
                "    async_process_runner=AsyncProcessRunner(),",
                "    pins=pins,",
                "    port_allocator=FakePortAllocator(),",
                ")",
                "cli_module._build_runtime = lambda: rt",
                f"cli_module.app({full_args!r}, prog_name='smolquint')",
            ]
        )
        async with outer.start(
            ProcessRequest(
                argv=(sys.executable, "-c", driver_script),
                cwd=project,
                env=_cli_subprocess_env(),
            )
        ) as cli_proc:
            await _wait_for_file(cli_waiting)
            sent_at = anyio.current_time()
            os.kill(cli_proc.pid, sig)
            with anyio.fail_after(PROMPT_CANCEL_BOUND_SECONDS):
                rc = await cli_proc.wait()
            result = await cli_proc.terminate()

        assert anyio.current_time() - sent_at < PROMPT_CANCEL_BOUND_SECONDS
        assert rc == expected_exit, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        assert result.stdout == ""
        assert result.stderr == f"Error: {expected_stderr}\n"
        assert not receipt_path.exists()

    async with outer.start(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", _holder_script(lock_path, holder_ready)),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    ):
        await _wait_for_file(holder_ready)
        async with anyio.create_task_group() as tg:
            for case in cases:
                tg.start_soon(_run_case, *case)
        _assert_lock_still_held(lock_path, fcntl.flock)


@pytest.mark.anyio
async def test_cli_subprocess_cancels_promptly_on_single_signal_during_slow_download(
    tmp_path: Path,
) -> None:
    """Real `smolquint verify --part` CLI exits promptly on ONE SIGINT mid-download."""
    project = _make_project(tmp_path / "sub-dl-proj")
    cache_dir = tmp_path / "sub-dl-cache"
    receipt_path = tmp_path / "sub-dl-receipt.json"
    dl_ready = tmp_path / "sub-dl-ready.txt"
    pins, _payloads = _make_pins()
    quint_pin = pins.quint_for(Platform.LINUX_X86_64)

    driver_script = "\n".join(
        [
            "import anyio, os, pathlib, respx",
            "import pytest_httpx2",
            "import smolquint.cli as cli_module",
            "from smolquint.async_process import AsyncProcessRunner",
            "from smolquint.download import HttpxDownloader",
            "from smolquint.fakes import FakePortAllocator, FakeProcessRunner",
            "from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform",
            "from smolquint.workflows import Runtime",
            f"os.chdir({str(project)!r})",
            "async def _slow_chunks():",
            "    yield b'partial-bytes-0123456789'",
            f"    pathlib.Path({str(dl_ready)!r}).write_text('streaming\\n', encoding='utf-8')",
            "    await anyio.sleep(60)",
            *_driver_pins_lines(quint_pin),
            "rt = Runtime(",
            "    platform=Platform.LINUX_X86_64,",
            f"    cache_dir=pathlib.Path({str(cache_dir)!r}),",
            "    downloader=HttpxDownloader(chunk_size=16),",
            "    process_runner=FakeProcessRunner(),",
            "    async_process_runner=AsyncProcessRunner(),",
            "    pins=pins,",
            "    port_allocator=FakePortAllocator(),",
            ")",
            "cli_module._build_runtime = lambda: rt",
            f"args = ['verify', '--part', '1/1', '--receipt', {str(receipt_path)!r}]",
            "with respx.mock(using='httpcore2') as mock:",
            f"    mock.get({quint_pin.url!r}).respond(200, content=_slow_chunks())",
            "    cli_module.app(args, prog_name='smolquint')",
        ]
    )

    outer = AsyncProcessRunner(terminate_grace_seconds=0.3, drain_timeout_seconds=0.3)
    async with outer.start(
        ProcessRequest(
            argv=(sys.executable, "-c", driver_script),
            cwd=project,
            env=_cli_subprocess_env(),
        )
    ) as cli_proc:
        await _wait_for_file(dl_ready)
        sent_at = anyio.current_time()
        os.kill(cli_proc.pid, signal.SIGINT)
        with anyio.fail_after(PROMPT_CANCEL_BOUND_SECONDS):
            rc = await cli_proc.wait()
        result = await cli_proc.terminate()

    assert anyio.current_time() - sent_at < PROMPT_CANCEL_BOUND_SECONDS
    assert rc == VERIFY_EXIT_TOOL_ERROR, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
    assert result.stdout == ""
    assert result.stderr == "Error: Verification interrupted by SIGINT.\n"
    assert not receipt_path.exists()
    cache = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader())
    assert await cache.inspect(quint_pin) == CacheInspection(state=CacheState.MISSING)
    assert _dir_entries(cache_dir / "staging") == []


@pytest.mark.anyio
async def test_cli_doctor_subprocess_cancels_promptly_on_single_signal_during_inspect(
    tmp_path: Path,
) -> None:
    """Real `smolquint doctor` CLI subprocess exits promptly on ONE SIGTERM during inspection."""
    ready_file = tmp_path / "doctor-sub-ready.txt"
    cache_dir = tmp_path / "doctor-sub-cache"
    driver_script = "\n".join(
        [
            "import anyio, pathlib",
            "import smolquint.cli as cli_module",
            "from smolquint.cache import CacheInspection, CacheState, ToolCache",
            "from smolquint.doctor import DoctorRuntime",
            "from smolquint.fakes import FakeVirtualizationProbe",
            "from smolquint.pins import SHIPPED_PINS, HostPlatform, Platform",
            "async def _slow_inspect(self, pin):",
            f"    pathlib.Path({str(ready_file)!r}).write_text('inspecting\\n', encoding='utf-8')",
            "    await anyio.sleep(60)",
            "    return CacheInspection(state=CacheState.MISSING)",
            "ToolCache.inspect = _slow_inspect",
            "rt = DoctorRuntime(",
            "    host=HostPlatform.from_platform(Platform.LINUX_X86_64),",
            f"    cache_dir=pathlib.Path({str(cache_dir)!r}),",
            "    virtualization_probe=FakeVirtualizationProbe(available=False),",
            "    pins=SHIPPED_PINS,",
            ")",
            "cli_module._build_doctor_runtime = lambda: rt",
            "cli_module.app(['doctor'], prog_name='smolquint')",
        ]
    )

    outer = AsyncProcessRunner(terminate_grace_seconds=0.3, drain_timeout_seconds=0.3)
    async with outer.start(
        ProcessRequest(
            argv=(sys.executable, "-c", driver_script),
            cwd=tmp_path,
            env=_cli_subprocess_env(),
        )
    ) as cli_proc:
        await _wait_for_file(ready_file)
        sent_at = anyio.current_time()
        os.kill(cli_proc.pid, signal.SIGTERM)
        with anyio.fail_after(PROMPT_CANCEL_BOUND_SECONDS):
            rc = await cli_proc.wait()
        result = await cli_proc.terminate()

    assert anyio.current_time() - sent_at < PROMPT_CANCEL_BOUND_SECONDS
    assert rc == SIGNAL_EXIT_OFFSET + int(signal.SIGTERM), result.stderr
    assert result.stdout == ""
    assert result.stderr == "Error: Doctor interrupted by SIGTERM.\n"
