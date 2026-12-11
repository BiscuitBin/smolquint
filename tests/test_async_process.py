# Copyright 2026 Steven Cutting
"""Dual-backend tests for the AnyIO async process core, port probes, and async fakes."""

import contextlib
import errno
import gc
import os
import shlex
import signal
import socket
import stat
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec

import anyio
import pytest

import smolquint.async_process as async_proc_mod
from smolquint.async_process import (
    AsyncManagedProcess,
    AsyncProcessRunner,
    AsyncProcessRunnerProtocol,
    owns_tcp_port,
)
from smolquint.errors import ToolExecutionError
from smolquint.fakes import FakeAsyncManagedProcess, FakeAsyncProcessRunner
from smolquint.process import LoopbackPortAllocator, ProcessRequest, ProcessResult, StdioMode

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_P = ParamSpec("_P")

EXPECTED_NONZERO_RC = 7
TRAPPED_EXIT_CODE = 42
LARGE_STREAM_BYTES = 256 * 1024
PORT_PROBE_TIMEOUT_CAP = 2.0


def _open_fd_count() -> int:
    """Return the number of open file descriptors in the current process."""
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        candidate = Path(fd_dir)
        if candidate.is_dir():
            return sum(1 for _ in candidate.iterdir())
    msg = "Neither /proc/self/fd nor /dev/fd is available on this host"
    raise AssertionError(msg)


def _read_nonempty_text(path: Path) -> str | None:
    """Return stripped text if `path` exists as a non-empty regular file, else None."""
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


def _resolve_path(path: Path) -> str:
    """Resolve `path` synchronously outside an async function body."""
    return str(path.resolve())


def _assert_active(proc: AsyncManagedProcess) -> None:
    """Assert `proc` is currently live without narrowing caller locals across `__aexit__`."""
    assert proc.pid > 0
    assert proc.returncode is None
    assert proc.result is None


async def _assert_process_gone(pid: int, *, timeout_seconds: float = 5.0) -> None:
    """Assert `pid` disappears within `timeout_seconds`, allowing init time to reap orphans."""
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await anyio.sleep(0.02)
    msg = f"process {pid} still exists after {timeout_seconds}s"
    raise AssertionError(msg)


async def _wait_for_file(path: Path, *, timeout_seconds: float = 5.0) -> None:
    """Wait asynchronously until `path` exists as a regular file with non-empty content."""
    with anyio.move_on_after(timeout_seconds):
        while True:
            if _read_nonempty_text(path) is not None:
                return
            await anyio.sleep(0.02)
    msg = f"file {path} did not appear within {timeout_seconds}s"
    raise AssertionError(msg)


def _protocol_check(runner: AsyncProcessRunnerProtocol) -> AsyncProcessRunnerProtocol:
    """Static typing check verifying a concrete runner satisfies `AsyncProcessRunnerProtocol`."""
    return runner


def _wrap_open_process(
    open_fn: "Callable[_P, Awaitable[anyio.abc.Process]]",
    on_open: "Callable[[anyio.abc.Process], None] | None" = None,
    on_before: "Callable[[], None] | None" = None,
) -> "Callable[_P, Awaitable[anyio.abc.Process]]":
    """Wrap `anyio.open_process` preserving its exact parameter types without `typing.Any`."""

    async def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> anyio.abc.Process:
        if on_before is not None:
            on_before()
        proc = await open_fn(*args, **kwargs)
        if on_open is not None:
            on_open(proc)
        return proc

    return _wrapped


def _make_hanging_open(
    _template: "Callable[_P, Awaitable[anyio.abc.Process]]",
) -> "Callable[_P, Awaitable[anyio.abc.Process]]":
    """Build a typed replacement for `anyio.open_process` that hangs until cancelled."""

    async def _hanging(*_args: _P.args, **_kwargs: _P.kwargs) -> anyio.abc.Process:
        await anyio.sleep(60)
        msg = "unreachable"
        raise AssertionError(msg)  # pragma: no cover

    return _hanging


def _wrap_open_with_ready_file(
    open_fn: "Callable[_P, Awaitable[anyio.abc.Process]]",
    ready_file: Path,
    *,
    on_ready: "Callable[[], None] | None" = None,
) -> "Callable[_P, Awaitable[anyio.abc.Process]]":
    """Wait for `ready_file` right after spawn so short timeouts never race Python startup."""

    async def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> anyio.abc.Process:
        proc = await open_fn(*args, **kwargs)
        await _wait_for_file(ready_file)
        if on_ready is not None:
            on_ready()
        return proc

    return _wrapped


def _sigterm_ignoring_descendant_code(ready_file: Path, sigterm_marker: Path) -> str:
    """Return child code that traps SIGTERM (recording it without exiting) before ready."""
    return "\n".join(
        [
            "import os, pathlib, signal, time",
            "def _on_term(_s, _f):",
            f"    pathlib.Path({str(sigterm_marker)!r}).write_text(",
            "        'sigterm-ignored', encoding='utf-8'",
            "    )",
            "signal.signal(signal.SIGTERM, _on_term)",
            f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8')",
            "while True:",
            "    time.sleep(60)",
        ]
    )


@pytest.mark.anyio
async def test_async_runner_run_captures_output_exit_code_cwd_and_clean_env(
    tmp_path: Path,
) -> None:
    """`AsyncProcessRunner.run` respects cwd and clean env and captures stdout/stderr/rc."""
    runner = AsyncProcessRunner()
    assert _protocol_check(runner) is runner
    script = (
        "import os, pathlib, sys; "
        "print(pathlib.Path.cwd()); "
        "print(os.environ.get('SMOLQUINT_TEST_VAR', 'MISSING')); "
        "print(os.environ.get('AMBIENT_SECRET', 'CLEAN')); "
        "sys.stderr.write('err-line\\n'); "
        f"sys.exit({EXPECTED_NONZERO_RC})"
    )

    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", script),
            cwd=tmp_path,
            env={"SMOLQUINT_TEST_VAR": "hello", "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == EXPECTED_NONZERO_RC
    assert result.stdout.splitlines() == [_resolve_path(tmp_path), "hello", "CLEAN"]
    assert result.stderr == "err-line\n"


@pytest.mark.anyio
async def test_async_runner_run_drains_large_stdout_and_stderr_concurrently() -> None:
    """Writing >256 KiB concurrently to stdout and stderr never deadlocks on pipe buffers."""
    runner = AsyncProcessRunner()
    chunk_count = LARGE_STREAM_BYTES // 1024
    script = "\n".join(
        [
            "import sys",
            "out_chunk = b'O' * 1024",
            "err_chunk = b'E' * 1024",
            f"for _ in range({chunk_count}):",
            "    sys.stdout.buffer.write(out_chunk)",
            "    sys.stderr.buffer.write(err_chunk)",
            "sys.stdout.buffer.flush()",
            "sys.stderr.buffer.flush()",
        ]
    )

    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", script),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0
    assert len(result.stdout) == LARGE_STREAM_BYTES
    assert len(result.stderr) == LARGE_STREAM_BYTES
    assert set(result.stdout) == {"O"}
    assert set(result.stderr) == {"E"}


@pytest.mark.anyio
async def test_async_runner_validates_config_empty_argv_and_missing_executable() -> None:
    """Invalid timeouts, empty argv, and missing executables fail clearly."""
    with pytest.raises(ValueError, match="terminate_grace_seconds"):
        AsyncProcessRunner(terminate_grace_seconds=0.0)
    with pytest.raises(ValueError, match="drain_timeout_seconds"):
        AsyncProcessRunner(drain_timeout_seconds=-1.0)
    with pytest.raises(ValueError, match="spawn_timeout_seconds"):
        AsyncProcessRunner(spawn_timeout_seconds=float("inf"))

    runner = AsyncProcessRunner()

    with pytest.raises(ToolExecutionError, match="empty"):
        await runner.run(ProcessRequest(argv=()))

    with pytest.raises(ToolExecutionError, match="empty"):
        async with runner.start(ProcessRequest(argv=())):
            pass  # pragma: no cover  Unreachable because __aenter__ raises.

    missing = ("/nonexistent/smolquint-missing-bin",)
    for mode in (StdioMode.CAPTURE, StdioMode.INHERIT):
        with pytest.raises(ToolExecutionError, match="Failed to start"):
            await runner.run(ProcessRequest(argv=missing, stdio=mode))
        with pytest.raises(ToolExecutionError, match="Failed to start"):
            async with runner.start(ProcessRequest(argv=missing, stdio=mode)):
                pass  # pragma: no cover  Unreachable because __aenter__ raises.


@pytest.mark.anyio
async def test_async_runner_run_terminates_process_group_on_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out process and its descendant process group are terminated."""
    pid_file = tmp_path / "child.pid"
    code = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.2)
    monkeypatch.setattr(
        anyio, "open_process", _wrap_open_with_ready_file(anyio.open_process, pid_file)
    )

    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.06,
        )
    )

    assert result.timed_out is True
    assert result.returncode != 0
    pid_text = _read_nonempty_text(pid_file)
    assert pid_text is not None
    await _assert_process_gone(int(pid_text))


@pytest.mark.anyio
async def test_async_runner_run_escalates_to_sigkill_when_sigterm_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out child ignoring SIGTERM is escalated to SIGKILL after the grace period."""
    ready_file = tmp_path / "armed.ready"
    code = (
        "import pathlib, signal, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "sys.stdout.write('armed\\n'); sys.stdout.flush(); "
        f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.06)
    monkeypatch.setattr(
        anyio, "open_process", _wrap_open_with_ready_file(anyio.open_process, ready_file)
    )

    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.06,
        )
    )

    assert result.timed_out is True
    assert result.returncode == -signal.SIGKILL
    assert result.stdout == "armed\n"


@pytest.mark.anyio
@pytest.mark.parametrize("close_descendant_stdio", [False, True])
async def test_async_runner_run_kills_descendant_outliving_leader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    close_descendant_stdio: bool,
) -> None:
    """A SIGTERM-ignoring descendant outliving the leader is escalated to SIGKILL and cleaned."""
    pid_file = tmp_path / f"descendant-{close_descendant_stdio}.pid"
    sigterm_marker = tmp_path / f"descendant-{close_descendant_stdio}.sigterm"
    leader_ready = tmp_path / f"leader-ready-{close_descendant_stdio}.flag"
    descendant_code = _sigterm_ignoring_descendant_code(pid_file, sigterm_marker)
    stdio_args = (
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
        if close_descendant_stdio
        else ""
    )
    leader_code = "\n".join(
        [
            "import pathlib, subprocess, sys, time",
            f"subprocess.Popen([sys.executable, '-I', '-c', {descendant_code!r}], {stdio_args})",
            f"ready = pathlib.Path({str(pid_file)!r})",
            "deadline = time.monotonic() + 10.0",
            (
                "while (not ready.is_file() or not ready.read_text(encoding='utf-8').strip()) "
                "and time.monotonic() < deadline:"
            ),
            "    time.sleep(0.01)",
            "print('leader-done', flush=True)",
            f"pathlib.Path({str(leader_ready)!r}).write_text('ready', encoding='utf-8')",
        ]
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.06, drain_timeout_seconds=0.1)
    if not close_descendant_stdio:
        monkeypatch.setattr(
            anyio,
            "open_process",
            _wrap_open_with_ready_file(anyio.open_process, leader_ready),
        )

    start = anyio.current_time()
    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", leader_code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.08 if not close_descendant_stdio else None,
        )
    )
    elapsed = anyio.current_time() - start

    # When the descendant holds stdout open, waiting for EOF matches communicate(timeout):
    # timeout expires -> timed_out=True -> SIGTERM -> SIGKILL kills descendant.
    # When the descendant closed stdio, pipes reach EOF immediately -> timed_out=False -> finally
    # tears down the lingering group.
    assert result.timed_out is (not close_descendant_stdio)
    assert result.returncode == 0
    assert result.stdout == "leader-done\n"
    assert elapsed < 3.0  # noqa: PLR2004  Proves cleanup did not block for 60s.
    assert _read_nonempty_text(sigterm_marker) == "sigterm-ignored"
    pid_text = _read_nonempty_text(pid_file)
    assert pid_text is not None
    await _assert_process_gone(int(pid_text))


@pytest.mark.anyio
async def test_async_runner_run_bounds_output_drain_on_escaped_descendant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an escaped descendant holds pipes open, timeout fires and post-timeout drain bounds."""
    pid_file = tmp_path / "escaped.pid"
    leader_code = (
        "import pathlib, subprocess, sys; "
        "child = subprocess.Popen("
        "['/bin/sh', '-c', 'exec sleep 60'], "
        "start_new_session=True); "
        "print('leader-out', flush=True); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')"
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.05, drain_timeout_seconds=0.08)
    real_open = anyio.open_process
    monkeypatch.setattr(anyio, "open_process", _wrap_open_with_ready_file(real_open, pid_file))

    try:
        start = anyio.current_time()
        result = await runner.run(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", leader_code),
                env={"PATH": "/usr/bin:/bin"},
                timeout_seconds=0.08,
            )
        )
        elapsed = anyio.current_time() - start

        assert result.timed_out is True
        assert result.returncode == 0
        assert result.stdout == "leader-out\n"
        assert elapsed < 3.0  # noqa: PLR2004  Proves drain did not hang for 60s.
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)
        pid_text = _read_nonempty_text(pid_file)
        if pid_text is not None:
            escaped_pid = int(pid_text)
            with contextlib.suppress(ProcessLookupError):
                os.kill(escaped_pid, signal.SIGKILL)
            await _assert_process_gone(escaped_pid)


@pytest.mark.anyio
async def test_async_runner_run_cancel_during_wait_tears_down_sigterm_ignoring_group(
    tmp_path: Path,
) -> None:
    """Cancelling `run()` mid-wait still runs shielded SIGTERM->SIGKILL teardown on the group."""
    pids_file = tmp_path / "group.pids"
    grand_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    leader_code = (
        "import os, pathlib, signal, subprocess, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"grand = subprocess.Popen([sys.executable, '-I', '-c', {grand_code!r}]); "
        f"pathlib.Path({str(pids_file)!r}).write_text(f'{{os.getpid()}}\\n{{grand.pid}}\\n', "
        "encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.06)
    cancelled_caught = False

    async def _run_target() -> None:
        nonlocal cancelled_caught
        try:
            await runner.run(
                ProcessRequest(
                    argv=(sys.executable, "-I", "-c", leader_code),
                    env={"PATH": "/usr/bin:/bin"},
                )
            )
        except anyio.get_cancelled_exc_class():
            cancelled_caught = True
            raise

    with anyio.CancelScope() as outer_scope:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_target)
            await _wait_for_file(pids_file)
            outer_scope.cancel()

    assert outer_scope.cancelled_caught is True
    assert cancelled_caught is True
    raw_pids = _read_nonempty_text(pids_file)
    assert raw_pids is not None
    leader_pid, grand_pid = (int(line) for line in raw_pids.splitlines())
    await _assert_process_gone(leader_pid)
    await _assert_process_gone(grand_pid)


@pytest.mark.anyio
async def test_async_runner_run_cancel_during_spawn_and_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling before spawn never forks; cancelling during spawn still tears the group down."""
    spawn_calls = 0
    real_open_process = anyio.open_process

    def _inc_calls() -> None:
        nonlocal spawn_calls
        spawn_calls += 1

    monkeypatch.setattr(
        anyio, "open_process", _wrap_open_process(real_open_process, on_before=_inc_calls)
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.06)
    req = ProcessRequest(argv=("/bin/sh", "-c", "exec sleep 60"), env={"PATH": "/usr/bin:/bin"})

    # Case 1: Already cancelled before `run()` -> never invokes `open_process`.
    with anyio.CancelScope() as pre_cancelled:
        pre_cancelled.cancel()
        await runner.run(req)
    assert pre_cancelled.cancelled_caught is True
    assert spawn_calls == 0

    # Case 2: Cancelled mid-spawn (while `open_process` is executing) -> group still torn down.
    spawned_pids: list[int] = []
    active_scope: list[anyio.CancelScope] = []

    def _record_and_cancel(proc: anyio.abc.Process) -> None:
        spawned_pids.append(proc.pid)
        active_scope[0].cancel()

    monkeypatch.setattr(
        anyio,
        "open_process",
        _wrap_open_process(real_open_process, on_open=_record_and_cancel),
    )
    with anyio.CancelScope() as mid_spawn_scope:
        active_scope.append(mid_spawn_scope)
        await runner.run(req)
    assert mid_spawn_scope.cancelled_caught is True
    assert len(spawned_pids) == 1
    await _assert_process_gone(spawned_pids[0])

    # Case 3: Spawn hanging past `spawn_timeout_seconds` raises ToolExecutionError.
    monkeypatch.setattr(anyio, "open_process", _make_hanging_open(real_open_process))
    short_spawn_runner = AsyncProcessRunner(spawn_timeout_seconds=0.05)
    with pytest.raises(ToolExecutionError, match="Timed out starting"):
        await short_spawn_runner.run(req)


@pytest.mark.anyio
async def test_async_runner_run_inherit_passes_raw_bytes_and_exit_code_unchanged(
    tmp_path: Path,
    anyio_backend: str,
) -> None:
    """`StdioMode.INHERIT` passes stdin/stdout/stderr byte for byte without UTF-8 decoding."""
    raw_stdin = b"\x80\xff\x00raw-in\r\n"
    raw_stderr = b"\xfe\xedraw-err\n"
    child_code = (
        "import os, sys; "
        "data = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(data + b'\\x01' + os.environ['MARKER'].encode()); "
        "sys.stdout.buffer.flush(); "
        f"sys.stderr.buffer.write({raw_stderr!r}); "
        "sys.stderr.buffer.flush(); "
        f"sys.exit({EXPECTED_NONZERO_RC})"
    )
    driver_code = "\n".join(
        [
            "import anyio, os, pathlib, sys",
            "from smolquint.async_process import AsyncProcessRunner",
            "from smolquint.process import ProcessRequest, StdioMode",
            "async def main() -> int:",
            "    runner = AsyncProcessRunner()",
            "    res = await runner.run(ProcessRequest(",
            f"        argv=(sys.executable, '-I', '-c', {child_code!r}),",
            f"        cwd=pathlib.Path({str(tmp_path)!r}),",
            "        env={'MARKER': 'ok', 'PATH': os.environ.get('PATH', '/usr/bin:/bin')},",
            "        stdio=StdioMode.INHERIT,",
            "    ))",
            "    assert res.stdout == '' and res.stderr == '' and res.timed_out is False",
            "    return res.returncode",
            f"sys.exit(anyio.run(main, backend={anyio_backend!r}))",
        ]
    )

    completed = await anyio.run_process(
        [sys.executable, "-c", driver_code],
        input=raw_stdin,
        check=False,
    )

    assert completed.returncode == EXPECTED_NONZERO_RC
    assert completed.stdout == raw_stdin + b"\x01ok"
    assert completed.stderr == raw_stderr


@pytest.mark.anyio
async def test_async_runner_run_inherit_timeout_cancel_and_lingering_descendant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`StdioMode.INHERIT` handles timeout, external cancel, and lingering descendants cleanly."""
    runner = AsyncProcessRunner(terminate_grace_seconds=0.06)
    real_open = anyio.open_process

    # 1. Timeout kills leader and grandchild (with readiness handshake before arming timeout).
    timeout_pid_file = tmp_path / "inherit-timeout.pid"
    timeout_code = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(timeout_pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    monkeypatch.setattr(
        anyio, "open_process", _wrap_open_with_ready_file(real_open, timeout_pid_file)
    )
    try:
        timed_res = await runner.run(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", timeout_code),
                env={"PATH": "/usr/bin:/bin"},
                timeout_seconds=0.06,
                stdio=StdioMode.INHERIT,
            )
        )
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)
    assert timed_res.timed_out is True
    assert timed_res.returncode != 0
    assert timed_res.stdout == ""
    assert timed_res.stderr == ""
    timeout_pid_text = _read_nonempty_text(timeout_pid_file)
    assert timeout_pid_text is not None
    await _assert_process_gone(int(timeout_pid_text))

    # 2. Lingering descendant acknowledging SIGTERM handler is escalated to SIGKILL.
    linger_pid_file = tmp_path / "inherit-linger.pid"
    linger_sigterm = tmp_path / "inherit-linger.sigterm"
    desc_code = _sigterm_ignoring_descendant_code(linger_pid_file, linger_sigterm)
    linger_code = "\n".join(
        [
            "import pathlib, subprocess, sys, time",
            (
                f"subprocess.Popen([sys.executable, '-I', '-c', {desc_code!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
            ),
            f"ready = pathlib.Path({str(linger_pid_file)!r})",
            "deadline = time.monotonic() + 10.0",
            (
                "while (not ready.is_file() or not ready.read_text(encoding='utf-8').strip()) "
                "and time.monotonic() < deadline:"
            ),
            "    time.sleep(0.01)",
        ]
    )
    ok_res = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", linger_code),
            env={"PATH": "/usr/bin:/bin"},
            stdio=StdioMode.INHERIT,
        )
    )
    assert ok_res.timed_out is False
    assert ok_res.returncode == 0
    assert _read_nonempty_text(linger_sigterm) == "sigterm-ignored"
    linger_pid_text = _read_nonempty_text(linger_pid_file)
    assert linger_pid_text is not None
    await _assert_process_gone(int(linger_pid_text))

    # 3. External cancellation during inherited wait tears down process group.
    cancel_pid_file = tmp_path / "inherit-cancel.pid"
    cancel_code = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(cancel_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    with anyio.CancelScope() as cancel_scope:
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner.run,
                ProcessRequest(
                    argv=(sys.executable, "-I", "-c", cancel_code),
                    env={"PATH": "/usr/bin:/bin"},
                    stdio=StdioMode.INHERIT,
                ),
            )
            await _wait_for_file(cancel_pid_file)
            cancel_scope.cancel()
    assert cancel_scope.cancelled_caught is True
    cancel_pid_text = _read_nonempty_text(cancel_pid_file)
    assert cancel_pid_text is not None
    await _assert_process_gone(int(cancel_pid_text))


@pytest.mark.anyio
async def test_async_runner_start_tears_down_group_on_normal_exit_error_and_cancellation(
    tmp_path: Path,
) -> None:
    """`async with runner.start(...)` always tears down its group on exit, error, and cancel."""
    runner = AsyncProcessRunner(terminate_grace_seconds=0.06)
    grand_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )

    def _spawn_group_request(pid_file: Path) -> ProcessRequest:
        code = (
            "import os, pathlib, signal, subprocess, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"grand = subprocess.Popen([sys.executable, '-I', '-c', {grand_code!r}]); "
            f"pathlib.Path({str(pid_file)!r}).write_text(f'{{os.getpid()}}\\n{{grand.pid}}\\n', "
            "encoding='utf-8'); "
            "time.sleep(60)"
        )
        return ProcessRequest(
            argv=(sys.executable, "-I", "-c", code),
            env={"PATH": "/usr/bin:/bin"},
        )

    # 1. Normal exit while group is still running and ignores SIGTERM.
    normal_file = tmp_path / "start-normal.pids"
    async with runner.start(_spawn_group_request(normal_file)) as proc:
        await _wait_for_file(normal_file)
        _assert_active(proc)
    assert proc.result is not None
    assert proc.returncode == -signal.SIGKILL
    assert proc.result.returncode == -signal.SIGKILL
    normal_pids = _read_nonempty_text(normal_file)
    assert normal_pids is not None
    for pid_str in normal_pids.splitlines():
        await _assert_process_gone(int(pid_str))

    # 2. Exception raised inside `async with` body.
    err_file = tmp_path / "start-err.pids"
    err_proc_ref: list[AsyncManagedProcess] = []

    async def _raise_in_scope() -> None:
        async with runner.start(_spawn_group_request(err_file)) as err_proc:
            err_proc_ref.append(err_proc)
            await _wait_for_file(err_file)
            msg = "boom"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="boom"):
        await _raise_in_scope()
    assert err_proc_ref[0].result is not None
    err_pids = _read_nonempty_text(err_file)
    assert err_pids is not None
    for pid_str in err_pids.splitlines():
        await _assert_process_gone(int(pid_str))

    # 3. External cancellation while waiting inside `async with` body.
    cancel_file = tmp_path / "start-cancel.pids"
    cancel_proc_ref: list[AsyncManagedProcess] = []

    async def _run_managed() -> None:
        async with runner.start(_spawn_group_request(cancel_file)) as managed:
            cancel_proc_ref.append(managed)
            await managed.wait()

    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_managed)
            await _wait_for_file(cancel_file)
            scope.cancel()
    assert scope.cancelled_caught is True
    assert cancel_proc_ref[0].returncode == -signal.SIGKILL
    assert cancel_proc_ref[0].result is None
    cancel_pids = _read_nonempty_text(cancel_file)
    assert cancel_pids is not None
    for pid_str in cancel_pids.splitlines():
        await _assert_process_gone(int(pid_str))


@pytest.mark.anyio
async def test_async_runner_start_cancel_during_spawn_and_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling `start()` before or during spawn never leaks processes or capture files."""
    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)
    req = ProcessRequest(
        argv=(sys.executable, "-I", "-c", "import time; time.sleep(60)"),
        env={"PATH": "/usr/bin:/bin"},
    )

    # Case 1: Already cancelled before entering `async with`.
    with anyio.CancelScope() as pre_cancelled:
        pre_cancelled.cancel()
        async with runner.start(req):
            pass  # pragma: no cover  Unreachable because __aenter__ cancels.
    assert pre_cancelled.cancelled_caught is True

    # Case 2: Cancelled during `anyio.open_process` inside `__aenter__`.
    real_open_process = anyio.open_process
    spawned_pids: list[int] = []
    active_scope: list[anyio.CancelScope] = []

    def _record_and_cancel(proc: anyio.abc.Process) -> None:
        spawned_pids.append(proc.pid)
        active_scope[0].cancel()

    monkeypatch.setattr(
        anyio,
        "open_process",
        _wrap_open_process(real_open_process, on_open=_record_and_cancel),
    )
    with anyio.CancelScope() as mid_scope:
        active_scope.append(mid_scope)
        async with runner.start(req):
            pass  # pragma: no cover  Unreachable because __aenter__ cancels post-spawn.
    assert mid_scope.cancelled_caught is True
    assert len(spawned_pids) == 1
    await _assert_process_gone(spawned_pids[0])


@pytest.mark.anyio
async def test_async_runner_start_wait_output_send_signal_and_idempotent_terminate(
    tmp_path: Path,
) -> None:
    """`start()` supports `wait()`, output capture, `send_signal()`, inherit, and idempotency."""
    runner = AsyncProcessRunner(terminate_grace_seconds=0.2)

    # 1. Normal exit with captured stdout/stderr and idempotent terminate().
    req = ProcessRequest(
        argv=(
            sys.executable,
            "-I",
            "-c",
            "import sys; print('out-text'); sys.stderr.write('err-text\\n'); sys.exit(0)",
        ),
        env={"PATH": "/usr/bin:/bin"},
    )
    async with runner.start(req) as proc:
        rc = await proc.wait()
        assert rc == 0
        assert proc.returncode == 0
        first = await proc.terminate()
        second = await proc.terminate()
        assert first is second
        assert first == ProcessResult(returncode=0, stdout="out-text\n", stderr="err-text\n")
        # Calling wait()/send_signal() after teardown returns cached rc / is a safe no-op.
        assert await proc.wait() == 0
        proc.send_signal(signal.SIGTERM)
    assert proc.result is first

    # 2. `send_signal` reaches a trapping child in the process group.
    ready_file = tmp_path / "trap.ready"
    trap_code = "\n".join(
        [
            "import pathlib, signal, sys, time",
            "got = []",
            "signal.signal(signal.SIGTERM, lambda s, _f: got.append(s))",
            f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')",
            "deadline = time.monotonic() + 10.0",
            "while not got and time.monotonic() < deadline:",
            "    time.sleep(0.02)",
            f"sys.exit({TRAPPED_EXIT_CODE} if got else 99)",
        ]
    )
    async with runner.start(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", trap_code),
            env={"PATH": "/usr/bin:/bin"},
            stdio=StdioMode.INHERIT,
        )
    ) as inherit_proc:
        await _wait_for_file(ready_file)
        inherit_proc.send_signal(signal.SIGTERM)
        assert await inherit_proc.wait() == TRAPPED_EXIT_CODE
        # Signal after natural exit (group dead) is also a safe no-op.
        inherit_proc.send_signal(signal.SIGTERM)
    assert inherit_proc.result == ProcessResult(returncode=TRAPPED_EXIT_CODE, stdout="", stderr="")


@pytest.mark.anyio
async def test_async_runner_start_wraps_emfile_on_capture_and_devnull_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EMFILE opening capture or /dev/null files closes opened handles and raises ToolError."""
    import smolquint.async_process as async_proc_mod  # noqa: PLC0415  Local alias for monkeypatch.

    runner = AsyncProcessRunner()
    req = ProcessRequest(argv=(sys.executable, "-I", "-c", "pass"))
    real_temp_file = tempfile.TemporaryFile

    # Case 1: first TemporaryFile fails with EMFILE.
    def _fail_first(*_args: object, **_kwargs: object) -> object:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(tempfile, "TemporaryFile", _fail_first)
    with pytest.raises(ToolExecutionError, match="Too many open files"):
        async with runner.start(req):
            pass  # pragma: no cover

    # Case 2: first succeeds, second fails with EMFILE -> first must be closed.
    opened_files: list[object] = []

    def _fail_second(*, mode: str = "w+b") -> object:
        if not opened_files:
            fh = real_temp_file(mode=mode)
            opened_files.append(fh)
            return fh
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(tempfile, "TemporaryFile", _fail_second)
    with pytest.raises(ToolExecutionError, match="Too many open files"):
        async with runner.start(req):
            pass  # pragma: no cover

    assert len(opened_files) == 1
    assert getattr(opened_files[0], "closed", False) is True

    # Case 3: capture files succeed, then /dev/null open fails -> both capture files closed.
    monkeypatch.setattr(tempfile, "TemporaryFile", real_temp_file)
    opened_capture: list[object] = []

    def _track_temp(*, mode: str = "w+b") -> object:
        fh = real_temp_file(mode=mode)
        opened_capture.append(fh)
        return fh

    def _fail_devnull() -> object:
        raise OSError(errno.EMFILE, "Too many open files on devnull")

    monkeypatch.setattr(tempfile, "TemporaryFile", _track_temp)
    monkeypatch.setattr(async_proc_mod, "_open_devnull", _fail_devnull)
    with pytest.raises(ToolExecutionError, match="Too many open files on devnull"):
        async with runner.start(req):
            pass  # pragma: no cover

    expected_two_files = 2
    assert len(opened_capture) == expected_two_files
    assert all(getattr(fh, "closed", False) is True for fh in opened_capture)


async def _run_fd_leak_cycle(  # noqa: PLR0913  Explicit test cycle inputs.
    runner: AsyncProcessRunner,
    *,
    tmp_path: Path,
    idx: int,
    env: dict[str, str],
    fast_req: ProcessRequest,
    sleep_req: ProcessRequest,
    escaped_pids: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise all run/start lifecycles once, recording the escaped PID as soon as it appears."""

    async def _fail_inside_start() -> None:
        async with runner.start(sleep_req):
            msg = "cleanup"
            raise RuntimeError(msg)

    assert (await runner.run(fast_req)).returncode == 0
    inherit_req = ProcessRequest(argv=("/bin/sh", "-c", "true"), env=env, stdio=StdioMode.INHERIT)
    assert (await runner.run(inherit_req)).returncode == 0
    assert (
        await runner.run(ProcessRequest(argv=sleep_req.argv, env=env, timeout_seconds=0.04))
    ).timed_out is True

    esc_file = tmp_path / f"esc-{idx}.pid"
    esc_code = (
        "import pathlib, subprocess, sys; "
        "c = subprocess.Popen(['/bin/sh', '-c', 'exec sleep 60'], start_new_session=True); "
        f"pathlib.Path({str(esc_file)!r}).write_text(str(c.pid), encoding='utf-8')"
    )
    real_open = anyio.open_process

    def _record_esc() -> None:
        esc_pid = _read_nonempty_text(esc_file)
        assert esc_pid is not None
        escaped_pids.append(int(esc_pid))

    monkeypatch.setattr(
        anyio,
        "open_process",
        _wrap_open_with_ready_file(real_open, esc_file, on_ready=_record_esc),
    )
    try:
        await runner.run(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", esc_code), env=env, timeout_seconds=0.05
            )
        )
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)

    async with runner.start(fast_req) as p1:
        await p1.wait()
    with pytest.raises(RuntimeError, match="cleanup"):
        await _fail_inside_start()
    with anyio.move_on_after(0.04):
        async with runner.start(sleep_req) as p2:
            await p2.wait()
    with pytest.raises(ToolExecutionError):
        async with runner.start(ProcessRequest(argv=("/nonexistent/smolquint-fd-check",))):
            pass  # pragma: no cover


@pytest.mark.anyio
async def test_async_runner_leaks_no_file_descriptors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated run/start lifecycles (normal, timeout, cancel, drain, error) leak zero FDs."""
    runner = AsyncProcessRunner(terminate_grace_seconds=0.05, drain_timeout_seconds=0.05)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    fast_req = ProcessRequest(
        argv=("/bin/sh", "-c", "printf 'ok\\n'; printf 'e\\n' >&2"),
        env=env,
    )
    sleep_req = ProcessRequest(
        argv=("/bin/sh", "-c", "trap '' TERM; while true; do sleep 60; done"),
        env=env,
    )

    # Warm up event loop / worker thread pool / child watcher before recording FD baseline.
    await runner.run(fast_req)
    async with runner.start(fast_req) as warm_proc:
        await warm_proc.wait()
    gc.collect()
    await anyio.sleep(0.03)
    baseline_fds = _open_fd_count()

    escaped_pids: list[int] = []
    try:
        for idx in range(2):
            await _run_fd_leak_cycle(
                runner,
                tmp_path=tmp_path,
                idx=idx,
                env=env,
                fast_req=fast_req,
                sleep_req=sleep_req,
                escaped_pids=escaped_pids,
                monkeypatch=monkeypatch,
            )
    finally:
        for pid in escaped_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            await _assert_process_gone(pid)

    expected_escaped = 2
    assert len(escaped_pids) == expected_escaped
    gc.collect()
    await anyio.sleep(0.03)
    after_fds = _open_fd_count()
    assert after_fds <= baseline_fds, f"FD leak: baseline={baseline_fds}, after={after_fds}"


@pytest.mark.anyio
async def test_async_runner_start_owns_tcp_port_live_and_after_teardown() -> None:
    """`AsyncManagedProcess.owns_tcp_port` verifies live ownership and False after teardown."""
    allocator = LoopbackPortAllocator()
    port = allocator.allocate()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competing:
        competing.bind(("127.0.0.1", 0))
        competing.listen(1)
        competing_port = competing.getsockname()[1]

        listener_code = (
            "import socket, time; "
            "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); "
            f"s.bind(('127.0.0.1', {port})); "
            "s.listen(5); "
            "time.sleep(60)"
        )
        runner = AsyncProcessRunner(terminate_grace_seconds=0.3)
        async with runner.start(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", listener_code),
                env={"PATH": "/usr/bin:/bin"},
            )
        ) as handle:
            owned = False
            with anyio.move_on_after(5.0):
                while not owned:
                    owned = await handle.owns_tcp_port(port)
                    if not owned:
                        await anyio.sleep(0.02)
            assert owned is True
            assert await handle.owns_tcp_port(competing_port) is False
            pid = handle.pid

        assert handle.result is not None
        assert handle.returncode == handle.result.returncode
        assert await handle.owns_tcp_port(port) is False
        await _assert_process_gone(pid)


@pytest.mark.anyio
async def test_async_owns_tcp_port_linux_proc_seam(tmp_path: Path) -> None:
    """Async `owns_tcp_port` inspects Linux `/proc` via injectable `proc_root` and `getpgid_fn`."""
    fake_proc = tmp_path / "proc"
    (fake_proc / "net").mkdir(parents=True)
    port = 43_210
    port_hex = f"{port:04X}"
    other_hex = f"{port + 1:04X}"
    (fake_proc / "net" / "tcp").write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr "
        "tm->when retrnsmt uid timeout inode\n"
        "short line\n"
        f"   0: 0100007F:{port_hex} 00000000:0000 01 0:0 0:0 0 1000 0 11111 1\n"
        f"   1: 0100007F:{other_hex} 00000000:0000 0A 0:0 0:0 0 1000 0 22222 1\n"
        f"   2: 0100007F:{port_hex} 00000000:0000 0A 0:0 0:0 0 1000 0 0 1\n"
        f"   3: 0100007F:{port_hex} 00000000:0000 0A 0:0 0:0 0 1000 0 54321 1\n",
        encoding="utf-8",
    )

    (fake_proc / "self").mkdir()
    (fake_proc / "101" / "fd").mkdir(parents=True)
    (fake_proc / "101" / "fd" / "3").symlink_to("socket:[54321]")
    (fake_proc / "102").mkdir()
    (fake_proc / "103" / "fd").mkdir(parents=True)
    (fake_proc / "103" / "fd" / "3").write_text("not-a-symlink", encoding="utf-8")
    (fake_proc / "103" / "fd" / "4").symlink_to("socket:[99999]")
    (fake_proc / "104" / "fd").mkdir(parents=True)
    (fake_proc / "104" / "fd" / "5").symlink_to("socket:[54321]")

    pgids = {101: 999, 102: 42, 103: 42, 104: 42}

    assert await owns_tcp_port(42, port, proc_root=fake_proc, getpgid_fn=pgids.__getitem__) is True
    assert (
        await owns_tcp_port(777, port, proc_root=fake_proc, getpgid_fn=pgids.__getitem__) is False
    )
    assert (
        await owns_tcp_port(42, port + 99, proc_root=fake_proc, getpgid_fn=pgids.__getitem__)
        is False
    )
    assert (
        await owns_tcp_port(
            42,
            port,
            proc_root=tmp_path / "missing-proc",
            proc_net_files=(fake_proc / "net" / "tcp",),
            getpgid_fn=pgids.__getitem__,
        )
        is False
    )
    assert (
        await owns_tcp_port(
            42,
            port,
            timeout_seconds=0.0,
            proc_root=fake_proc,
            getpgid_fn=pgids.__getitem__,
        )
        is False
    )


@pytest.mark.anyio
async def test_async_owns_tcp_port_lsof_seam_fake_and_real(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `/proc` is absent, async `owns_tcp_port` runs `lsof` via AnyIO with a time limit."""
    missing_proc = tmp_path / "no-proc"

    def _lsof_match(_req: ProcessRequest) -> ProcessResult:
        return ProcessResult(
            returncode=0,
            stdout="n127.0.0.1:8822\npnotanumber\np500\np600\n",
            stderr="",
        )

    def _fake_getpgid(pid: int) -> int:
        if pid == 500:  # noqa: PLR2004  Synthetic vanished PID.
            raise ProcessLookupError
        return 42

    fake_runner = FakeAsyncProcessRunner(_lsof_match)
    assert (
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.35,
            proc_root=missing_proc,
            runner=fake_runner,
            getpgid_fn=_fake_getpgid,
        )
        is True
    )
    assert (
        await owns_tcp_port(
            999,
            8822,
            timeout_seconds=50.0,
            proc_root=missing_proc,
            runner=fake_runner,
            getpgid_fn=_fake_getpgid,
        )
        is False
    )
    assert (
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=None,
            proc_root=missing_proc,
            runner=fake_runner,
            getpgid_fn=_fake_getpgid,
        )
        is True
    )
    assert (
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.0,
            proc_root=missing_proc,
            runner=fake_runner,
            getpgid_fn=_fake_getpgid,
        )
        is False
    )

    expected_calls = 3
    assert len(fake_runner.calls) == expected_calls
    assert fake_runner.calls[0].argv == (
        "/usr/sbin/lsof",
        "-nP",
        "-iTCP:8822",
        "-sTCP:LISTEN",
        "-Fp",
    )
    assert fake_runner.calls[0].timeout_seconds == pytest.approx(0.35)
    assert fake_runner.calls[1].timeout_seconds == pytest.approx(PORT_PROBE_TIMEOUT_CAP)
    assert fake_runner.calls[2].timeout_seconds == pytest.approx(PORT_PROBE_TIMEOUT_CAP)

    timeout_runner = FakeAsyncProcessRunner(
        lambda _req: ProcessResult(
            returncode=-signal.SIGTERM, stdout="", stderr="", timed_out=True
        )
    )
    assert (
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.35,
            proc_root=missing_proc,
            runner=timeout_runner,
        )
        is False
    )

    def _fail_launch(_req: ProcessRequest) -> ProcessResult:
        msg = "No such file or directory"
        raise ToolExecutionError(msg)

    with pytest.raises(ToolExecutionError, match="/usr/sbin/lsof"):
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=1.0,
            proc_root=missing_proc,
            runner=FakeAsyncProcessRunner(_fail_launch),
        )

    # Real AnyIO process execution of the lsof path using injectable `lsof_bin` script.
    fast_lsof = tmp_path / "fake-lsof-ok"
    fast_lsof.write_text(
        "#!/bin/sh\nprintf 'p%s\\n' \"$$\"\n",
        encoding="utf-8",
    )
    fast_lsof.chmod(stat.S_IRWXU)
    assert (
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=2.0,
            proc_root=missing_proc,
            lsof_bin=str(fast_lsof),
            getpgid_fn=lambda _pid: 42,
        )
        is True
    )

    slow_pid_file = tmp_path / "slow-lsof.pid"
    slow_lsof = tmp_path / "fake-lsof-slow"
    resolved_pid = _resolve_path(slow_pid_file)
    resolved_tmp = _resolve_path(tmp_path / "slow-lsof.pid.tmp")
    slow_lsof.write_text(
        "#!/bin/sh\n"
        "PATH=/usr/bin:/bin:$PATH; export PATH\n"
        f"printf '%s\\n' \"$$\" > {shlex.quote(resolved_tmp)} && "
        f"mv {shlex.quote(resolved_tmp)} {shlex.quote(resolved_pid)}\n"
        "exec sleep 60\n",
        encoding="utf-8",
    )
    slow_lsof.chmod(stat.S_IRWXU)
    real_open = anyio.open_process
    monkeypatch.setattr(
        anyio, "open_process", _wrap_open_with_ready_file(real_open, slow_pid_file)
    )
    monkeypatch.setattr(async_proc_mod, "_LSOF_TERMINATE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(async_proc_mod, "_LSOF_DRAIN_TIMEOUT_SECONDS", 0.05)
    try:
        start = anyio.current_time()
        assert (
            await owns_tcp_port(
                42,
                8822,
                timeout_seconds=0.10,
                proc_root=missing_proc,
                lsof_bin=str(slow_lsof),
            )
            is False
        )
        assert anyio.current_time() - start < 1.0  # Proves lsof timed out promptly.
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)
    slow_pid_text = _read_nonempty_text(slow_pid_file)
    assert slow_pid_text is not None
    await _assert_process_gone(int(slow_pid_text))


@pytest.mark.anyio
async def test_fake_async_process_runner_run_contract() -> None:
    """`FakeAsyncProcessRunner.run` records calls, supports sync/async handlers, and timeouts."""
    default_runner = FakeAsyncProcessRunner()
    assert _protocol_check(default_runner) is default_runner

    res = await default_runner.run(ProcessRequest(argv=("quint", "--version")))
    assert res == ProcessResult(returncode=0, stdout="", stderr="")
    assert len(default_runner.calls) == 1
    assert default_runner.calls[0].stdio is StdioMode.CAPTURE

    res_inherit = await default_runner.run(
        ProcessRequest(argv=("quint", "--help"), stdio=StdioMode.INHERIT)
    )
    assert res_inherit == ProcessResult(returncode=0, stdout="", stderr="")
    assert default_runner.calls[1].stdio is StdioMode.INHERIT

    sync_runner = FakeAsyncProcessRunner(
        lambda req: ProcessResult(returncode=EXPECTED_NONZERO_RC, stdout=req.argv[0], stderr="err")
    )
    sync_res = await sync_runner.run(ProcessRequest(argv=("quint", "typecheck")))
    assert sync_res == ProcessResult(returncode=EXPECTED_NONZERO_RC, stdout="quint", stderr="err")

    async def _async_handler(req: ProcessRequest) -> ProcessResult:
        await anyio.sleep(0.01)
        return ProcessResult(returncode=0, stdout=" ".join(req.argv), stderr="")

    async_runner = FakeAsyncProcessRunner(_async_handler)
    async_res = await async_runner.run(ProcessRequest(argv=("quint", "test"), timeout_seconds=5.0))
    assert async_res == ProcessResult(returncode=0, stdout="quint test", stderr="")

    async_no_timeout = await async_runner.run(ProcessRequest(argv=("quint", "check")))
    assert async_no_timeout == ProcessResult(returncode=0, stdout="quint check", stderr="")

    async def _slow_handler(_req: ProcessRequest) -> ProcessResult:
        await anyio.sleep(60)
        return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

    slow_runner = FakeAsyncProcessRunner(_slow_handler)
    timed_res = await slow_runner.run(ProcessRequest(argv=("slow",), timeout_seconds=0.05))
    assert timed_res.timed_out is True
    assert timed_res.returncode == -signal.SIGTERM

    # Pre-cancelled scope cancels `FakeAsyncProcessRunner.run`.
    with anyio.CancelScope() as cancelled_scope:
        cancelled_scope.cancel()
        await default_runner.run(ProcessRequest(argv=("never",)))
    assert cancelled_scope.cancelled_caught is True


@pytest.mark.anyio
async def test_fake_async_process_runner_start_default_error_and_signals() -> None:
    """`FakeAsyncProcessRunner.start` extracts ports, tracks signals, and tears down on exit."""
    expected_port = 41_234
    runner = FakeAsyncProcessRunner()

    async with runner.start(
        ProcessRequest(argv=("apalache-mc", "server", f"--port={expected_port}"))
    ) as proc:
        _assert_active(proc)
        assert await proc.owns_tcp_port(expected_port) is True
        assert await proc.owns_tcp_port(expected_port + 1) is False
        proc.send_signal(signal.SIGINT)
    assert isinstance(proc, FakeAsyncManagedProcess)
    assert proc.terminated is True
    assert proc.signals == [int(signal.SIGINT)]
    assert proc.returncode == -signal.SIGTERM
    assert proc.result == ProcessResult(returncode=-signal.SIGTERM, stdout="", stderr="")
    assert await proc.owns_tcp_port(expected_port) is False
    # Sending signal after termination is ignored.
    proc.send_signal(signal.SIGTERM)
    assert proc.signals == [int(signal.SIGINT)]

    err_holder: list[FakeAsyncManagedProcess] = []

    async def _raise_in_fake() -> None:
        async with runner.start(ProcessRequest(argv=("quint", "verify"))) as err_proc:
            assert isinstance(err_proc, FakeAsyncManagedProcess)
            err_holder.append(err_proc)
            assert await err_proc.owns_tcp_port(expected_port) is False
            msg = "fake-err"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="fake-err"):
        await _raise_in_fake()
    assert err_holder[0].terminated is True


@pytest.mark.anyio
async def test_fake_async_process_runner_start_wait_and_finish() -> None:
    """`FakeAsyncManagedProcess` supports concurrent `wait()`, `finish()`, and `terminate()`."""
    expected_port = 41_234
    long_proc = FakeAsyncManagedProcess(owned_ports={expected_port})
    custom_runner = FakeAsyncProcessRunner(start_handler=lambda _req: long_proc)
    waited_codes: list[int] = []

    async def _waiter(handle: AsyncManagedProcess) -> None:
        waited_codes.append(await handle.wait())

    async with custom_runner.start(ProcessRequest(argv=("server",))) as managed:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_waiter, managed)
            tg.start_soon(_waiter, managed)
            await anyio.sleep(0.02)
            long_proc.finish(ProcessResult(returncode=1, stdout="bye", stderr="crash"))
        assert waited_codes == [1, 1]
        assert managed.returncode == 1
        assert await managed.owns_tcp_port(expected_port) is False
        term_res = await managed.terminate()
        assert term_res == ProcessResult(returncode=1, stdout="bye", stderr="crash")
        assert await managed.wait() == 1
    assert long_proc.terminated is True

    # Calling `finish()` before `wait()` transitions immediately without creating an event.
    pre_finished = FakeAsyncManagedProcess(owned_ports={expected_port})
    pre_finished.finish(ProcessResult(returncode=0, stdout="ready", stderr=""))
    assert await pre_finished.wait() == 0


@pytest.mark.anyio
async def test_fake_async_process_runner_start_handlers_and_cancellation() -> None:
    """`FakeAsyncProcessRunner.start` supports async handlers and tears down on cancellation."""
    expected_port = 41_234
    cancel_proc = FakeAsyncManagedProcess(owned_ports={expected_port})
    cancel_runner = FakeAsyncProcessRunner(start_handler=lambda _req: cancel_proc)
    with anyio.move_on_after(0.05) as scope:
        async with cancel_runner.start(ProcessRequest(argv=("server",))) as live:
            await live.wait()
    assert scope.cancelled_caught is True
    assert cancel_proc.terminated is True

    # Async `start_handler` + custom `wait_handler`.
    wait_called = False

    async def _wait_cb(_proc: FakeAsyncManagedProcess) -> ProcessResult:
        nonlocal wait_called
        wait_called = True
        await anyio.sleep(0.01)
        return ProcessResult(returncode=TRAPPED_EXIT_CODE, stdout="done", stderr="")

    async def _async_start(_req: ProcessRequest) -> AsyncManagedProcess:
        await anyio.sleep(0.01)
        return FakeAsyncManagedProcess(wait_handler=_wait_cb)

    async_start_runner = FakeAsyncProcessRunner(start_handler=_async_start)
    async with async_start_runner.start(ProcessRequest(argv=("custom",))) as custom_proc:
        assert await custom_proc.wait() == TRAPPED_EXIT_CODE
    assert wait_called is True
    assert custom_proc.result == ProcessResult(
        returncode=TRAPPED_EXIT_CODE, stdout="done", stderr=""
    )

    # Cancellation during async `start_handler` still terminates the created fake process.
    mid_cancel_proc = FakeAsyncManagedProcess(owned_ports={expected_port})
    scope_holder: list[anyio.CancelScope] = []

    async def _cancelling_start(_req: ProcessRequest) -> AsyncManagedProcess:
        scope_holder[0].cancel()
        return mid_cancel_proc

    mid_runner: Callable[[ProcessRequest], Awaitable[AsyncManagedProcess]] = _cancelling_start
    fake_mid = FakeAsyncProcessRunner(start_handler=mid_runner)
    with anyio.CancelScope() as mid_scope:
        scope_holder.append(mid_scope)
        async with fake_mid.start(ProcessRequest(argv=("server",))):
            pass  # pragma: no cover
    assert mid_scope.cancelled_caught is True
    assert mid_cancel_proc.terminated is True


@pytest.mark.anyio
async def test_async_runner_start_kills_descendant_outliving_leader(tmp_path: Path) -> None:
    """`start()` scope exit kills a SIGTERM-ignoring descendant even after the leader exits 0."""
    pid_file = tmp_path / "start-descendant.pid"
    sigterm_marker = tmp_path / "start-descendant.sigterm"
    desc_code = _sigterm_ignoring_descendant_code(pid_file, sigterm_marker)
    leader_code = "\n".join(
        [
            "import pathlib, subprocess, sys, time",
            f"subprocess.Popen([sys.executable, '-I', '-c', {desc_code!r}])",
            f"ready = pathlib.Path({str(pid_file)!r})",
            "deadline = time.monotonic() + 10.0",
            (
                "while (not ready.is_file() or not ready.read_text(encoding='utf-8').strip()) "
                "and time.monotonic() < deadline:"
            ),
            "    time.sleep(0.01)",
            "print('managed-leader-done')",
        ]
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)

    async with runner.start(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", leader_code),
            env={"PATH": "/usr/bin:/bin"},
        )
    ) as proc:
        assert await proc.wait() == 0

    assert proc.result == ProcessResult(
        returncode=0,
        stdout="managed-leader-done\n",
        stderr="",
    )
    assert _read_nonempty_text(sigterm_marker) == "sigterm-ignored"
    pid_text = _read_nonempty_text(pid_file)
    assert pid_text is not None
    await _assert_process_gone(int(pid_text))
