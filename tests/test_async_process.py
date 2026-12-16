# Copyright 2026 Steven Cutting
"""Tests for the AnyIO process runner, port-ownership probes, and process fakes."""

import os
import signal
import socket
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import anyio
import anyio.abc
import pytest

from process_helpers import (
    STUBBORN_GROUP,
    assert_all_gone,
    python_request,
    wait_for_file,
)
from smolquint.errors import ToolExecutionError
from smolquint.fakes import FakeManagedProcess, FakeProcessRunner
from smolquint.process import (
    AnyioProcessRunner,
    LoopbackPortAllocator,
    ProcessRequest,
    ProcessResult,
    StdioMode,
    group_owns_tcp_port,
)

pytestmark = pytest.mark.anyio

EXIT_CODE = 7
LARGE_OUTPUT = 256 * 1024


@pytest.fixture
def runner() -> AnyioProcessRunner:
    """Return a runner with a short grace period so SIGKILL escalation is quick."""
    return AnyioProcessRunner(terminate_grace_seconds=0.1)


async def test_run_captures_output_exit_code_cwd_and_environment(
    runner: AnyioProcessRunner, tmp_path: Path
) -> None:
    """`run` uses the requested cwd and exactly the requested environment."""
    request = python_request(
        "import os, sys\n"
        "print(pathlib.Path.cwd() == cwd, os.environ.get('GIVEN'), 'HOME' in os.environ)\n"
        "sys.stderr.write('err\\n')\n"
        f"sys.exit({EXIT_CODE})\n",
        cwd=tmp_path.resolve(),  # noqa: ASYNC240
    )
    result = await runner.run(replace(request, cwd=tmp_path, env={"GIVEN": "yes"}))
    assert result == ProcessResult(
        returncode=EXIT_CODE, stdout="True yes False\n", stderr="err\n", timed_out=False
    )


async def test_run_captures_output_larger_than_a_pipe_buffer(runner: AnyioProcessRunner) -> None:
    """A child writing a lot to both streams never blocks."""
    result = await runner.run(
        python_request(
            f"import sys\nsys.stdout.write('o' * {LARGE_OUTPUT})\n"
            f"sys.stderr.write('e' * {LARGE_OUTPUT})\n"
        )
    )
    assert (len(result.stdout), len(result.stderr)) == (LARGE_OUTPUT, LARGE_OUTPUT)


@pytest.mark.parametrize("stdio", list(StdioMode))
async def test_unstartable_commands_raise_tool_errors(
    runner: AnyioProcessRunner, stdio: StdioMode
) -> None:
    """An empty command and a missing executable both raise ToolExecutionError."""
    with pytest.raises(ToolExecutionError, match="empty command"):
        await runner.run(ProcessRequest(argv=(), stdio=stdio))
    with pytest.raises(ToolExecutionError, match="Failed to start /nonexistent/tool"):
        await runner.run(ProcessRequest(argv=("/nonexistent/tool",), stdio=stdio))


async def test_capture_file_failure_is_a_tool_error(
    runner: AnyioProcessRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running out of file descriptors is reported as a failure to start the tool."""

    def _fail(*_args: object, **_kwargs: object) -> None:
        msg = "Too many open files"
        raise OSError(msg)

    monkeypatch.setattr(tempfile, "TemporaryFile", _fail)
    with pytest.raises(ToolExecutionError, match="Too many open files"):
        await runner.run(ProcessRequest(argv=(sys.executable,)))


async def test_run_timeout_kills_the_whole_group_and_keeps_output(
    runner: AnyioProcessRunner, tmp_path: Path
) -> None:
    """A timed-out tool is escalated to SIGKILL along with its helper processes."""
    ready = tmp_path / "pids"
    request = python_request("print('partial', flush=True)\n" + STUBBORN_GROUP, ready=ready)
    result = await runner.run(replace(request, timeout_seconds=1.5))
    assert result == ProcessResult(
        returncode=-signal.SIGKILL, stdout="partial\n", stderr="", timed_out=True
    )
    await assert_all_gone(ready)


async def test_run_kills_a_helper_that_outlives_its_tool(
    runner: AnyioProcessRunner, tmp_path: Path
) -> None:
    """A tool that exits normally leaves no helper behind, and its result is unaffected."""
    ready = tmp_path / "pids"
    result = await runner.run(
        python_request(
            "import subprocess\n"
            "helper = subprocess.Popen(['/bin/sleep', '60'])\n"
            "ready.write_text(str(helper.pid))\n"
            "print('done')\n",
            ready=ready,
        )
    )
    assert result == ProcessResult(returncode=0, stdout="done\n", stderr="")
    await assert_all_gone(ready)


@pytest.mark.parametrize("ending", ["return", "error", "cancel"])
async def test_start_stops_the_whole_group_however_the_scope_ends(
    runner: AnyioProcessRunner, tmp_path: Path, ending: str
) -> None:
    """Leaving a `start` scope stops a SIGTERM-ignoring group, even when cancelled."""
    ready = tmp_path / "pids"
    error = RuntimeError("body failed")
    with anyio.CancelScope() as scope:
        try:
            async with runner.start(python_request(STUBBORN_GROUP, ready=ready)) as proc:
                await wait_for_file(ready)
                assert proc.returncode is None
                if ending == "error":
                    raise error
                if ending == "cancel":
                    scope.cancel()
                    await proc.wait()
        except RuntimeError as exc:
            assert exc is error  # noqa: PT017  Only the "error" ending raises.
    assert scope.cancelled_caught is (ending == "cancel")
    assert proc.returncode == -signal.SIGKILL
    await assert_all_gone(ready)


async def test_cancellation_around_spawn_never_leaks_a_child(
    runner: AnyioProcessRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling before the spawn starts nothing; cancelling during it stops the new child."""
    spawned: list[anyio.abc.Process] = []
    open_process = anyio.open_process
    request = ProcessRequest(argv=("/bin/sleep", "60"))

    async def _cancel_then_open(
        command: list[str], *, start_new_session: bool, **_options: object
    ) -> anyio.abc.Process:
        scope.cancel()
        spawned.append(await open_process(command, start_new_session=start_new_session))
        return spawned[-1]

    with anyio.CancelScope() as scope:
        scope.cancel()
        await runner.run(request)
    assert spawned == []

    monkeypatch.setattr(anyio, "open_process", _cancel_then_open)
    with anyio.CancelScope() as scope:
        await runner.run(request)
    assert scope.cancelled_caught
    assert spawned[0].returncode == -signal.SIGTERM


async def test_send_signal_reaches_the_group_and_terminate_is_idempotent(
    runner: AnyioProcessRunner, tmp_path: Path
) -> None:
    """Signals reach the child's helpers, and a stopped process ignores further calls."""
    ready = tmp_path / "pids"
    request = python_request(
        "import subprocess, sys\n"
        "helper = subprocess.Popen(['/bin/sleep', '60'])\n"
        "import signal\n"
        "signal.signal(signal.SIGHUP, lambda *_: None)\n"
        "tmp = ready.with_suffix('.tmp')\n"
        "tmp.write_text(str(helper.pid))\n"
        "tmp.replace(ready)\n"
        "print(helper.wait())\n",
        ready=ready,
    )
    async with runner.start(request) as proc:
        await wait_for_file(ready)
        proc.send_signal(signal.SIGHUP)
        assert await proc.wait() == 0
        result = await proc.terminate()
        assert result.stdout == f"{-signal.SIGHUP}\n"
        assert await proc.terminate() is result
        proc.send_signal(signal.SIGTERM)


async def test_owns_tcp_port_distinguishes_our_listener_from_another(
    runner: AnyioProcessRunner,
) -> None:
    """Only a port the child's own group listens on counts, and only while it runs."""
    port = LoopbackPortAllocator().allocate()
    listener = python_request(
        "import socket, time\n"
        f"sock = socket.create_server(('127.0.0.1', {port}))\n"
        "time.sleep(60)\n"
    )
    with socket.create_server(("127.0.0.1", 0)) as foreign:
        async with runner.start(listener) as proc:
            with anyio.fail_after(10):
                while not await proc.owns_tcp_port(port):  # noqa: ASYNC110  No bind event.
                    await anyio.sleep(0.02)
            assert not await proc.owns_tcp_port(foreign.getsockname()[1])
        assert not await proc.owns_tcp_port(port)


async def test_linux_probe_reads_proc(tmp_path: Path) -> None:
    """The `/proc` probe matches listening sockets by port, state, and owning group."""
    port = 43_210
    pid = os.getpid()
    rows = (
        f"0100007F:{port:04X} 00000000:0000 01 0:0 0:0 0 0 0 111",  # Not listening.
        f"0100007F:{port + 1:04X} 00000000:0000 0A 0:0 0:0 0 0 0 222",  # Another port.
        f"0100007F:{port:04X} 00000000:0000 0A 0:0 0:0 0 0 0 333",
    )
    (tmp_path / "net").mkdir()
    (tmp_path / "net" / "tcp").write_text(
        "header\nshort\n" + "".join(f"{i}: {row}\n" for i, row in enumerate(rows))
    )
    (tmp_path / "self").mkdir()
    (tmp_path / str(pid) / "fd").mkdir(parents=True)
    (tmp_path / str(pid) / "fd" / "0").write_text("not a symlink")
    (tmp_path / str(pid) / "fd" / "3").symlink_to("socket:[333]")
    (tmp_path / str(2**22 + 1)).mkdir()  # A process that has already gone.

    group = os.getpgid(pid)
    assert await group_owns_tcp_port(group, port, proc_root=tmp_path)
    assert not await group_owns_tcp_port(group, port + 1, proc_root=tmp_path)
    assert not await group_owns_tcp_port(group, port + 2, proc_root=tmp_path)
    assert not await group_owns_tcp_port(group + 1, port, proc_root=tmp_path)


async def test_macos_probe_reads_lsof(tmp_path: Path) -> None:
    """The `lsof` probe matches reported PIDs by owning group and ignores anything else."""
    pid = os.getpid()
    output = [f"p{2**22 + 1}\nf3\np{pid}\nf4\n"]
    lsof = FakeProcessRunner(lambda _: ProcessResult(returncode=0, stdout=output[0], stderr=""))

    group = os.getpgid(pid)
    assert await group_owns_tcp_port(group, 80, runner=lsof, proc_root=tmp_path)
    assert not await group_owns_tcp_port(group + 1, 80, runner=lsof, proc_root=tmp_path)
    output[0] = ""
    assert not await group_owns_tcp_port(group, 80, runner=lsof, proc_root=tmp_path)
    assert "-iTCP:80" in lsof.calls[0].argv


async def test_fake_runner_run_returns_handler_results_and_times_out() -> None:
    """`FakeProcessRunner.run` records calls and applies timeouts to async handlers."""
    request = ProcessRequest(argv=("tool",), timeout_seconds=0.01)

    async def _hang(_request: ProcessRequest) -> ProcessResult:
        await anyio.sleep_forever()
        raise AssertionError

    default = FakeProcessRunner()
    assert await default.run(request) == ProcessResult(returncode=0, stdout="", stderr="")
    assert default.calls == [request]
    assert (await FakeProcessRunner(_hang).run(request)).timed_out


async def test_fake_runner_start_terminates_its_process_on_scope_exit() -> None:
    """A fake process owns its `--port`, records signals, and is terminated with its scope."""
    runner = FakeProcessRunner()
    async with runner.start(ProcessRequest(argv=("server", "--port=80"))) as proc:
        assert isinstance(proc, FakeManagedProcess)
        assert proc.pid > 0
        assert proc.returncode is None
        assert await proc.owns_tcp_port(80)
        proc.send_signal(signal.SIGHUP)
    assert proc.terminated
    assert proc.signals == [signal.SIGHUP]
    assert await proc.wait() == -signal.SIGTERM
    assert not await proc.owns_tcp_port(80)
    assert runner.started_processes == [proc]
