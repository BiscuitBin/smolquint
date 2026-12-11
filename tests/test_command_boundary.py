# Copyright 2026 Steven Cutting
"""Dual-backend tests for the CLI command boundary, cache thread bridge, and async `check`."""

import contextlib
import gzip
import hashlib
import io
import os
import select
import signal
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
import sniffio
import typer

import smolquint.cli as cli_module
from smolquint.async_process import AsyncProcessRunner
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME
from smolquint.errors import ConfigError, DownloadError
from smolquint.fakes import FakeAsyncProcessRunner, FakeDownloader, FakeProcessRunner
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest
from smolquint.workflows import Runtime, run_check

EXPECTED_TWO_SIGNALS = 2
EXPECTED_TWO_CALLS = 2
VERIFY_TOOL_ERROR_EXIT = 3
SIGNAL_EXIT_OFFSET = 128


async def _checkpoint() -> None:
    """Yield one cancellation checkpoint without importing forbidden `anyio.lowlevel`."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).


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


def _write_project(project: Path, *, with_tests: bool = True) -> None:
    specs = project / "specs"
    specs.mkdir(parents=True, exist_ok=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    toml_lines = ["schema_version = 1", 'specs = ["specs/counter.qnt"]']
    if with_tests:
        toml_lines.extend(
            [
                "",
                "[[tests]]",
                'spec = "specs/counter.qnt"',
                'main = "counter"',
                'match = "incrementTest"',
            ]
        )
    (project / CONFIG_FILENAME).write_text("\n".join(toml_lines) + "\n", encoding="utf-8")


def _hanging_quint_script(ready_file: Path, *, block_on_subcommand: str = "typecheck") -> bytes:
    """Build a fake `quint` executable that spawns a SIGTERM-ignoring grandchild and blocks."""
    grandchild_code = (
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while True:\n"
        "    time.sleep(60)\n"
    )
    script = "\n".join(
        [
            f"#!{sys.executable}",
            "import json, os, pathlib, signal, subprocess, sys, time",
            "subcmd = sys.argv[1] if len(sys.argv) > 1 else ''",
            f"if subcmd != {block_on_subcommand!r}:",
            "    if subcmd == 'test':",
            "        for tok in sys.argv:",
            "            if tok.startswith('--out='):",
            "                pathlib.Path(tok.removeprefix('--out=')).write_text(",
            "                    json.dumps({'stage': 'testing', 'passed': ['incrementTest'],",
            "                                'failed': [], 'ignored': []}),",
            "                    encoding='utf-8',",
            "                )",
            "    sys.exit(0)",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
            f"grand = subprocess.Popen([sys.executable, '-I', '-c', {grandchild_code!r}])",
            f"ready = pathlib.Path({str(ready_file)!r})",
            "tmp = ready.with_suffix('.tmp')",
            "tmp.write_text(f'{os.getpid()}\\n{grand.pid}\\n', encoding='utf-8')",
            "tmp.replace(ready)",
            "while True:",
            "    time.sleep(60)",
        ]
    )
    return (script + "\n").encode()


@dataclass
class _BlockingDownloadState:
    """Mutable worker-thread observations for the cache offload cancellation test."""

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
    project = tmp_path / "project"
    _write_project(project, with_tests=False)
    quint_bytes = b"#!/bin/sh\nexit 0\n"
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(quint_bytes, eval_tar)
    started_r, started_w = os.pipe()
    release_r, release_w = os.pipe()
    runner = FakeAsyncProcessRunner(thread_limiter_tokens=1)
    downloader = _BlockingCacheDownloader(
        pins=pins,
        payloads=(quint_bytes, eval_tar),
        runner=runner,
        pipes=(started_w, release_r),
    )
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=runner,
        pins=pins,
    )
    return project, runtime, downloader, runner, (started_r, started_w, release_r, release_w)


# ------------------------------------------------ Command boundary contract ---


def test_fake_async_process_runner_validates_thread_limiter_tokens() -> None:
    """`FakeAsyncProcessRunner` mirrors `AsyncProcessRunner` limiter token validation."""
    with pytest.raises(ValueError, match="thread_limiter_tokens"):
        FakeAsyncProcessRunner(thread_limiter_tokens=0)
    with pytest.raises(ValueError, match="thread_limiter_tokens"):
        FakeAsyncProcessRunner(thread_limiter_tokens=True)


@pytest.mark.anyio
async def test_run_command_async_executes_on_active_backend_and_returns_value(
    anyio_backend: str,
) -> None:
    """`run_command_async` runs the body on the active backend and returns its result."""

    async def _body(ctx: CommandContext) -> tuple[str, str | None]:
        await _checkpoint()
        return sniffio.current_async_library(), ctx.active_check_id

    backend_used, check_id = await cli_module.run_command_async(_body, command_label="Check")
    assert backend_used == anyio_backend
    assert check_id is None


@pytest.mark.anyio
async def test_run_command_async_propagates_exceptions_unwrapped() -> None:
    """Domain errors, `typer.Exit`, and `KeyboardInterrupt` propagate unwrapped (not TaskGroup)."""

    async def _raise_config(_ctx: CommandContext) -> None:
        msg = "bad config"
        raise ConfigError(msg)

    with pytest.raises(ConfigError, match="bad config"):
        await cli_module.run_command_async(_raise_config, command_label="Check")

    async def _raise_exit(_ctx: CommandContext) -> None:
        raise typer.Exit(code=VERIFY_TOOL_ERROR_EXIT)

    with pytest.raises(typer.Exit) as exit_info:
        await cli_module.run_command_async(_raise_exit, command_label="Verification")
    assert exit_info.value.exit_code == VERIFY_TOOL_ERROR_EXIT

    async def _raise_kbd(_ctx: CommandContext) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        await cli_module.run_command_async(_raise_kbd, command_label="Check")


@pytest.mark.anyio
async def test_run_command_async_propagates_outer_cancellation_without_swallowing() -> None:
    """Cancelling an outer scope cancels `run_command_async` cleanly on both backends."""
    started = anyio.Event()
    body_cancelled = False
    reached_after_boundary = False

    async def _body(_ctx: CommandContext) -> None:
        nonlocal body_cancelled
        started.set()
        try:
            await anyio.sleep(60)
        except anyio.get_cancelled_exc_class():
            body_cancelled = True
            raise

    with anyio.CancelScope() as outer:

        async def _cancel_outer() -> None:
            await started.wait()
            outer.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_cancel_outer)
            await cli_module.run_command_async(_body, command_label="Check")
            reached_after_boundary = True  # pragma: no cover  Must be cancelled before reaching.

    assert outer.cancelled_caught is True
    assert body_cancelled is True
    assert reached_after_boundary is False


@pytest.mark.anyio
async def test_run_command_async_propagates_outer_cancel_even_after_local_signal() -> None:
    """If an outer scope cancels during shielded teardown after a signal, outer cancel wins."""
    body_ready = anyio.Event()
    teardown_entered = anyio.Event()
    outer_cancelled = anyio.Event()
    body_done = anyio.Event()
    reached_after = False

    async def _body(_ctx: CommandContext) -> None:
        body_ready.set()
        try:
            await anyio.sleep(60)
        finally:
            with anyio.move_on_after(2.0, shield=True):
                teardown_entered.set()
                await outer_cancelled.wait()

    with anyio.CancelScope() as outer:

        async def _driver() -> None:
            await body_ready.wait()
            if not body_done.is_set():
                os.kill(os.getpid(), signal.SIGTERM)
            await teardown_entered.wait()
            outer.cancel()
            outer_cancelled.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_driver)
            try:
                await cli_module.run_command_async(_body, command_label="Check")
                reached_after = True  # pragma: no cover  Outer cancel must propagate.
            finally:
                body_done.set()

    assert outer.cancelled_caught is True
    assert reached_after is False


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_run_command_async_cancels_on_signal_snapshots_check_id_and_shields_teardown(
    sig: signal.Signals,
) -> None:
    """Signals record the first signal + active `check_id` and drain duplicates during teardown."""
    body_ready = anyio.Event()
    teardown_started = anyio.Event()
    second_signal_sent = anyio.Event()
    teardown_finished = False
    body_done = anyio.Event()

    async def _body(ctx: CommandContext) -> None:
        nonlocal teardown_finished
        with ctx.check_context("instance:outer"):
            assert ctx.active_check_id == "instance:outer"
            with ctx.check_context("canary:outer:c1"):
                assert ctx.active_check_id == "canary:outer:c1"
                body_ready.set()
                try:
                    await anyio.sleep(60)
                finally:
                    with anyio.move_on_after(2.0, shield=True):
                        teardown_started.set()
                        await second_signal_sent.wait()
                        await anyio.sleep(0.03)
                        teardown_finished = True

    async def _send_signals() -> None:
        await body_ready.wait()
        if not body_done.is_set():
            os.kill(os.getpid(), sig)
        await teardown_started.wait()
        # Deliver a second signal during shielded teardown: the watcher stays alive to drain it
        # so neither asyncio (`SIG_DFL`) nor Trio (`_redeliver_remaining`) kills the process,
        # and the first cancelling signal is preserved.
        if not body_done.is_set():
            os.kill(os.getpid(), signal.SIGTERM if sig != signal.SIGTERM else signal.SIGHUP)
        second_signal_sent.set()

    caught: CommandCancelledError | None = None
    async with anyio.create_task_group() as tg:
        tg.start_soon(_send_signals)
        try:
            await cli_module.run_command_async(_body, command_label="Verification")
        except CommandCancelledError as exc:
            caught = exc
        finally:
            body_done.set()

    assert teardown_finished is True
    assert caught is not None
    assert caught.sig is sig
    assert caught.signal_name == sig.name
    assert caught.check_id == "canary:outer:c1"
    assert str(caught) == f"Verification interrupted by {sig.name} during canary:outer:c1."


@pytest.mark.anyio
async def test_run_command_async_signal_forwarding_routes_signals_without_cancelling() -> None:
    """`ctx.forward_signals_to` forwards multiple signals and restores cancel policy on exit."""
    forwarded: list[signal.Signals] = []
    ready_for_forward = anyio.Event()
    got_two = anyio.Event()
    ready_for_cancel = anyio.Event()
    body_done = anyio.Event()

    def _on_signal(sig: signal.Signals) -> None:
        forwarded.append(sig)
        if len(forwarded) >= EXPECTED_TWO_SIGNALS:
            got_two.set()

    async def _body(ctx: CommandContext) -> None:
        with ctx.forward_signals_to(_on_signal):
            ready_for_forward.set()
            await got_two.wait()
        ready_for_cancel.set()
        await anyio.sleep(60)

    async def _driver() -> None:
        await ready_for_forward.wait()
        if not body_done.is_set():
            os.kill(os.getpid(), signal.SIGINT)
        await anyio.sleep(0.02)
        if not body_done.is_set():
            os.kill(os.getpid(), signal.SIGTERM)
        await ready_for_cancel.wait()
        if not body_done.is_set():
            os.kill(os.getpid(), signal.SIGHUP)

    caught: CommandCancelledError | None = None
    async with anyio.create_task_group() as tg:
        tg.start_soon(_driver)
        try:
            await cli_module.run_command_async(_body, command_label="Quint")
        except CommandCancelledError as exc:
            caught = exc
        finally:
            body_done.set()

    assert forwarded == [signal.SIGINT, signal.SIGTERM]
    assert caught is not None
    assert caught.sig is signal.SIGHUP
    assert str(caught) == "Quint interrupted by SIGHUP."


def test_run_command_sync_boundary_maps_results_errors_cancellations_and_keyboard_interrupt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`run_command` runs on asyncio and maps errors, signal cancel, and KeyboardInterrupt."""

    # 1. Normal return uses asyncio backend.
    async def _ok(_ctx: CommandContext) -> str:
        await _checkpoint()
        return sniffio.current_async_library()

    assert cli_module.run_command(_ok, command_label="Check") == "asyncio"

    # 2. SmolquintError maps to error_exit_code (default 1, customizable to 3).
    async def _err(_ctx: CommandContext) -> None:
        msg = "broken config"
        raise ConfigError(msg)

    with pytest.raises(typer.Exit) as err_exit:
        cli_module.run_command(_err, command_label="Check")
    assert err_exit.value.exit_code == 1
    assert "Error: broken config" in capsys.readouterr().err

    with pytest.raises(typer.Exit) as verify_err_exit:
        cli_module.run_command(
            _err,
            command_label="Verification",
            error_exit_code=VERIFY_TOOL_ERROR_EXIT,
        )
    assert verify_err_exit.value.exit_code == VERIFY_TOOL_ERROR_EXIT
    assert "Error: broken config" in capsys.readouterr().err

    # 3. CommandCancelledError invokes on_cancel and maps to 128+sig or explicit cancel_exit_code.
    cleanup_calls: list[str] = []

    async def _cancel_default(_ctx: CommandContext) -> None:
        raise CommandCancelledError(signal.SIGTERM, command_label="Check")

    with pytest.raises(typer.Exit) as cancel_exit:
        cli_module.run_command(
            _cancel_default,
            command_label="Check",
            on_cancel=lambda: cleanup_calls.append("check"),
        )
    assert cancel_exit.value.exit_code == SIGNAL_EXIT_OFFSET + int(signal.SIGTERM)
    assert capsys.readouterr().err == "Error: Check interrupted by SIGTERM.\n"

    async def _cancel_verify(_ctx: CommandContext) -> None:
        raise CommandCancelledError(
            signal.SIGHUP,
            command_label="Verification",
            check_id="instance:demo",
        )

    with pytest.raises(typer.Exit) as verify_cancel_exit:
        cli_module.run_command(
            _cancel_verify,
            command_label="Verification",
            cancel_exit_code=VERIFY_TOOL_ERROR_EXIT,
            on_cancel=lambda: cleanup_calls.append("verify"),
        )
    assert verify_cancel_exit.value.exit_code == VERIFY_TOOL_ERROR_EXIT
    assert capsys.readouterr().err == (
        "Error: Verification interrupted by SIGHUP during instance:demo.\n"
    )

    # 4. Bare KeyboardInterrupt invokes on_cancel and maps to 130 or explicit cancel_exit_code.
    async def _kbd(_ctx: CommandContext) -> None:
        raise KeyboardInterrupt

    with pytest.raises(typer.Exit) as kbd_default_exit:
        cli_module.run_command(_kbd, command_label="Check")
    assert kbd_default_exit.value.exit_code == SIGNAL_EXIT_OFFSET + int(signal.SIGINT)
    assert capsys.readouterr().err == "Error: Check interrupted.\n"

    with pytest.raises(typer.Exit) as kbd_join_exit:
        cli_module.run_command(
            _kbd,
            command_label="Verification",
            cancel_exit_code=VERIFY_TOOL_ERROR_EXIT,
            on_cancel=lambda: cleanup_calls.append("join"),
            keyboard_interrupt_label="Verification join",
        )
    assert kbd_join_exit.value.exit_code == VERIFY_TOOL_ERROR_EXIT
    assert capsys.readouterr().err == "Error: Verification join interrupted.\n"
    assert cleanup_calls == ["check", "verify", "join"]


# --------------------------------- Cache `to_thread` bridge & limiter tests ---


async def _run_heartbeat(stop: anyio.Event, counter: list[int]) -> None:
    while not stop.is_set():
        counter[0] += 1
        await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_run_command_async_chains_cleanup_error_on_signal_cancel() -> None:
    """A cleanup exception during signal cancellation is chained on CommandCancelledError."""
    ready = anyio.Event()
    body_done = anyio.Event()

    async def _body(_ctx: CommandContext) -> None:
        ready.set()
        try:
            await anyio.sleep(60)
        finally:
            msg = "cleanup boom"
            raise RuntimeError(msg)

    async def _send_sig() -> None:
        await ready.wait()
        if not body_done.is_set():
            os.kill(os.getpid(), signal.SIGTERM)

    caught: CommandCancelledError | None = None
    async with anyio.create_task_group() as tg:
        tg.start_soon(_send_sig)
        try:
            await cli_module.run_command_async(_body, command_label="Check")
        except CommandCancelledError as exc:
            caught = exc
        finally:
            body_done.set()

    assert caught is not None
    assert caught.sig is signal.SIGTERM
    assert isinstance(caught.__cause__, RuntimeError)
    assert str(caught.__cause__) == "cleanup boom"


@pytest.mark.anyio
async def test_check_cache_offload_uses_runner_limiter_and_never_abandons_worker_on_cancel(
    tmp_path: Path,
) -> None:
    """`run_check` offloads cache work via `to_thread` with the runner limiter, never abandoned."""
    project, runtime, downloader, runner, pipes = _setup_blocking_cache_runtime(tmp_path)
    started_r, _started_w, _release_r, release_w = pipes
    body_done = anyio.Event()
    stop_heartbeat = anyio.Event()
    heartbeat = [0]
    caught: CommandCancelledError | None = None
    pipe_limiter = anyio.CapacityLimiter(1)

    async def _run_check_task() -> None:
        nonlocal caught
        try:
            await cli_module.run_command_async(
                lambda _ctx: run_check(project, runtime),
                command_label="Check",
            )
        except CommandCancelledError as exc:
            caught = exc
        finally:
            body_done.set()

    worker_released = False
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_heartbeat, stop_heartbeat, heartbeat)
            try:
                # 1. Hold the runner's sole limiter token and prove cache download waits.
                async with runner.thread_limiter():
                    tg.start_soon(_run_check_task)
                    await anyio.sleep(0.05)
                    assert not downloader.is_started()

                # 2. Limiter released: wait with a bounded timeout for worker download start.
                await anyio.to_thread.run_sync(_wait_fd_byte, started_r, limiter=pipe_limiter)
                assert downloader.is_started()
                assert downloader.borrowed_tokens() == 1
                ticks_before = heartbeat[0]
                await anyio.sleep(0.05)
                assert heartbeat[0] > ticks_before

                # 3. Deliver real SIGTERM while worker blocks: thread must NOT be abandoned.
                os.kill(os.getpid(), signal.SIGTERM)
                await anyio.sleep(0.08)
                assert not downloader.is_finished()
                assert not body_done.is_set()

                # 4. Release the worker thread: only now does `run_command_async` exit cancelled.
                os.write(release_w, b"1")
                worker_released = True
                await body_done.wait()
            finally:
                if not worker_released:
                    _write_byte_quietly(release_w)
                stop_heartbeat.set()
    finally:
        _close_fds(pipes)

    assert downloader.is_finished()
    assert caught is not None
    assert (caught.sig, str(caught), runner.calls) == (
        signal.SIGTERM,
        "Check interrupted by SIGTERM.",
        [],
    )


def test_decision_0027_exists_and_is_indexed() -> None:
    """Decision 0027 exists and is listed in docs/decisions/README.md."""
    repo_root = Path(__file__).resolve().parent.parent
    decision = repo_root / "docs" / "decisions" / "0027-command-boundary-and-check.md"
    index = repo_root / "docs" / "decisions" / "README.md"
    assert decision.is_file()
    assert "0027-command-boundary-and-check.md" in index.read_text(encoding="utf-8")


# ----------------------------------------- Real-process & real-signal tests ---


@pytest.mark.anyio
async def test_run_check_real_async_process_runner_passes_typecheck_and_tests(
    tmp_path: Path,
) -> None:
    """`run_check` runs real Quint typecheck and test processes end to end on both backends."""
    project = tmp_path / "project"
    _write_project(project, with_tests=True)

    fake_quint = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "assert 'QUINT_HOME' in os.environ\n"
        "assert (pathlib.Path(os.environ['QUINT_HOME']) / 'rust-evaluator-v0.8.0' / "
        "'quint_evaluator').is_file()\n"
        "if sys.argv[1] == 'test':\n"
        "    for tok in sys.argv:\n"
        "        if tok.startswith('--out='):\n"
        "            pathlib.Path(tok.removeprefix('--out=')).write_text(\n"
        "                json.dumps({'stage': 'testing', 'passed': ['incrementTest'], "
        "'failed': [], 'ignored': []}),\n"
        "                encoding='utf-8',\n"
        "            )\n"
        "sys.exit(0)\n"
    ).encode()
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(fake_quint, eval_tar)
    q_pin = pins.quint_for(Platform.LINUX_X86_64)
    e_pin = pins.evaluator_for(Platform.LINUX_X86_64)

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "user-cache",
        downloader=FakeDownloader({q_pin.url: fake_quint, e_pin.url: eval_tar}),
        process_runner=FakeProcessRunner(),
        async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.15),
        pins=pins,
    )

    report = await cli_module.run_command_async(
        lambda _ctx: run_check(project, runtime),
        command_label="Check",
    )

    assert report.passed is True
    assert report.passed_count == 1
    assert report.test_passed_count == 1
    assert report.tests[0].passed_tests == ("incrementTest",)


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("phase", ["typecheck", "test"])
async def test_real_signal_cancels_running_check_and_kills_child_group_on_both_backends(
    tmp_path: Path,
    sig: signal.Signals,
    phase: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real SIGINT/SIGTERM/SIGHUP during `check` kills child+grandchild on asyncio and trio."""
    project = tmp_path / f"project-{sig.name}-{phase}"
    _write_project(project, with_tests=True)
    ready_file = tmp_path / f"ready-{sig.name}-{phase}.pids"

    fake_quint = _hanging_quint_script(ready_file, block_on_subcommand=phase)
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(fake_quint, eval_tar)
    q_pin = pins.quint_for(Platform.LINUX_X86_64)
    e_pin = pins.evaluator_for(Platform.LINUX_X86_64)

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-{sig.name}-{phase}",
        downloader=FakeDownloader({q_pin.url: fake_quint, e_pin.url: eval_tar}),
        process_runner=FakeProcessRunner(),
        async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.15),
        pins=pins,
    )

    body_done = anyio.Event()
    caught: CommandCancelledError | None = None

    async def _send_signal_once_ready() -> None:
        await _wait_for_file(ready_file, timeout_seconds=5.0)
        if not body_done.is_set():
            os.kill(os.getpid(), sig)

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_send_signal_once_ready)
            try:
                await cli_module.run_command_async(
                    lambda _ctx: run_check(project, runtime),
                    command_label="Check",
                )
            except CommandCancelledError as exc:
                caught = exc
            finally:
                body_done.set()

        # The fake `quint` leader, its SIGTERM-ignoring grandchild, and its group must be gone.
        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_TWO_CALLS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])

        assert caught is not None
        assert caught.sig is sig
        assert str(caught) == f"Check interrupted by {sig.name}."

        # Verify CLI cancellation mapping produces the exact exit code and stderr message.
        with pytest.raises(typer.Exit) as exit_info:
            cli_module.handle_command_cancelled(caught)
        assert exit_info.value.exit_code == SIGNAL_EXIT_OFFSET + int(sig)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == f"Error: Check interrupted by {sig.name}.\n"
    finally:
        _kill_fixture_group(ready_file)


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_real_signal_to_cli_check_subprocess_kills_child_group_and_exits_cleanly(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    """Sending real SIGINT/SIGTERM/SIGHUP to `smolquint check` kills children and exits 128+sig."""
    project = tmp_path / f"cli-project-{sig.name}"
    _write_project(project, with_tests=True)
    ready_file = tmp_path / f"cli-ready-{sig.name}.pids"
    cache_dir = tmp_path / f"cli-cache-{sig.name}"

    fake_quint = _hanging_quint_script(ready_file, block_on_subcommand="typecheck")
    eval_tar = _build_deterministic_evaluator_tar()
    quint_sha = hashlib.sha256(fake_quint).hexdigest()
    eval_sha = hashlib.sha256(eval_tar).hexdigest()

    driver_script = "\n".join(
        [
            "import os, pathlib, sys",
            "import smolquint.cli as cli_module",
            "from smolquint.async_process import AsyncProcessRunner",
            "from smolquint.fakes import FakeDownloader, FakeProcessRunner",
            "from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform",
            "from smolquint.workflows import Runtime",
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
            "    async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.15),",
            "    pins=pins,",
            ")",
            "cli_module._build_runtime = lambda: rt",
            "cli_module.app(['check'], prog_name='smolquint')",
        ]
    )

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "NO_COLOR": "1",
        "_TYPER_FORCE_DISABLE_TERMINAL": "1",
        "COLUMNS": "200",
        "TERMINAL_WIDTH": "200",
    }
    outer_runner = AsyncProcessRunner(terminate_grace_seconds=0.5)
    try:
        async with outer_runner.start(
            ProcessRequest(
                argv=(sys.executable, "-c", driver_script),
                cwd=project,
                env=env,
            )
        ) as cli_proc:
            await _wait_for_file(ready_file, timeout_seconds=5.0)
            # Send the signal only to the `smolquint check` leader PID so `smolquint` must
            # tear down its child `quint` group (including the SIGTERM-ignoring grandchild).
            os.kill(cli_proc.pid, sig)
            with anyio.fail_after(10.0):
                rc = await cli_proc.wait()
            result = await cli_proc.terminate()

        pids = _read_recorded_pids(ready_file)
        assert len(pids) == EXPECTED_TWO_CALLS
        for pid in pids:
            await _assert_process_gone(pid)
        await _assert_process_group_gone(pids[0])

        expected_exit = SIGNAL_EXIT_OFFSET + int(sig)
        assert rc == expected_exit, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        assert result.stdout == ""
        assert result.stderr == f"Error: Check interrupted by {sig.name}.\n"
    finally:
        _kill_fixture_group(ready_file)
