# Copyright 2026 Steven Cutting
"""Dual-backend regression tests for PR #26 review findings (parity, cancellation, budgets)."""

import contextlib
import errno
import json
import os
import select
import shlex
import signal
import stat
import sys
import tempfile
from pathlib import Path
from typing import IO, TYPE_CHECKING, Literal, ParamSpec

import anyio
import anyio.abc
import pytest

import smolquint.process as proc_mod
from smolquint.errors import ToolExecutionError
from smolquint.fakes import FakeManagedProcess, FakeProcessRunner
from smolquint.process import (
    AnyioProcessRunner,
    ManagedProcess,
    ProcessRequest,
    ProcessResult,
    StdioMode,
    owns_tcp_port,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_P = ParamSpec("_P")


def _read_nonempty(path: Path) -> str | None:
    """Return stripped text when `path` is a non-empty regular file, else None."""
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


async def _wait_for_file(path: Path, *, timeout_seconds: float = 5.0) -> None:
    """Wait asynchronously until `path` exists with non-empty content."""
    with anyio.move_on_after(timeout_seconds):
        while True:
            if _read_nonempty(path) is not None:
                return
            await anyio.sleep(0.02)
    msg = f"file {path} did not appear within {timeout_seconds}s"
    raise AssertionError(msg)


async def _assert_process_gone(pid: int, *, timeout_seconds: float = 5.0) -> None:
    """Assert `pid` disappears within `timeout_seconds`."""
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await anyio.sleep(0.02)
    msg = f"process {pid} still exists after {timeout_seconds}s"
    raise AssertionError(msg)


def _wrap_open(
    open_fn: "Callable[_P, Awaitable[anyio.abc.Process]]",
    on_open: "Callable[[anyio.abc.Process], Awaitable[None]]",
) -> "Callable[_P, Awaitable[anyio.abc.Process]]":
    """Wrap `anyio.open_process` with an async post-spawn hook preserving types."""

    async def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> anyio.abc.Process:
        proc = await open_fn(*args, **kwargs)
        await on_open(proc)
        return proc

    return _wrapped


def _wrap_open_on_error(
    open_fn: "Callable[_P, Awaitable[anyio.abc.Process]]",
    on_error: "Callable[[], None]",
) -> "Callable[_P, Awaitable[anyio.abc.Process]]":
    """Wrap `anyio.open_process` to run `on_error` when spawn raises OSError."""

    async def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> anyio.abc.Process:
        try:
            return await open_fn(*args, **kwargs)
        except OSError:
            on_error()
            raise

    return _wrapped


class _WrappedTempFile:
    """File-like wrapper around a real TemporaryFile allowing read error or delay injection."""

    def __init__(
        self,
        inner: IO[bytes],
        *,
        read_error: OSError | None = None,
        read_delay_seconds: float = 0.0,
        on_read_start: "Callable[[], None] | None" = None,
    ) -> None:
        self._inner = inner
        self._read_error = read_error
        self._read_delay_seconds = read_delay_seconds
        self._on_read_start = on_read_start

    def fileno(self) -> int:
        return self._inner.fileno()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._inner.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        if self._on_read_start is not None:
            self._on_read_start()
        if self._read_delay_seconds > 0:
            select.select([], [], [], self._read_delay_seconds)
        if self._read_error is not None:
            raise self._read_error
        return self._inner.read(size)

    def close(self) -> None:
        self._inner.close()

    @property
    def closed(self) -> bool:
        return self._inner.closed


class _StubReceiveStream(anyio.abc.ByteReceiveStream):
    """Minimal ByteReceiveStream recording whether `aclose()` was called."""

    def __init__(self) -> None:
        self.closed = False

    async def receive(self, max_bytes: int = 65536) -> bytes:
        del max_bytes
        raise anyio.EndOfStream

    async def aclose(self) -> None:
        self.closed = True


class _UnreapedStubProcess(anyio.abc.Process):
    """Stub Process whose reap notification is held forever so `returncode` stays None."""

    def __init__(self) -> None:
        self._stdout = _StubReceiveStream()
        self._stderr = _StubReceiveStream()
        self.aclose_called = False

    async def aclose(self) -> None:
        self.aclose_called = True
        with anyio.move_on_after(5.0, shield=True):
            await anyio.sleep(5.0)

    async def wait(self) -> int:
        await anyio.sleep(60)
        return 0  # pragma: no cover

    def terminate(self) -> None:
        return

    def kill(self) -> None:
        return

    def send_signal(self, sig: signal.Signals) -> None:
        del sig

    @property
    def pid(self) -> int:
        return 999_999_999

    @property
    def returncode(self) -> int | None:
        return None

    @property
    def stdin(self) -> anyio.abc.ByteSendStream | None:
        return None

    @property
    def stdout(self) -> anyio.abc.ByteReceiveStream | None:
        return self._stdout

    @property
    def stderr(self) -> anyio.abc.ByteReceiveStream | None:
        return self._stderr


@pytest.mark.anyio
async def test_finding_01_cancel_during_shielded_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation arriving during shielded teardown is never swallowed on run() or start()."""
    runner = AnyioProcessRunner(terminate_grace_seconds=0.06)
    real_killpg = os.killpg
    sleep_argv = ("/bin/sh", "-c", "exec sleep 60")
    clean_env = {"PATH": "/usr/bin:/bin"}

    def _install_cancel_on_term(scope_box: list[anyio.CancelScope]) -> list[bool]:
        fired = [False]

        def _hook(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM and not fired[0]:
                fired[0] = True
                scope_box[0].cancel()
            real_killpg(pgid, sig)

        monkeypatch.setattr(os, "killpg", _hook)
        return fired

    # 1a. Captured `run()` cancelled while shielded SIGTERM teardown runs.
    cap_box: list[anyio.CancelScope] = []
    fired_cap = _install_cancel_on_term(cap_box)
    try:
        with anyio.CancelScope() as scope_cap:
            cap_box.append(scope_cap)
            await runner.run(ProcessRequest(argv=sleep_argv, env=clean_env, timeout_seconds=0.03))
    finally:
        monkeypatch.setattr(os, "killpg", real_killpg)
    assert fired_cap[0] is True
    assert scope_cap.cancelled_caught is True

    # 1b. Inherited `run()` cancelled while shielded SIGTERM teardown runs.
    inherit_box: list[anyio.CancelScope] = []
    fired_inherit = _install_cancel_on_term(inherit_box)
    try:
        with anyio.CancelScope() as scope_inherit:
            inherit_box.append(scope_inherit)
            await runner.run(
                ProcessRequest(
                    argv=sleep_argv,
                    env=clean_env,
                    timeout_seconds=0.03,
                    stdio=StdioMode.INHERIT,
                )
            )
    finally:
        monkeypatch.setattr(os, "killpg", real_killpg)
    assert fired_inherit[0] is True
    assert scope_inherit.cancelled_caught is True

    # 1c. `start()` normal context exit cancelled during shielded teardown -> raises Cancelled.
    start_box: list[anyio.CancelScope] = []
    fired_start = _install_cancel_on_term(start_box)
    try:
        with anyio.CancelScope() as scope_start:
            start_box.append(scope_start)
            async with runner.start(ProcessRequest(argv=sleep_argv, env=clean_env)):
                pass
    finally:
        monkeypatch.setattr(os, "killpg", real_killpg)
    assert fired_start[0] is True
    assert scope_start.cancelled_caught is True


@pytest.mark.anyio
async def test_finding_01_body_exception_preserved_and_spawn_error_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagating body errors stay intact; failed spawn under pending cancel raises Cancelled."""
    runner = AnyioProcessRunner(terminate_grace_seconds=0.06)
    real_killpg = os.killpg
    real_open = anyio.open_process

    # 1d. `start()` propagating body exception is preserved even if cancel hits during __aexit__.
    body_scope: list[anyio.CancelScope] = []
    fired_body = False

    def _cancel_on_killpg_body(pgid: int, sig: int) -> None:
        nonlocal fired_body
        if sig == signal.SIGTERM and not fired_body:
            fired_body = True
            body_scope[0].cancel()
        real_killpg(pgid, sig)

    async def _raise_in_start() -> None:
        async with runner.start(
            ProcessRequest(argv=("/bin/sh", "-c", "exec sleep 60"), env={"PATH": "/usr/bin:/bin"})
        ):
            msg = "body-error-preserved"
            raise RuntimeError(msg)

    monkeypatch.setattr(os, "killpg", _cancel_on_killpg_body)
    try:
        with anyio.CancelScope() as scope_body:
            body_scope.append(scope_body)
            with pytest.raises(RuntimeError, match="body-error-preserved"):
                await _raise_in_start()
    finally:
        monkeypatch.setattr(os, "killpg", real_killpg)
    assert fired_body is True
    assert scope_body.cancelled_caught is False

    # 1e. Failed spawn OSError while caller cancel is pending raises Cancelled, not ToolError.
    spawn_scope: list[anyio.CancelScope] = []

    def _cancel_spawn_scope() -> None:
        spawn_scope[0].cancel()

    monkeypatch.setattr(
        anyio,
        "open_process",
        _wrap_open_on_error(real_open, _cancel_spawn_scope),
    )
    with anyio.CancelScope() as scope_spawn:
        spawn_scope.append(scope_spawn)
        await runner.run(ProcessRequest(argv=("/nonexistent/smolquint-cancel-exec",)))
    assert scope_spawn.cancelled_caught is True


@pytest.mark.anyio
async def test_finding_02_captured_run_waits_for_descendant_pipe_eof() -> None:
    """Captured `run()` waits for pipe EOF after leader exits, matching `communicate(timeout)`."""
    runner = AnyioProcessRunner(terminate_grace_seconds=0.1)
    result = await runner.run(
        ProcessRequest(
            argv=("/bin/sh", "-c", "(sleep 0.08; printf 'from-worker\\n') & exit 0"),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=5.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0
    assert result.stdout == "from-worker\n"


@pytest.mark.anyio
async def test_finding_03_captured_run_translates_universal_newlines() -> None:
    """Captured `run()` translates CRLF and lone CR to LF like sync `text=True`."""
    runner = AnyioProcessRunner()
    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'line1\\r\\nline2\\rline3\\n'); "
        "sys.stderr.buffer.write(b'err1\\r\\nerr2\\r'); "
        "sys.stdout.buffer.flush(); sys.stderr.buffer.flush()"
    )

    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", script),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=5.0,
        )
    )

    assert result.returncode == 0
    assert result.stdout == "line1\nline2\nline3\n"
    assert result.stderr == "err1\nerr2\n"


@pytest.mark.anyio
@pytest.mark.parametrize("use_start", [False, True])
async def test_finding_04_real_cancel_during_registration_kills_leader_and_descendant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    use_start: bool,
) -> None:
    """Cancellation arriving during registration after OS spawn tears down leader + descendant."""
    pids_file = tmp_path / f"reg-cancel-{use_start}.pids"
    sigterm_marker = tmp_path / f"reg-cancel-{use_start}.sigterm"
    grand_code = "\n".join(
        [
            "import os, pathlib, signal, time",
            "def _on_term(_s, _f):",
            f"    pathlib.Path({str(sigterm_marker)!r}).write_text('ignored', encoding='utf-8')",
            "signal.signal(signal.SIGTERM, _on_term)",
            f"pathlib.Path({str(pids_file)!r}).write_text(",
            "    f'{os.getppid()}\\n{os.getpid()}\\n', encoding='utf-8'",
            ")",
            "while True:",
            "    time.sleep(60)",
        ]
    )
    leader_code = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-I', '-c', {grand_code!r}]); "
        "time.sleep(60)"
    )

    real_open = anyio.open_process
    active_scope: list[anyio.CancelScope] = []

    async def _cancel_mid_registration(_proc: anyio.abc.Process) -> None:
        # Wait until BOTH real leader and SIGTERM-trapping descendant are running in the OS,
        # then cancel caller scope BEFORE `open_process` finishes registration!
        await _wait_for_file(pids_file)
        active_scope[0].cancel()
        await anyio.sleep(0.01)

    monkeypatch.setattr(anyio, "open_process", _wrap_open(real_open, _cancel_mid_registration))
    runner = AnyioProcessRunner(terminate_grace_seconds=0.06)
    req = ProcessRequest(
        argv=(sys.executable, "-I", "-c", leader_code),
        env={"PATH": "/usr/bin:/bin"},
    )

    with anyio.CancelScope() as scope:
        active_scope.append(scope)
        if use_start:
            async with runner.start(req):
                pass  # pragma: no cover
        else:
            await runner.run(req)

    assert scope.cancelled_caught is True
    assert _read_nonempty(sigterm_marker) == "ignored"
    raw_pids = _read_nonempty(pids_file)
    assert raw_pids is not None
    leader_pid, grand_pid = (int(line) for line in raw_pids.splitlines())
    await _assert_process_gone(leader_pid)
    await _assert_process_gone(grand_pid)


@pytest.mark.anyio
async def test_finding_05_single_teardown_pass_when_killpg_returns_eperm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When killpg(0) succeeds and TERM/KILL raise EPERM, captured `run()` escalates only once."""
    ready_file = tmp_path / "eperm.ready"
    code = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    real_killpg = os.killpg
    sent_signals: list[int] = []
    captured_procs: list[anyio.abc.Process] = []

    def _eperm_killpg(pgid: int, sig: int) -> None:
        if captured_procs and pgid == captured_procs[0].pid:
            if sig == 0:
                return
            sent_signals.append(sig)
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real_killpg(pgid, sig)

    real_open = anyio.open_process

    async def _record_proc(proc: anyio.abc.Process) -> None:
        captured_procs.append(proc)
        await _wait_for_file(ready_file)

    monkeypatch.setattr(anyio, "open_process", _wrap_open(real_open, _record_proc))
    monkeypatch.setattr(os, "killpg", _eperm_killpg)
    # Use small floor so test runs fast without weakening the single-pass assertion.
    monkeypatch.setattr(proc_mod, "_KILL_WAIT_FLOOR_SECONDS", 0.05)

    runner = AnyioProcessRunner(terminate_grace_seconds=0.05, drain_timeout_seconds=0.05)
    try:
        result = await runner.run(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", code),
                env={"PATH": "/usr/bin:/bin"},
                timeout_seconds=0.05,
            )
        )
    finally:
        monkeypatch.setattr(os, "killpg", real_killpg)
        if captured_procs:
            proc = captured_procs[0]
            with contextlib.suppress(ProcessLookupError, PermissionError):
                real_killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            await proc.aclose()
            await _assert_process_gone(proc.pid)

    assert result.timed_out is True
    assert sent_signals == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.anyio
async def test_finding_06_finite_teardown_budget_and_skip_unreaped_aclose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overflowing teardown budgets are rejected; un-reaped processes never call `aclose()`."""
    with pytest.raises(ValueError, match="terminate_grace_seconds"):
        AnyioProcessRunner(terminate_grace_seconds=1e308)

    monkeypatch.setattr(proc_mod, "_KILL_WAIT_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(proc_mod, "_CLOSE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(proc_mod, "_process_group_alive", lambda _pgid: False)
    monkeypatch.setattr(proc_mod, "_signal_process_group", lambda _pgid, _sig: None)

    stub_proc = _UnreapedStubProcess()
    grace = 0.05
    start = anyio.current_time()
    await proc_mod._teardown_and_close_process(  # noqa: SLF001  Direct teardown seam test.
        stub_proc,
        grace_seconds=grace,
    )
    elapsed = anyio.current_time() - start

    assert stub_proc.aclose_called is False
    assert isinstance(stub_proc.stdout, _StubReceiveStream)
    assert isinstance(stub_proc.stderr, _StubReceiveStream)
    assert stub_proc.stdout.closed is True
    assert stub_proc.stderr.closed is True
    assert elapsed < 0.5  # noqa: PLR2004  Must stay within teardown budget, not 5s aclose shield.


@pytest.mark.anyio
async def test_finding_07_concurrent_terminate_preserves_owner_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent `terminate()` waiters never close owner files or lose stdout."""
    real_temp = tempfile.TemporaryFile
    first_read_started = False
    created: list[_WrappedTempFile] = []

    def _delayed_stdout_temp(*, mode: str = "w+b") -> _WrappedTempFile:
        delay = 0.12 if not created else 0.0

        def _mark() -> None:
            nonlocal first_read_started
            first_read_started = True

        wrapper = _WrappedTempFile(
            real_temp(mode=mode),
            read_delay_seconds=delay,
            on_read_start=_mark if not created else None,
        )
        created.append(wrapper)
        return wrapper

    monkeypatch.setattr(tempfile, "TemporaryFile", _delayed_stdout_temp)
    monkeypatch.setattr(proc_mod, "_KILL_WAIT_FLOOR_SECONDS", 0.05)
    monkeypatch.setattr(proc_mod, "_CLOSE_TIMEOUT_SECONDS", 0.05)
    runner = AnyioProcessRunner(terminate_grace_seconds=0.05)

    owner_results: list[ProcessResult] = []
    shared_waiter_results: list[ProcessResult] = []
    waiter_cancelled = False

    async def _owner(proc: ManagedProcess) -> None:
        owner_results.append(await proc.terminate())

    async def _cancelling_waiter(proc: ManagedProcess) -> None:
        nonlocal waiter_cancelled
        await anyio.sleep(0.02)
        with anyio.move_on_after(0.03) as waiter_scope:
            await proc.terminate()
        waiter_cancelled = waiter_scope.cancelled_caught

    async def _sharing_waiter(proc: ManagedProcess) -> None:
        await anyio.sleep(0.02)
        shared_waiter_results.append(await proc.terminate())

    async with runner.start(
        ProcessRequest(argv=("/bin/sh", "-c", "printf 'important-server-log\\n'"))
    ) as proc:
        assert await proc.wait() == 0
        async with anyio.create_task_group() as tg:
            tg.start_soon(_owner, proc)
            tg.start_soon(_cancelling_waiter, proc)
            tg.start_soon(_sharing_waiter, proc)

    expected = ProcessResult(
        returncode=0, stdout="important-server-log\n", stderr="", timed_out=False
    )
    assert first_read_started is True
    assert waiter_cancelled is True
    assert owner_results == [expected]
    assert shared_waiter_results == [expected]
    assert proc.result == expected
    assert all(fh.closed for fh in created)


@pytest.mark.anyio
async def test_finding_08_start_context_is_single_use_for_real_and_fake(tmp_path: Path) -> None:
    """Entering a `start()` context manager twice (nested or sequential) raises RuntimeError."""
    pid_file = tmp_path / "single-use.pid"
    real_runner = AnyioProcessRunner(terminate_grace_seconds=0.15)
    real_cm = real_runner.start(
        ProcessRequest(
            argv=(
                sys.executable,
                "-I",
                "-c",
                (
                    "import os, pathlib, time; "
                    f"pathlib.Path({str(pid_file)!r}).write_text("
                    "str(os.getpid()), encoding='utf-8'); "
                    "time.sleep(60)"
                ),
            ),
            env={"PATH": "/usr/bin:/bin"},
        )
    )

    async def _reenter_real() -> None:
        async with real_cm:
            pass  # pragma: no cover

    async with real_cm as first_proc:
        await _wait_for_file(pid_file)
        with pytest.raises(RuntimeError, match="more than once"):
            await _reenter_real()
        first_pid = first_proc.pid
    await _assert_process_gone(first_pid)

    with pytest.raises(RuntimeError, match="more than once"):
        await _reenter_real()

    # Same single-use contract on FakeProcessRunner.
    fake_runner = FakeProcessRunner()
    fake_cm = fake_runner.start(ProcessRequest(argv=("apalache-mc", "server", "--port=41234")))

    async def _reenter_fake() -> None:
        async with fake_cm:
            pass  # pragma: no cover

    async with fake_cm as fake_proc:
        with pytest.raises(RuntimeError, match="more than once"):
            await _reenter_fake()
    assert isinstance(fake_proc, FakeManagedProcess)
    assert fake_proc.terminated is True

    with pytest.raises(RuntimeError, match="more than once"):
        await _reenter_fake()


def _build_fake_proc_with_many_pids(tmp_path: Path, port: int) -> Path:
    """Create a synthetic `/proc` tree with 30 non-matching PIDs and matching PID 230."""
    fake_proc = tmp_path / "proc"
    (fake_proc / "net").mkdir(parents=True)
    port_hex = f"{port:04X}"
    (fake_proc / "net" / "tcp").write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr "
        "tm->when retrnsmt uid timeout inode\n"
        f"   0: 0100007F:{port_hex} 00000000:0000 0A 0:0 0:0 0 1000 0 77777 1\n",
        encoding="utf-8",
    )
    for pid_num in range(200, 230):
        (fake_proc / str(pid_num) / "fd").mkdir(parents=True)
        (fake_proc / str(pid_num) / "fd" / "3").symlink_to("socket:[11111]")
    (fake_proc / "230" / "fd").mkdir(parents=True)
    (fake_proc / "230" / "fd" / "3").symlink_to("socket:[77777]")
    return fake_proc


@pytest.mark.anyio
async def test_finding_09_proc_probe_shared_limiter_and_deadline(tmp_path: Path) -> None:
    """`/proc` probe shares runner's lazy CapacityLimiter and enforces a monotonic deadline."""
    port = 44_321
    fake_proc = _build_fake_proc_with_many_pids(tmp_path, port)

    # 9a. Shared runner-owned CapacityLimiter caps 6 concurrent probes to 2 workers.
    limited_runner = AnyioProcessRunner(thread_limiter_tokens=2)
    active: list[int] = []
    peaks: list[int] = []

    def _counting_getpgid(pid: int) -> int:
        if pid == 230:  # noqa: PLR2004  Target matching PID.
            active.append(1)
            peaks.append(len(active))
            try:
                select.select([], [], [], 0.05)
            finally:
                active.pop()
            return 42
        return 999

    results: list[bool] = []

    async def _probe_once() -> None:
        results.append(
            await owns_tcp_port(
                42,
                port,
                proc_root=fake_proc,
                runner=limited_runner,
                getpgid_fn=_counting_getpgid,
            )
        )

    async with anyio.create_task_group() as tg:
        for _ in range(6):
            tg.start_soon(_probe_once)

    expected_probe_count = 6
    max_allowed_workers = 2
    assert results == [True] * expected_probe_count
    assert max(peaks) <= max_allowed_workers

    # 9b. Monotonic deadline stops a slow scan promptly instead of walking all 30 PIDs.
    def _slow_getpgid(_pid: int) -> int:
        select.select([], [], [], 0.02)
        return 999

    start = anyio.current_time()
    owned = await owns_tcp_port(
        42,
        port,
        timeout_seconds=0.04,
        proc_root=fake_proc,
        runner=limited_runner,
        getpgid_fn=_slow_getpgid,
    )
    elapsed = anyio.current_time() - start
    assert owned is False
    assert elapsed < 0.3  # noqa: PLR2004  Proves scan stopped at deadline, not after 0.6s.


@pytest.mark.anyio
async def test_finding_09_proc_probe_cancel_during_scan(tmp_path: Path) -> None:
    """Cancellation arriving during a `/proc` worker scan raises Cancelled, not True."""
    port = 44_321
    fake_proc = _build_fake_proc_with_many_pids(tmp_path, port)
    limited_runner = AnyioProcessRunner(thread_limiter_tokens=2)
    scan_started = anyio.Event()

    def _blocking_match_getpgid(pid: int) -> int:
        if pid == 230:  # noqa: PLR2004  Matching PID after delay.
            select.select([], [], [], 0.08)
            return 42
        return 999

    async def _run_probe() -> None:
        scan_started.set()
        await owns_tcp_port(
            42,
            port,
            proc_root=fake_proc,
            runner=limited_runner,
            getpgid_fn=_blocking_match_getpgid,
        )

    with anyio.CancelScope() as cancel_scope:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_probe)
            await scan_started.wait()
            await anyio.sleep(0.02)
            cancel_scope.cancel()
    assert cancel_scope.cancelled_caught is True


@pytest.mark.anyio
async def test_finding_10_term_ignoring_lsof_uses_short_teardown_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SIGTERM-ignoring `lsof` uses a short probe teardown grace (not the 2.0s default)."""
    missing_proc = tmp_path / "no-proc"
    pid_file = tmp_path / "stubborn-lsof.pid"
    tmp_pid = tmp_path / "stubborn-lsof.pid.tmp"
    stubborn_lsof = tmp_path / "fake-lsof-term-ign"
    stubborn_lsof.write_text(
        "#!/bin/sh\n"
        "PATH=/usr/bin:/bin:$PATH; export PATH\n"
        "trap '' TERM\n"
        f"printf '%s\\n' \"$$\" > {shlex.quote(str(tmp_pid.resolve()))} && "
        f"mv {shlex.quote(str(tmp_pid.resolve()))} {shlex.quote(str(pid_file.resolve()))}\n"
        "while true; do sleep 60; done\n",
        encoding="utf-8",
    )
    stubborn_lsof.chmod(stat.S_IRWXU)

    real_open = anyio.open_process

    async def _wait_ready(_proc: anyio.abc.Process) -> None:
        await _wait_for_file(pid_file)

    monkeypatch.setattr(anyio, "open_process", _wrap_open(real_open, _wait_ready))
    monkeypatch.setattr(proc_mod, "_LSOF_TIMEOUT_SECONDS", 0.25)
    monkeypatch.setattr(proc_mod, "_LSOF_TERMINATE_GRACE_SECONDS", 0.08)
    monkeypatch.setattr(proc_mod, "_LSOF_DRAIN_TIMEOUT_SECONDS", 0.05)
    try:
        # Full 0.15s wait + 0.08s short probe grace (~0.25s), far below default 2.15s.
        start = anyio.current_time()
        owned = await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.15,
            proc_root=missing_proc,
            lsof_bin=str(stubborn_lsof),
        )
        elapsed = anyio.current_time() - start
        assert owned is False
        # The measured time also covers shell startup and the readiness wait, so the bound
        # only needs to separate the short probe grace from the 2.0s default grace.
        assert elapsed < 1.5  # noqa: PLR2004  Short probe grace, far below default 2.0s.
        pid_text = _read_nonempty(pid_file)
        assert pid_text is not None
        await _assert_process_gone(int(pid_text))

        # Capped at 0.25s + 0.08s short probe grace (~0.35s), proving cap clamping + short grace.
        pid_file.unlink()
        start_cap = anyio.current_time()
        owned_cap = await owns_tcp_port(
            42,
            8822,
            timeout_seconds=50.0,
            proc_root=missing_proc,
            lsof_bin=str(stubborn_lsof),
        )
        elapsed_cap = anyio.current_time() - start_cap
        assert owned_cap is False
        assert elapsed_cap < 1.0  # Cap 0.25s + 0.08s short grace, not 50s or 2.0s default grace.
        pid_text_cap = _read_nonempty(pid_file)
        assert pid_text_cap is not None
        await _assert_process_gone(int(pid_text_cap))
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)


@pytest.mark.anyio
async def test_finding_11_capture_read_eio_and_nonblocking_worker_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capture-read EIO closes both fds & retries consistently; large reads do not block loop."""
    real_temp = tempfile.TemporaryFile

    # 11a. EIO on first capture file closes BOTH stdout and stderr, and retry raises same OSError.
    eio_handles: list[_WrappedTempFile] = []

    def _eio_first_temp(*, mode: str = "w+b") -> _WrappedTempFile:
        err = OSError(errno.EIO, "Input/output error") if not eio_handles else None
        wrapped = _WrappedTempFile(real_temp(mode=mode), read_error=err)
        eio_handles.append(wrapped)
        return wrapped

    monkeypatch.setattr(tempfile, "TemporaryFile", _eio_first_temp)
    runner = AnyioProcessRunner(terminate_grace_seconds=0.15)
    req = ProcessRequest(
        argv=(sys.executable, "-I", "-c", "print('hi')"),
        env={"PATH": "/usr/bin:/bin"},
    )

    eio_proc_holder: list[ManagedProcess] = []

    async def _run_eio_scope() -> None:
        async with runner.start(req) as proc:
            eio_proc_holder.append(proc)
            assert await proc.wait() == 0

    with pytest.raises(OSError, match="Input/output error"):
        await _run_eio_scope()

    expected_two = 2
    assert len(eio_handles) == expected_two
    assert all(fh.closed for fh in eio_handles)

    # Retried terminate() re-raises the recorded OSError (not ValueError on closed file).
    with pytest.raises(OSError, match="Input/output error"):
        await eio_proc_holder[0].terminate()

    # 11b. Slow capture read offloaded via to_thread does not stall a 10ms heartbeat task.
    slow_handles: list[_WrappedTempFile] = []

    def _slow_read_temp(*, mode: str = "w+b") -> _WrappedTempFile:
        delay = 0.12 if not slow_handles else 0.0
        wrapped = _WrappedTempFile(real_temp(mode=mode), read_delay_seconds=delay)
        slow_handles.append(wrapped)
        return wrapped

    monkeypatch.setattr(tempfile, "TemporaryFile", _slow_read_temp)
    ticks = 0
    done = anyio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await anyio.sleep(0.01)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_heartbeat)
        try:
            async with runner.start(req) as proc:
                assert await proc.wait() == 0
                result = await proc.terminate()
                assert result == ProcessResult(returncode=0, stdout="hi\n", stderr="")
        finally:
            done.set()

    min_expected_ticks = 3
    assert ticks >= min_expected_ticks


@pytest.mark.anyio
async def test_finding_12_fake_fidelity_concurrent_wait_empty_argv_inherit_zero_probe() -> None:
    """FakeProcessRunner/ManagedProcess match real runner contracts on edge cases."""
    runner = FakeProcessRunner(
        lambda _req: ProcessResult(returncode=0, stdout="noisy-out", stderr="noisy-err")
    )

    # 12a. Reject empty argv on both `run()` and `start()`.
    with pytest.raises(ToolExecutionError, match="empty"):
        await runner.run(ProcessRequest(argv=()))

    async def _start_empty() -> None:
        async with runner.start(ProcessRequest(argv=())):
            pass  # pragma: no cover

    with pytest.raises(ToolExecutionError, match="empty"):
        await _start_empty()

    # 12b. `StdioMode.INHERIT` produces empty stdout/stderr on both `run()` and `start()`.
    inherit_res = await runner.run(
        ProcessRequest(argv=("quint", "--help"), stdio=StdioMode.INHERIT)
    )
    assert inherit_res == ProcessResult(returncode=0, stdout="", stderr="")

    noisy_fake = FakeManagedProcess(
        exit_result=ProcessResult(returncode=0, stdout="noisy", stderr="err")
    )
    inherit_start_runner = FakeProcessRunner(start_handler=lambda _req: noisy_fake)
    async with inherit_start_runner.start(
        ProcessRequest(argv=("quint", "--help"), stdio=StdioMode.INHERIT)
    ) as inherit_proc:
        assert await inherit_proc.wait() == 0
    assert inherit_proc.result == ProcessResult(returncode=0, stdout="", stderr="")

    # 12c. Exhausted `timeout_seconds <= 0` port probe returns False even when port is owned.
    port_proc = FakeManagedProcess(owned_ports={41_234})
    assert await port_proc.owns_tcp_port(41_234, timeout_seconds=0.0) is False
    assert await port_proc.owns_tcp_port(41_234, timeout_seconds=-1.0) is False
    assert await port_proc.owns_tcp_port(41_234, timeout_seconds=1.0) is True

    # 12d. Two concurrent `wait()` calls run `wait_handler` exactly once and agree on exit code.
    handler_calls = 0

    async def _single_transition(_proc: FakeManagedProcess) -> ProcessResult:
        nonlocal handler_calls
        handler_calls += 1
        await anyio.sleep(0.03)
        return ProcessResult(returncode=handler_calls, stdout="once", stderr="")

    shared_proc = FakeManagedProcess(wait_handler=_single_transition)
    wait_runner = FakeProcessRunner(start_handler=lambda _req: shared_proc)
    observed: list[int] = []

    async def _do_wait(handle: ManagedProcess) -> None:
        observed.append(await handle.wait())

    async with wait_runner.start(ProcessRequest(argv=("worker",))) as managed:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_do_wait, managed)
            tg.start_soon(_do_wait, managed)
        assert managed.returncode == 1

    assert handler_calls == 1
    assert observed == [1, 1]
    assert managed.result == ProcessResult(returncode=1, stdout="once", stderr="")


@pytest.mark.anyio
async def test_round3_a_lsof_probe_keeps_normal_spawn_backstop_and_returns_false_on_spawn_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`owns_tcp_port` never shortens the spawn backstop and returns False on spawn timeout."""
    missing_proc = tmp_path / "no-proc"
    desc_pid_file = tmp_path / "lsof-desc.pid"
    lsof_script = tmp_path / "fake-lsof-desc"
    resolved_desc = str(desc_pid_file.resolve())
    resolved_tmp = str((tmp_path / "lsof-desc.pid.tmp").resolve())
    lsof_script.write_text(
        "#!/bin/sh\n"
        "PATH=/usr/bin:/bin:$PATH; export PATH\n"
        "sleep 60 &\n"
        f"printf '%s\\n' \"$!\" > {shlex.quote(resolved_tmp)} && "
        f"mv {shlex.quote(resolved_tmp)} {shlex.quote(resolved_desc)}\n"
        "exec sleep 60\n",
        encoding="utf-8",
    )
    lsof_script.chmod(stat.S_IRWXU)

    # A1. Registration delay (0.20s) exceeds probe cap (0.10s): normal 10s spawn backstop allows
    # registration to complete so both lsof and its descendant are torn down cleanly.
    real_open = anyio.open_process

    async def _slow_registration(_proc: anyio.abc.Process) -> None:
        await _wait_for_file(desc_pid_file)
        await anyio.sleep(0.20)

    monkeypatch.setattr(anyio, "open_process", _wrap_open(real_open, _slow_registration))
    monkeypatch.setattr(proc_mod, "_LSOF_TERMINATE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(proc_mod, "_LSOF_DRAIN_TIMEOUT_SECONDS", 0.05)
    try:
        owned = await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.10,
            proc_root=missing_proc,
            lsof_bin=str(lsof_script),
        )
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)

    assert owned is False
    desc_pid_text = _read_nonempty(desc_pid_file)
    assert desc_pid_text is not None
    await _assert_process_gone(int(desc_pid_text))

    # A2. If spawn itself times out past the runner's backstop, probe returns False (not raises).
    async def _hanging_open(*_args: object, **_kwargs: object) -> anyio.abc.Process:
        await anyio.sleep(60)
        msg = "unreachable"
        raise AssertionError(msg)  # pragma: no cover

    monkeypatch.setattr(anyio, "open_process", _hanging_open)
    short_backstop_runner = AnyioProcessRunner(spawn_timeout_seconds=0.04)
    try:
        owned_timeout = await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.2,
            proc_root=missing_proc,
            runner=short_backstop_runner,
            lsof_bin=str(lsof_script),
        )
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)
    assert owned_timeout is False


@pytest.mark.anyio
async def test_round3_b_managed_capture_waits_unshielded_past_teardown_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed capture reads run outside the teardown shield and wait for the limiter."""
    monkeypatch.setattr(proc_mod, "_KILL_WAIT_FLOOR_SECONDS", 0.03)
    monkeypatch.setattr(proc_mod, "_CLOSE_TIMEOUT_SECONDS", 0.03)

    # Another task holds the 1-token limiter longer than teardown budget (0.09s);
    # the capture read waits unshielded and returns the full output instead of empty stdout.
    runner = AnyioProcessRunner(terminate_grace_seconds=0.03, thread_limiter_tokens=1)
    limiter = runner.thread_limiter()
    limiter_held = anyio.Event()

    async def _hold_limiter(duration: float) -> None:
        async with limiter:
            limiter_held.set()
            await anyio.sleep(duration)

    captured_result: list[ProcessResult] = []

    async def _run_child() -> None:
        await limiter_held.wait()
        async with runner.start(
            ProcessRequest(argv=("/bin/sh", "-c", "printf 'keep-output\\n'"))
        ) as proc:
            assert await proc.wait() == 0
        assert proc.result is not None
        captured_result.append(proc.result)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_limiter, 0.16)
        tg.start_soon(_run_child)

    assert captured_result == [
        ProcessResult(returncode=0, stdout="keep-output\n", stderr="", timed_out=False)
    ]


@pytest.mark.anyio
async def test_round3_b_managed_capture_cancel_publishes_nothing_and_closes_fds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling context exit during capture read closes both files and publishes None."""
    real_temp = tempfile.TemporaryFile
    tracked: list[_WrappedTempFile] = []

    def _track_temp(*, mode: str = "w+b") -> _WrappedTempFile:
        wrapped = _WrappedTempFile(real_temp(mode=mode))
        tracked.append(wrapped)
        return wrapped

    monkeypatch.setattr(tempfile, "TemporaryFile", _track_temp)
    runner = AnyioProcessRunner(terminate_grace_seconds=0.05, thread_limiter_tokens=1)
    limiter = runner.thread_limiter()
    held = anyio.Event()
    release = anyio.Event()
    proc_holder: list[ManagedProcess] = []

    async def _hold_until_released() -> None:
        async with limiter:
            held.set()
            await release.wait()

    async def _cancel_during_exit_capture() -> None:
        await held.wait()
        try:
            with anyio.move_on_after(0.06) as scope:
                async with runner.start(
                    ProcessRequest(argv=("/bin/sh", "-c", "printf 'keep-output\\n'"))
                ) as proc:
                    proc_holder.append(proc)
                    assert await proc.wait() == 0
            assert scope.cancelled_caught is True
        finally:
            release.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_until_released)
        tg.start_soon(_cancel_during_exit_capture)

    expected_two = 2
    assert len(tracked) == expected_two
    assert all(fh.closed for fh in tracked)
    assert proc_holder[0].result is None


@pytest.mark.anyio
async def test_round3_c_lsof_probe_gives_full_capped_timeout_like_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`lsof` gets the full capped caller timeout without subtracting teardown reserves."""
    missing_proc = tmp_path / "no-proc"

    # 1. Seam assertion: runner receives the exact capped caller timeout (not reduced by reserves).
    fake_runner = FakeProcessRunner(
        lambda _req: ProcessResult(returncode=0, stdout="p600\n", stderr="")
    )
    assert (
        await owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.65,
            proc_root=missing_proc,
            runner=fake_runner,
            getpgid_fn=lambda _pid: 42,
        )
        is True
    )
    assert fake_runner.calls[0].timeout_seconds == pytest.approx(0.65)

    # 2. Real-process assertion: `/bin/sh` signals ready before `sleep 0.45` so startup overhead
    # is outside the 0.65s wait window (old reserve subtraction gave ~0.39s < 0.45s and failed).
    ready_file = tmp_path / "lsof-ready.flag"
    ready_tmp = tmp_path / "lsof-ready.flag.tmp"
    slow_answer_lsof = tmp_path / "fake-lsof-045s"
    slow_answer_lsof.write_text(
        "#!/bin/sh\n"
        "PATH=/usr/bin:/bin:$PATH; export PATH\n"
        f"printf 'ready\\n' > {shlex.quote(str(ready_tmp.resolve()))} && "
        f"mv {shlex.quote(str(ready_tmp.resolve()))} {shlex.quote(str(ready_file.resolve()))}\n"
        "sleep 0.45\n"
        "printf 'p%s\\n' \"$$\"\n",
        encoding="utf-8",
    )
    slow_answer_lsof.chmod(stat.S_IRWXU)

    real_open = anyio.open_process

    async def _wait_ready(_proc: anyio.abc.Process) -> None:
        await _wait_for_file(ready_file)

    monkeypatch.setattr(anyio, "open_process", _wrap_open(real_open, _wait_ready))
    try:
        assert (
            await owns_tcp_port(
                42,
                8822,
                timeout_seconds=0.65,
                proc_root=missing_proc,
                lsof_bin=str(slow_answer_lsof),
                getpgid_fn=lambda _pid: 42,
            )
            is True
        )
    finally:
        monkeypatch.setattr(anyio, "open_process", real_open)


@pytest.mark.anyio
async def test_round4_g1_cancelled_capture_read_preserves_output_for_retry() -> None:
    """Cancelled capture read publishes nothing and leaves files open for later callers/retries."""
    runner = AnyioProcessRunner(terminate_grace_seconds=0.1, thread_limiter_tokens=1)
    limiter = runner.thread_limiter()
    held = anyio.Event()
    release = anyio.Event()

    async def _hold_limiter() -> None:
        async with limiter:
            held.set()
            await release.wait()

    results: list[ProcessResult] = []

    async def _exercise() -> None:
        await held.wait()
        try:
            async with runner.start(
                ProcessRequest(
                    argv=(
                        "/bin/sh",
                        "-c",
                        "printf 'keep-output\\n'; printf 'keep-error\\n' >&2",
                    ),
                )
            ) as proc:
                assert await proc.wait() == 0

                # Caller 1 queues for the limiter and is cancelled before reading.
                with anyio.move_on_after(0.04) as c1_scope:
                    await proc.terminate()
                assert c1_scope.cancelled_caught is True
                assert proc.result is None

                # Release limiter: uncancelled Caller 2 and retry must get the real output.
                release.set()
                res2 = await proc.terminate()
                res3 = await proc.terminate()
                results.extend((res2, res3))
                assert proc.result == res2
        finally:
            release.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_limiter)
        tg.start_soon(_exercise)

    expected = ProcessResult(
        returncode=0, stdout="keep-output\n", stderr="keep-error\n", timed_out=False
    )
    assert results == [expected, expected]


async def _run_g2_once(
    runner: AnyioProcessRunner,
    tmp_path: Path,
    idx: int,
) -> None:
    """Run one G2 iteration verifying a cancelled teardown waiter never clears capture files."""
    ready = tmp_path / f"g2-ready-{idx}.flag"
    ready_tmp = tmp_path / f"g2-ready-{idx}.flag.tmp"
    script = (
        "PATH=/usr/bin:/bin:$PATH; export PATH\n"
        "trap 'sleep 0.05; exit 0' TERM\n"
        "printf 'keep-output\\n'\n"
        "printf 'keep-error\\n' >&2\n"
        f"printf 'ready\\n' > {shlex.quote(str(ready_tmp.resolve()))} && "
        f"mv {shlex.quote(str(ready_tmp.resolve()))} {shlex.quote(str(ready.resolve()))}\n"
        "while true; do sleep 60; done\n"
    )
    owner_results: list[ProcessResult] = []
    waiter_cancelled = False

    async def _owner(handle: ManagedProcess) -> None:
        owner_results.append(await handle.terminate())

    async def _cancelled_waiter(handle: ManagedProcess) -> None:
        nonlocal waiter_cancelled
        await anyio.sleep(0.01)
        with anyio.move_on_after(0.02) as cancel_scope:
            await handle.terminate()
        waiter_cancelled = cancel_scope.cancelled_caught

    async with runner.start(ProcessRequest(argv=("/bin/sh", "-c", script))) as proc:
        await _wait_for_file(ready)
        async with anyio.create_task_group() as tg:
            tg.start_soon(_owner, proc)
            tg.start_soon(_cancelled_waiter, proc)
        retry_res = await proc.terminate()

    assert waiter_cancelled is True
    assert len(owner_results) == 1
    owner_res = owner_results[0]
    assert owner_res.returncode == 0
    assert owner_res.timed_out is False
    assert owner_res.stdout == "keep-output\n"
    assert owner_res.stderr.startswith("keep-error\n")
    assert retry_res == owner_res
    assert proc.result == owner_res


@pytest.mark.anyio
async def test_round4_g2_cancelled_teardown_waiter_preserves_owner_capture_output(
    tmp_path: Path,
) -> None:
    """Cancelled caller waiting on teardown never destroys capture files before the owner reads."""
    runner = AnyioProcessRunner(terminate_grace_seconds=0.5)
    for idx in range(3):
        await _run_g2_once(runner, tmp_path, idx)


async def _run_grace_period_sigterm_driver(
    *,
    mode: Literal["captured", "managed"],
    tmp_path: Path,
    anyio_backend: str,
) -> tuple[dict[str, object], Path]:
    """Run an isolated driver where a child signals SIGTERM back during TERM teardown grace."""
    ready_file = tmp_path / f"grace-{mode}-ready.pid"
    ack_file = tmp_path / f"grace-{mode}-ack.txt"

    if mode == "captured":
        body_lines = [
            "    real_open = anyio.open_process",
            "    async def _open_and_wait(*args, **kwargs):",
            "        proc = await real_open(*args, **kwargs)",
            "        with anyio.move_on_after(5.0):",
            "            while not ready_file.is_file():",
            "                await anyio.sleep(0.01)",
            "        return proc",
            "    anyio.open_process = _open_and_wait",
            "    try:",
            "        await runner.run(",
            "            ProcessRequest(",
            "                argv=(sys.executable, '-I', '-c', child_code),",
            "                env={'PATH': '/usr/bin:/bin'},",
            "                timeout_seconds=0.55,",
            "            )",
            "        )",
            "    finally:",
            "        anyio.open_process = real_open",
        ]
    else:
        body_lines = [
            "    async with runner.start(",
            "        ProcessRequest(",
            "            argv=(sys.executable, '-I', '-c', child_code),",
            "            env={'PATH': '/usr/bin:/bin'},",
            "        )",
            "    ) as proc:",
            "        with anyio.move_on_after(5.0):",
            "            while not ready_file.is_file():",
            "                await anyio.sleep(0.01)",
            "        assert ready_file.is_file(), 'child did not write ready file'",
            "        await proc.terminate()",
        ]

    driver_lines = [
        "import errno, json, os, pathlib, signal, sys",
        "import anyio",
        "import smolquint.cli as cli_module",
        "from smolquint.command import CommandCancelledError",
        "from smolquint.process import AnyioProcessRunner, ProcessRequest",
        "signal.signal(signal.SIGTERM, signal.SIG_DFL)",
        f"ready_file = pathlib.Path({str(ready_file)!r})",
        f"ack_file = pathlib.Path({str(ack_file)!r})",
        "parent_pid = os.getpid()",
        "child_code = '\\n'.join([",
        "    'import os, pathlib, signal, time',",
        "    f'ack_path = pathlib.Path({str(ack_file)!r})',",
        "    f'ready_path = pathlib.Path({str(ready_file)!r})',",
        "    f'parent_pid = {parent_pid}',",
        "    'def _on_term(_signum, _frame):',",
        "    '    tmp_ack = ack_path.with_suffix(\".tmp\")',",
        '    \'    tmp_ack.write_text("TERM", encoding="utf-8")\',',
        "    '    tmp_ack.replace(ack_path)',",
        "    '    os.kill(parent_pid, signal.SIGTERM)',",
        "    'signal.signal(signal.SIGTERM, _on_term)',",
        "    'tmp_ready = ready_path.with_suffix(\".tmp\")',",
        "    'tmp_ready.write_text(str(os.getpid()), encoding=\"utf-8\")',",
        "    'tmp_ready.replace(ready_path)',",
        "    'while True:',",
        "    '    time.sleep(1.0)',",
        "])",
        "killpg_events = []",
        "real_killpg = os.killpg",
        "def _recording_killpg(pgid, sig):",
        "    if sig != 0:",
        "        killpg_events.append((pgid, int(sig)))",
        "    return real_killpg(pgid, sig)",
        "os.killpg = _recording_killpg",
        "runner = AnyioProcessRunner(terminate_grace_seconds=0.3)",
        "async def _body(_ctx):",
        *body_lines,
        "async def _main():",
        "    cancelled = False",
        "    cancelled_sig = None",
        "    try:",
        "        await cli_module.run_command_async(_body, command_label='Check')",
        "    except CommandCancelledError as exc:",
        "        cancelled = True",
        "        cancelled_sig = int(exc.sig)",
        "    child_pid = int(ready_file.read_text(encoding='utf-8').strip())",
        "    child_esrch = False",
        "    try:",
        "        os.kill(child_pid, 0)",
        "    except ProcessLookupError as exc:",
        "        child_esrch = exc.errno == errno.ESRCH",
        "    child_signals = [sig for pgid, sig in killpg_events if pgid == child_pid]",
        "    payload = {",
        "        'cancelled': cancelled,",
        "        'sig': cancelled_sig,",
        "        'child_pid': child_pid,",
        "        'child_killpg_signals': child_signals,",
        "        'child_esrch': child_esrch,",
        "    }",
        "    print(json.dumps(payload))",
        f"anyio.run(_main, backend={anyio_backend!r})",
    ]
    driver_code = "\n".join(driver_lines)

    outer = AnyioProcessRunner(terminate_grace_seconds=0.5)
    driver_res = await outer.run(
        ProcessRequest(
            argv=(sys.executable, "-c", driver_code),
            timeout_seconds=15.0,
        )
    )
    assert driver_res.timed_out is False, driver_res.stderr
    assert driver_res.returncode == 0, (
        f"stdout={driver_res.stdout!r}\nstderr={driver_res.stderr!r}"
    )
    payload: dict[str, object] = json.loads(driver_res.stdout.strip().splitlines()[-1])
    return payload, ack_file


@pytest.mark.anyio
async def test_sigterm_during_captured_run_grace_period_still_escalates_to_sigkill(
    tmp_path: Path,
    anyio_backend: str,
) -> None:
    """SIGTERM delivered during captured `run()` grace still escalates TERM->KILL and cancels."""
    payload, ack_file = await _run_grace_period_sigterm_driver(
        mode="captured",
        tmp_path=tmp_path,
        anyio_backend=anyio_backend,
    )

    assert payload["cancelled"] is True
    assert payload["sig"] == int(signal.SIGTERM)
    assert payload["child_killpg_signals"] == [int(signal.SIGTERM), int(signal.SIGKILL)]
    assert ack_file.read_text(encoding="utf-8") == "TERM"
    assert payload["child_esrch"] is True
    child_pid = payload["child_pid"]
    assert isinstance(child_pid, int)
    await _assert_process_gone(child_pid)
    with pytest.raises(ProcessLookupError) as pid_exc:
        os.kill(child_pid, 0)
    assert pid_exc.value.errno == errno.ESRCH


@pytest.mark.anyio
async def test_sigterm_during_managed_terminate_grace_period_still_escalates_to_sigkill(
    tmp_path: Path,
    anyio_backend: str,
) -> None:
    """SIGTERM delivered during `proc.terminate()` grace still escalates TERM->KILL and cancels."""
    payload, ack_file = await _run_grace_period_sigterm_driver(
        mode="managed",
        tmp_path=tmp_path,
        anyio_backend=anyio_backend,
    )

    assert payload["cancelled"] is True
    assert payload["sig"] == int(signal.SIGTERM)
    assert payload["child_killpg_signals"] == [int(signal.SIGTERM), int(signal.SIGKILL)]
    assert ack_file.read_text(encoding="utf-8") == "TERM"
    assert payload["child_esrch"] is True
    child_pid = payload["child_pid"]
    assert isinstance(child_pid, int)
    await _assert_process_gone(child_pid)
    with pytest.raises(ProcessLookupError) as pid_exc:
        os.kill(child_pid, 0)
    assert pid_exc.value.errno == errno.ESRCH
