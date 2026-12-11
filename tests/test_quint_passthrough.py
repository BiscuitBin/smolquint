# Copyright 2026 Steven Cutting
"""Dual-backend real-process and real-signal tests for `smolquint quint` passthrough."""

import contextlib
import gzip
import hashlib
import io
import os
import select
import signal
import sys
import tarfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
import typer

import smolquint.cli as cli_module
from smolquint.async_process import AsyncManagedProcess, AsyncProcessRunner
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME
from smolquint.errors import DownloadError, ToolExecutionError
from smolquint.fakes import (
    FakeAsyncManagedProcess,
    FakeAsyncProcessRunner,
    FakeDownloader,
    FakeProcessRunner,
)
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest, ProcessResult
from smolquint.quint import QuintToolchain, run_quint_passthrough
from smolquint.workflows import Runtime, run_quint

SIGNAL_EXIT_OFFSET = 128
EXPECTED_TWO_PIDS = 2
TRAPPED_EXIT_CODE = 42
CLI_RAW_EXIT_CODE = 19


def _build_deterministic_evaluator_tar(binary_bytes: bytes = b"#!/bin/sh\nexit 0\n") -> bytes:
    """Build a deterministic `.tar.gz` (gzip `mtime=0`) matching test fixture SHA stability."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        info = tarfile.TarInfo(name="quint_evaluator")
        info.type = tarfile.REGTYPE
        info.mode = 0o755
        info.size = len(binary_bytes)
        tf.addfile(info, io.BytesIO(binary_bytes))
    return buf.getvalue()


def _make_pins(quint_bytes: bytes, evaluator_tar: bytes) -> PinSet:
    quint_sha = hashlib.sha256(quint_bytes).hexdigest()
    eval_sha = hashlib.sha256(evaluator_tar).hexdigest()
    linux_quint = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/v0.35.0/quint-linux-amd64",
        sha256=quint_sha,
        filename="quint-linux-amd64",
    )
    darwin_quint = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/v0.35.0/quint-macos-arm64",
        sha256=quint_sha,
        filename="quint-macos-arm64",
    )
    linux_eval = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-linux.tar.gz",
        sha256=eval_sha,
        filename="quint_evaluator-linux.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    darwin_eval = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-darwin.tar.gz",
        sha256=eval_sha,
        filename="quint_evaluator-darwin.tar.gz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    return PinSet.create(
        quint_version="0.35.0",
        quint={Platform.LINUX_X86_64: linux_quint, Platform.DARWIN_ARM64: darwin_quint},
        evaluator_version="v0.8.0",
        evaluator={Platform.LINUX_X86_64: linux_eval, Platform.DARWIN_ARM64: darwin_eval},
    )


def _read_nonempty_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


async def _wait_for_file(path: Path, *, timeout_seconds: float = 10.0) -> str:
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


def _subprocess_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "NO_COLOR": "1",
        "_TYPER_FORCE_DISABLE_TERMINAL": "1",
        "COLUMNS": "200",
        "TERMINAL_WIDTH": "200",
    }


def _build_driver_setup(
    *,
    project: Path,
    cache_dir: Path,
    fake_quint: bytes,
    eval_tar: bytes,
    terminate_grace_seconds: float = 0.15,
) -> list[str]:
    quint_sha = hashlib.sha256(fake_quint).hexdigest()
    eval_sha = hashlib.sha256(eval_tar).hexdigest()
    return [
        "import os, pathlib, signal, sys",
        "import smolquint.cli as cli_module",
        "from smolquint.async_process import AsyncProcessRunner",
        "from smolquint.fakes import FakeDownloader, FakeProcessRunner",
        "from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform",
        "from smolquint.workflows import Runtime, run_quint",
        f"os.chdir({str(project)!r})",
        f"q_bytes = {fake_quint!r}",
        f"e_bytes = {eval_tar!r}",
        (
            "q_pin = ArtifactPin('quint', '0.35.0', Platform.LINUX_X86_64, "
            f"'https://ex.invalid/q', {quint_sha!r}, 'quint')"
        ),
        (
            "e_pin = ArtifactPin('rust-evaluator', 'v0.8.0', Platform.LINUX_X86_64, "
            f"'https://ex.invalid/e', {eval_sha!r}, 'eval.tar.gz', "
            "kind=ArtifactKind.ARCHIVE, "
            "required_executables=(pathlib.Path('quint_evaluator'),))"
        ),
        "pins = PinSet.create(",
        "    quint_version='0.35.0', quint={Platform.LINUX_X86_64: q_pin},",
        "    evaluator_version='v0.8.0', evaluator={Platform.LINUX_X86_64: e_pin},",
        ")",
        "rt = Runtime(",
        "    platform=Platform.LINUX_X86_64,",
        f"    cache_dir=pathlib.Path({str(cache_dir)!r}),",
        "    downloader=FakeDownloader({q_pin.url: q_bytes, e_pin.url: e_bytes}),",
        "    process_runner=FakeProcessRunner(),",
        (
            "    async_process_runner=AsyncProcessRunner("
            f"terminate_grace_seconds={terminate_grace_seconds!r}),"
        ),
        "    pins=pins,",
        ")",
        "cli_module._build_runtime = lambda: rt",
    ]


def _untrapped_child_with_grandchild_script(
    ready_file: Path,
    *,
    grandchild_ignores_sigterm: bool = False,
) -> bytes:
    """Build a fake `quint` that waits until its grandchild is initialized before signalling."""
    grand_ready = ready_file.with_suffix(".grand-ready")
    grandchild_lines = ["import os, pathlib, signal, time"]
    if grandchild_ignores_sigterm:
        grandchild_lines.append("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
    else:
        grandchild_lines.extend(
            [
                "signal.signal(signal.SIGINT, signal.SIG_DFL)",
                "signal.signal(signal.SIGTERM, signal.SIG_DFL)",
                "signal.signal(signal.SIGHUP, signal.SIG_DFL)",
            ]
        )
    grandchild_lines.extend(
        [
            f"g_ready = pathlib.Path({str(grand_ready)!r})",
            "g_tmp = g_ready.with_suffix('.gtmp')",
            "g_tmp.write_text(str(os.getpid()), encoding='utf-8')",
            "g_tmp.replace(g_ready)",
            "while True:",
            "    time.sleep(60)",
        ]
    )
    grandchild_code = "\n".join(grandchild_lines)

    script = "\n".join(
        [
            f"#!{sys.executable}",
            "import os, pathlib, signal, subprocess, sys, time",
            "signal.signal(signal.SIGINT, signal.SIG_DFL)",
            "signal.signal(signal.SIGTERM, signal.SIG_DFL)",
            "signal.signal(signal.SIGHUP, signal.SIG_DFL)",
            f"grand = subprocess.Popen([sys.executable, '-I', '-c', {grandchild_code!r}])",
            f"g_ready = pathlib.Path({str(grand_ready)!r})",
            "deadline = time.monotonic() + 10.0",
            "while not g_ready.is_file() and time.monotonic() < deadline:",
            "    time.sleep(0.01)",
            f"ready = pathlib.Path({str(ready_file)!r})",
            "tmp = ready.with_suffix('.tmp')",
            "tmp.write_text(f'{os.getpid()}\\n{grand.pid}\\n', encoding='utf-8')",
            "tmp.replace(ready)",
            "while True:",
            "    time.sleep(60)",
        ]
    )
    return (script + "\n").encode()


def _wait_fd_byte(fd: int, *, timeout_seconds: float = 5.0) -> bytes:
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


@dataclass
class _BlockingDownloadState:
    started: bool = False
    finished: bool = False
    borrowed_tokens: int = 0


class _BlockingCacheDownloader:
    """Fake downloader blocking on a pipe so tests can observe worker-thread cancellation."""

    def __init__(
        self,
        *,
        pins: PinSet,
        payloads: tuple[bytes, bytes],
        runner: FakeAsyncProcessRunner,
        pipes: tuple[int, int],
    ) -> None:
        self._quint_url = pins.quint_for(Platform.LINUX_X86_64).url
        self._eval_url = pins.evaluator_for(Platform.LINUX_X86_64).url
        self._quint_bytes, self._eval_tar = payloads
        self._runner = runner
        self._started_w, self._release_r = pipes
        self._state = _BlockingDownloadState()

    def is_started(self) -> bool:
        return self._state.started

    def is_finished(self) -> bool:
        return self._state.finished

    def borrowed_tokens(self) -> int:
        return self._state.borrowed_tokens

    def download(self, url: str, destination: Path) -> None:
        if url == self._quint_url:
            self._state.started = True
            self._state.borrowed_tokens = self._runner.thread_limiter().borrowed_tokens
            os.write(self._started_w, b"1")
            ready, _, _ = select.select([self._release_r], [], [], 5.0)
            if not ready:
                msg = "Timed out waiting for test to release blocking cache downloader"
                raise DownloadError(msg)
            os.read(self._release_r, 1)
            destination.write_bytes(self._quint_bytes)
            self._state.finished = True
            return
        if url == self._eval_url:
            destination.write_bytes(self._eval_tar)
            return
        msg = f"Unexpected URL: {url}"
        raise DownloadError(msg)


def _setup_blocking_cache_runtime(
    tmp_path: Path,
) -> tuple[
    Path,
    Runtime,
    _BlockingCacheDownloader,
    FakeAsyncProcessRunner,
    tuple[int, int, int, int],
]:
    project = tmp_path / "cache-bridge-project"
    project.mkdir()
    quint_bytes = b"#!/bin/sh\nexit 0\n"
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(quint_bytes, eval_tar)
    started_r, started_w = os.pipe()
    release_r, release_w = os.pipe()
    runner = FakeAsyncProcessRunner(
        start_handler=lambda req: FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr=""),
            stdio=req.stdio,
        ),
        thread_limiter_tokens=1,
    )
    downloader = _BlockingCacheDownloader(
        pins=pins,
        payloads=(quint_bytes, eval_tar),
        runner=runner,
        pipes=(started_w, release_r),
    )
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache-bridge-cache",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=runner,
        pins=pins,
    )
    return project, runtime, downloader, runner, (started_r, started_w, release_r, release_w)


# ---------------- Byte-for-byte CLI entrypoint & direct passthrough ---------


@pytest.mark.anyio
async def test_cli_quint_subprocess_passes_raw_bytes_and_exit_code_unchanged(
    tmp_path: Path,
) -> None:
    """Production `smolquint quint` CLI passes stdin/stdout/stderr raw bytes and exact exit."""
    project = tmp_path / "cli-raw-project"
    project.mkdir()
    (project / CONFIG_FILENAME).write_text('specs = ["specs/counter.qnt"]\n', encoding="utf-8")
    cache_dir = tmp_path / "cli-raw-cache"

    raw_stdin = b"\x00\x80\xff\xfe\r\nhello\rworld"
    raw_stderr = b"\xfe\x00raw-stderr\r\n"
    fake_quint = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "payload = sys.stdin.buffer.read()\n"
        "sys.stdout.buffer.write(b'|'.join(a.encode() for a in sys.argv[1:]) + b'::' + payload)\n"
        "sys.stdout.buffer.flush()\n"
        f"sys.stderr.buffer.write({raw_stderr!r})\n"
        "sys.stderr.buffer.flush()\n"
        f"sys.exit({CLI_RAW_EXIT_CODE})\n"
    ).encode()
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "cli_module.app(['quint', '--help', '--', 'raw.qnt'], prog_name='smolquint')",
    ]

    completed = await anyio.run_process(
        [sys.executable, "-c", "\n".join(driver_lines)],
        input=raw_stdin,
        cwd=project,
        env=_subprocess_env(),
        check=False,
    )

    assert completed.returncode == CLI_RAW_EXIT_CODE, completed.stderr
    assert completed.stdout == b"--help|--|raw.qnt::" + raw_stdin
    assert completed.stderr == raw_stderr


# ------------------- Real-signal forwarding on both backends ----------------


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_real_signal_forwarded_to_untrapped_child_group_exits_128_plus_sig_on_both_backends(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    """Real SIGINT/SIGTERM/SIGHUP forwards to child group and returns 128+sig on asyncio/trio."""
    project = tmp_path / f"sig-untrapped-{sig.name}"
    project.mkdir()
    ready_file = tmp_path / f"ready-untrapped-{sig.name}.pids"
    fake_quint = _untrapped_child_with_grandchild_script(
        ready_file,
        grandchild_ignores_sigterm=(sig is signal.SIGTERM),
    )
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(fake_quint, eval_tar)
    q_pin = pins.quint_for(Platform.LINUX_X86_64)
    e_pin = pins.evaluator_for(Platform.LINUX_X86_64)

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-untrapped-{sig.name}",
        downloader=FakeDownloader({q_pin.url: fake_quint, e_pin.url: eval_tar}),
        process_runner=FakeProcessRunner(),
        async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.15),
        pins=pins,
    )

    body_done = anyio.Event()
    exit_codes: list[int] = []

    async def _send_signal_once_ready() -> None:
        await _wait_for_file(ready_file, timeout_seconds=10.0)
        if not body_done.is_set():
            os.kill(os.getpid(), sig)

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_send_signal_once_ready)
            try:
                rc = await cli_module.run_command_async(
                    lambda ctx: run_quint(project, ["run"], runtime, command_context=ctx),
                    command_label="Quint",
                )
                exit_codes.append(rc)
            finally:
                body_done.set()

        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_TWO_PIDS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])
        assert exit_codes == [SIGNAL_EXIT_OFFSET + int(sig)]
    finally:
        _kill_fixture_group(ready_file)


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_real_signal_to_cli_quint_subprocess_forwards_and_exits_128_plus_sig_cleanly(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    """Real SIGINT/SIGTERM/SIGHUP to `smolquint quint` exits 128+sig with empty stderr."""
    project = tmp_path / f"cli-sig-{sig.name}"
    project.mkdir()
    ready_file = tmp_path / f"cli-sig-ready-{sig.name}.pids"
    cache_dir = tmp_path / f"cli-sig-cache-{sig.name}"

    fake_quint = _untrapped_child_with_grandchild_script(
        ready_file,
        grandchild_ignores_sigterm=(sig is signal.SIGTERM),
    )
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "cli_module.app(['quint', 'run'], prog_name='smolquint')",
    ]

    outer = AsyncProcessRunner(terminate_grace_seconds=0.5)
    try:
        async with outer.start(
            ProcessRequest(
                argv=(sys.executable, "-c", "\n".join(driver_lines)),
                cwd=project,
                env=_subprocess_env(),
            )
        ) as cli_proc:
            await _wait_for_file(ready_file, timeout_seconds=10.0)
            os.kill(cli_proc.pid, sig)
            with anyio.fail_after(10.0):
                rc = await cli_proc.wait()
            result = await cli_proc.terminate()

        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_TWO_PIDS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])

        assert rc == SIGNAL_EXIT_OFFSET + int(sig), (
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )
        assert result.stdout == ""
        assert result.stderr == ""
    finally:
        _kill_fixture_group(ready_file)


@pytest.mark.anyio
async def test_real_signal_forwarding_to_trapping_child_handles_multiple_signals_on_both_backends(
    tmp_path: Path,
    anyio_backend: str,
) -> None:
    """Trapping child receives multiple forwarded signals and exits with its custom exit code."""
    project = tmp_path / "trap-project"
    project.mkdir()
    cache_dir = tmp_path / "trap-cache"
    ready_file = tmp_path / "trap-ready"
    first_seen_file = tmp_path / "trap-first-seen"

    fake_quint = (
        f"#!{sys.executable}\n"
        "import pathlib, signal, sys, time\n"
        "got = []\n"
        f"first_seen = pathlib.Path({str(first_seen_file)!r})\n"
        "def _handle(signum, _frame):\n"
        "    got.append(signum)\n"
        "    if len(got) == 1:\n"
        "        tmp = first_seen.with_suffix('.tmp')\n"
        "        tmp.write_text(str(signum), encoding='utf-8')\n"
        "        tmp.replace(first_seen)\n"
        "signal.signal(signal.SIGINT, _handle)\n"
        "signal.signal(signal.SIGTERM, _handle)\n"
        f"ready = pathlib.Path({str(ready_file)!r})\n"
        "tmp_r = ready.with_suffix('.tmp')\n"
        "tmp_r.write_text('ready', encoding='utf-8')\n"
        "tmp_r.replace(ready)\n"
        "deadline = time.monotonic() + 10.0\n"
        "while len(got) < 2 and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "sys.stdout.buffer.write(f'trapped:{got}\\n'.encode('utf-8'))\n"
        "sys.stdout.buffer.flush()\n"
        f"sys.exit({TRAPPED_EXIT_CODE} if len(got) == 2 else 99)\n"
    ).encode()
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        "import anyio",
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "seen_host = []",
        "def host_handler(signum, _frame):",
        "    seen_host.append(signum)",
        "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):",
        "    signal.signal(sig, host_handler)",
        "async def _main() -> int:",
        "    return await cli_module.run_command_async(",
        (
            f"        lambda ctx: run_quint(pathlib.Path({str(project)!r}), ['repl'], rt, "
            "command_context=ctx),"
        ),
        "        command_label='Quint',",
        "    )",
        f"rc = anyio.run(_main, backend={anyio_backend!r})",
        "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):",
        "    assert signal.getsignal(sig) is host_handler, (sig, signal.getsignal(sig))",
        "sys.exit(rc)",
    ]

    outer = AsyncProcessRunner(terminate_grace_seconds=0.5)
    async with outer.start(
        ProcessRequest(
            argv=(sys.executable, "-c", "\n".join(driver_lines)),
            cwd=project,
            env=_subprocess_env(),
        )
    ) as driver_proc:
        await _wait_for_file(ready_file, timeout_seconds=10.0)
        os.kill(driver_proc.pid, signal.SIGINT)
        await _wait_for_file(first_seen_file, timeout_seconds=10.0)
        os.kill(driver_proc.pid, signal.SIGTERM)
        with anyio.fail_after(10.0):
            rc = await driver_proc.wait()
        result = await driver_proc.terminate()

    expected_stdout = f"trapped:{[int(signal.SIGINT), int(signal.SIGTERM)]}\n"
    assert rc == TRAPPED_EXIT_CODE, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
    assert result.stdout == expected_stdout
    assert result.stderr == ""


# ------------ Boundary races, inherited SIG_IGN, and host handlers ----------


@pytest.mark.anyio
async def test_late_signal_at_child_exit_does_not_corrupt_passthrough_exit_or_stderr(
    tmp_path: Path,
    anyio_backend: str,
) -> None:
    """A signal delivered right as the child exits is drained cleanly without wrapper stderr."""
    project = tmp_path / "late-exit-project"
    project.mkdir()
    cache_dir = tmp_path / "late-exit-cache"

    # Child writes stdout, ignores SIGTERM (so a fast forward cannot kill it before exit),
    # signals its parent (`smolquint`), and exits 0 — reproducing the exit-boundary race
    # where a signal is still queued in the receiver when `proc.wait()` returns.
    fake_quint = (
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "sys.stdout.write('clean-finish\\n')\n"
        "sys.stdout.flush()\n"
        "os.kill(os.getppid(), signal.SIGTERM)\n"
        "sys.exit(0)\n"
    ).encode()
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        "import anyio",
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "async def _main() -> int:",
        "    return await cli_module.run_command_async(",
        (
            f"        lambda ctx: run_quint(pathlib.Path({str(project)!r}), ['--version'], rt, "
            "command_context=ctx),"
        ),
        "        command_label='Quint',",
        "    )",
        f"sys.exit(anyio.run(_main, backend={anyio_backend!r}))",
    ]

    runner = AsyncProcessRunner(terminate_grace_seconds=0.5)
    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-c", "\n".join(driver_lines)),
            cwd=project,
            env=_subprocess_env(),
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
    assert result.stdout == "clean-finish\n"
    assert result.stderr == ""


@pytest.mark.anyio
async def test_inherited_sig_ign_and_embedded_host_handlers_preserved_for_cli_quint(
    tmp_path: Path,
) -> None:
    """`nohup` `SIG_IGN` on SIGHUP stays ignored and custom host handlers restore after `quint`."""
    project = tmp_path / "nohup-quint-project"
    project.mkdir()
    cache_dir = tmp_path / "nohup-quint-cache"
    ready_file = tmp_path / "nohup-quint-ready"
    release_file = tmp_path / "nohup-quint-release"

    fake_quint = (
        f"#!{sys.executable}\n"
        "import pathlib, signal, sys, time\n"
        "assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN\n"
        f"release = pathlib.Path({str(release_file)!r})\n"
        f"ready = pathlib.Path({str(ready_file)!r})\n"
        "tmp = ready.with_suffix('.tmp')\n"
        "tmp.write_text('ready', encoding='utf-8')\n"
        "tmp.replace(ready)\n"
        "deadline = time.monotonic() + 10.0\n"
        "while not release.is_file() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "sys.stdout.write('survived-sighup\\n')\n"
        "sys.stdout.flush()\n"
        "sys.exit(0 if release.is_file() else 99)\n"
    ).encode()
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "seen = []",
        "def host_handler(signum, _frame):",
        "    seen.append(signum)",
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)",
        "signal.signal(signal.SIGINT, host_handler)",
        "signal.signal(signal.SIGTERM, host_handler)",
        "cli_module.app(['quint', 'run'], prog_name='smolquint', standalone_mode=False)",
        "assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN",
        "assert signal.getsignal(signal.SIGINT) is host_handler",
        "assert signal.getsignal(signal.SIGTERM) is host_handler",
        "os.kill(os.getpid(), signal.SIGTERM)",
        "assert seen == [int(signal.SIGTERM)], seen",
    ]

    outer = AsyncProcessRunner(terminate_grace_seconds=0.5)
    async with outer.start(
        ProcessRequest(
            argv=(sys.executable, "-c", "\n".join(driver_lines)),
            cwd=project,
            env=_subprocess_env(),
        )
    ) as host_proc:
        await _wait_for_file(ready_file, timeout_seconds=10.0)
        os.kill(host_proc.pid, signal.SIGHUP)
        await anyio.sleep(0.05)
        release_file.write_text("go", encoding="utf-8")
        with anyio.fail_after(10.0):
            rc = await host_proc.wait()
        result = await host_proc.terminate()

    assert rc == 0, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
    assert result.stdout == "survived-sighup\n"
    assert result.stderr == ""


# ---- Pre-spawn signal cancellation, cache thread bridge, timeout, cancel ---


async def _run_heartbeat(stop: anyio.Event, counter: list[int]) -> None:
    while not stop.is_set():
        counter[0] += 1
        await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_duplicate_signals_on_untrapped_child_still_exit_128_plus_sig_with_empty_stderr(
    tmp_path: Path,
) -> None:
    """Rapid duplicate SIGTERMs during child exit never leak a wrapper error banner to stderr."""
    project = tmp_path / "dup-sig-project"
    project.mkdir()
    ready_file = tmp_path / "dup-sig-ready.pids"
    cache_dir = tmp_path / "dup-sig-cache"

    fake_quint = _untrapped_child_with_grandchild_script(
        ready_file,
        grandchild_ignores_sigterm=True,
    )
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "cli_module.app(['quint', 'run'], prog_name='smolquint')",
    ]

    outer = AsyncProcessRunner(terminate_grace_seconds=0.5)
    try:
        async with outer.start(
            ProcessRequest(
                argv=(sys.executable, "-c", "\n".join(driver_lines)),
                cwd=project,
                env=_subprocess_env(),
            )
        ) as cli_proc:
            await _wait_for_file(ready_file, timeout_seconds=10.0)
            os.kill(cli_proc.pid, signal.SIGTERM)
            await anyio.sleep(0.02)
            with contextlib.suppress(ProcessLookupError):
                os.kill(cli_proc.pid, signal.SIGTERM)
            with anyio.fail_after(10.0):
                rc = await cli_proc.wait()
            result = await cli_proc.terminate()

        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_TWO_PIDS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])
        assert rc == SIGNAL_EXIT_OFFSET + int(signal.SIGTERM), (
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )
        assert result.stdout == ""
        assert result.stderr == ""
    finally:
        _kill_fixture_group(ready_file)


@pytest.mark.anyio
async def test_quint_cache_offload_uses_runner_limiter_and_cancels_before_spawn(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`run_quint` offloads cache prep with the runner limiter and cancels cleanly before spawn."""
    project, runtime, downloader, runner, pipes = _setup_blocking_cache_runtime(tmp_path)
    started_r, _started_w, _release_r, release_w = pipes
    body_done = anyio.Event()
    stop_heartbeat = anyio.Event()
    heartbeat = [0]
    caught: list[CommandCancelledError] = []

    async def _run_quint_task() -> None:
        try:
            await cli_module.run_command_async(
                lambda ctx: run_quint(project, ["--version"], runtime, command_context=ctx),
                command_label="Quint",
            )
        except CommandCancelledError as exc:
            caught.append(exc)
        finally:
            body_done.set()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_heartbeat, stop_heartbeat, heartbeat)
            try:
                async with runner.thread_limiter():
                    tg.start_soon(_run_quint_task)
                    await anyio.sleep(0.05)
                    assert not downloader.is_started()

                await anyio.to_thread.run_sync(
                    _wait_fd_byte, started_r, limiter=anyio.CapacityLimiter(1)
                )
                assert (downloader.is_started(), downloader.borrowed_tokens()) == (True, 1)
                ticks_before = heartbeat[0]
                await anyio.sleep(0.05)
                assert heartbeat[0] > ticks_before

                os.kill(os.getpid(), signal.SIGTERM)
                await anyio.sleep(0.08)
                assert not downloader.is_finished()
                assert not body_done.is_set()

                os.write(release_w, b"1")
                await body_done.wait()
            finally:
                _write_byte_quietly(release_w)
                stop_heartbeat.set()
    finally:
        _close_fds(pipes)

    assert downloader.is_finished()
    assert runner.started_calls == []
    assert len(caught) == 1
    assert (caught[0].sig, str(caught[0])) == (signal.SIGTERM, "Quint interrupted by SIGTERM.")

    with pytest.raises(typer.Exit) as exit_info:
        cli_module.handle_command_cancelled(caught[0])
    assert exit_info.value.exit_code == SIGNAL_EXIT_OFFSET + int(signal.SIGTERM)
    assert capsys.readouterr().err == "Error: Quint interrupted by SIGTERM.\n"


@pytest.mark.anyio
async def test_signal_just_before_spawn_cancels_cleanly_without_launching_child(
    tmp_path: Path,
) -> None:
    """A signal delivered synchronously right before `run_quint_passthrough` cancels pre-spawn."""
    project = tmp_path / "pre-spawn-project"
    project.mkdir()
    runner = FakeAsyncProcessRunner(
        start_handler=lambda req: FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr=""),
            stdio=req.stdio,
        )
    )
    toolchain = QuintToolchain(binary=tmp_path / "quint", quint_home=tmp_path / "qh")

    async def _body(ctx: CommandContext) -> int:
        os.kill(os.getpid(), signal.SIGINT)
        return await run_quint_passthrough(
            toolchain=toolchain,
            cwd=project,
            args=("--version",),
            runner=runner,
            command_context=ctx,
        )

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(_body, command_label="Quint")

    assert exc_info.value.sig is signal.SIGINT
    assert runner.started_calls == []


class _ReadyWaitingRunner(AsyncProcessRunner):
    """AsyncProcessRunner subclass awaiting a fixture ready file before yielding from `start()`."""

    def __init__(self, ready_file: Path, *, terminate_grace_seconds: float = 0.15) -> None:
        super().__init__(terminate_grace_seconds=terminate_grace_seconds)
        self._ready_file = ready_file

    @contextlib.asynccontextmanager
    async def start(self, request: ProcessRequest) -> AsyncIterator[AsyncManagedProcess]:
        async with super().start(request) as proc:
            await _wait_for_file(self._ready_file, timeout_seconds=10.0)
            yield proc


@pytest.mark.anyio
async def test_quint_passthrough_timeout_and_lingering_descendant_cleanup(
    tmp_path: Path,
) -> None:
    """Timeout and normal exit both tear down SIGTERM-ignoring descendants completely."""
    project = tmp_path / "teardown-project"
    project.mkdir()
    quint_home = tmp_path / "teardown-qh"
    quint_home.mkdir()

    # 1. Timeout (armed only after leader + grandchild are ready) kills the entire process group.
    timeout_ready = tmp_path / "timeout-ready.pids"
    timeout_bin = tmp_path / "quint-timeout"
    timeout_bin.write_bytes(
        _untrapped_child_with_grandchild_script(timeout_ready, grandchild_ignores_sigterm=True)
    )
    timeout_bin.chmod(0o755)
    timeout_runner = _ReadyWaitingRunner(timeout_ready, terminate_grace_seconds=0.15)

    try:
        with pytest.raises(ToolExecutionError, match=r"quint timed out after 0\.15s"):
            await run_quint_passthrough(
                toolchain=QuintToolchain(binary=timeout_bin, quint_home=quint_home),
                cwd=project,
                args=("run",),
                runner=timeout_runner,
                timeout_seconds=0.15,
            )
        pids = _read_recorded_pids(timeout_ready)
        assert len(pids) == EXPECTED_TWO_PIDS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])
    finally:
        _kill_fixture_group(timeout_ready)

    # 2. Normal exit 0 still tears down a SIGTERM-ignoring grandchild before returning 0.
    linger_pid_file = tmp_path / "linger-grandchild.pid"
    linger_ready = tmp_path / "linger-grandchild.ready"
    linger_bin = tmp_path / "quint-linger"
    descendant_code = "\n".join(
        [
            "import os, pathlib, signal, time",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
            f"r = pathlib.Path({str(linger_ready)!r})",
            "t = r.with_suffix('.tmp')",
            "t.write_text(str(os.getpid()), encoding='utf-8')",
            "t.replace(r)",
            "while True:",
            "    time.sleep(60)",
        ]
    )
    linger_bin.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-I', '-c', {descendant_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"ready = pathlib.Path({str(linger_ready)!r})\n"
        "deadline = time.monotonic() + 10.0\n"
        "while not ready.is_file() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        f"pathlib.Path({str(linger_pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    linger_bin.chmod(0o755)

    try:
        rc = await cli_module.run_command_async(
            lambda ctx: run_quint_passthrough(
                toolchain=QuintToolchain(binary=linger_bin, quint_home=quint_home),
                cwd=project,
                args=("--version",),
                runner=AsyncProcessRunner(terminate_grace_seconds=0.15),
                command_context=ctx,
            ),
            command_label="Quint",
        )
        assert rc == 0
        descendant_pid = int(linger_pid_file.read_text(encoding="utf-8").strip())
        await _assert_process_gone(descendant_pid)
    finally:
        _kill_fixture_group(linger_pid_file)


@pytest.mark.anyio
async def test_quint_passthrough_outer_cancel_propagates_and_kills_child_group(
    tmp_path: Path,
) -> None:
    """Outer cancellation propagates natively and tears down leader + SIGTERM-ignoring child."""
    project = tmp_path / "cancel-project"
    project.mkdir()
    quint_home = tmp_path / "cancel-qh"
    quint_home.mkdir()
    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)

    cancel_ready = tmp_path / "cancel-ready.pids"
    cancel_bin = tmp_path / "quint-cancel"
    cancel_bin.write_bytes(
        _untrapped_child_with_grandchild_script(cancel_ready, grandchild_ignores_sigterm=True)
    )
    cancel_bin.chmod(0o755)
    reached_after = False

    try:
        with anyio.CancelScope() as outer:

            async def _cancel_once_ready() -> None:
                await _wait_for_file(cancel_ready, timeout_seconds=10.0)
                outer.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_once_ready)
                await cli_module.run_command_async(
                    lambda ctx: run_quint_passthrough(
                        toolchain=QuintToolchain(binary=cancel_bin, quint_home=quint_home),
                        cwd=project,
                        args=("run",),
                        runner=runner,
                        command_context=ctx,
                    ),
                    command_label="Quint",
                )
                reached_after = True  # pragma: no cover  Must be cancelled before reaching.

        assert outer.cancelled_caught is True
        assert reached_after is False
        pids = _read_recorded_pids(cancel_ready)
        assert len(pids) == EXPECTED_TWO_PIDS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])
    finally:
        _kill_fixture_group(cancel_ready)
