# Copyright 2026 Steven Cutting
"""Real-process tests for the `smolquint quint` passthrough."""

import os
import signal
from pathlib import Path

import anyio
import pytest

from process_helpers import assert_all_gone, cli_request, python_tool, wait_for_file
from smolquint.process import AnyioProcessRunner

pytestmark = pytest.mark.anyio

EXIT_CODE = 42

# Starts a helper, records both PIDs in `ready`, then blocks with default signal handling.
HELPER_AND_READY = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGINT, signal.SIG_DFL)
helper = subprocess.Popen(["/bin/sleep", "60"])
tmp = ready.with_suffix(".tmp")
tmp.write_text(f"{os.getpid()}\\n{helper.pid}\\n")
tmp.replace(ready)
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Create an empty project directory."""
    path = tmp_path / "project"
    path.mkdir()
    return path


async def test_bytes_arguments_and_exit_code_pass_through_with_a_clean_environment(
    project: Path,
) -> None:
    """Raw bytes, arguments, and the exit code are unchanged, and only `QUINT_HOME` is ours."""
    payload = b"\x00\x80\xff\r\nend"
    request = cli_request(
        "quint",
        "--help",
        "--",
        "a.qnt",
        project=project,
        quint=python_tool(
            "import os, sys\n"
            "assert (pathlib.Path(os.environ['QUINT_HOME']) / 'rust-evaluator-v0.8.0').is_dir()\n"
            "assert 'AMBIENT_LEAK' not in os.environ\n"
            "sys.stdout.buffer.write(repr(sys.argv[1:]).encode() + sys.stdin.buffer.read())\n"
            "sys.stderr.buffer.write(b'\\xfe\\r\\n')\n"
            f"sys.exit({EXIT_CODE})\n"
        ),
    )
    env = {**(request.env or {}), "AMBIENT_LEAK": "1", "QUINT_HOME": "/should/not/leak"}
    completed = await anyio.run_process(
        request.argv, input=payload, cwd=project, env=env, check=False
    )
    assert completed.returncode == EXIT_CODE, completed.stderr
    assert completed.stdout == b"['--help', '--', 'a.qnt']" + payload
    assert completed.stderr == b"\xfe\r\n"


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_signals_are_forwarded_to_quint_and_its_helpers(
    project: Path, tmp_path: Path, sig: signal.Signals
) -> None:
    """Quint dies from the forwarded signal and the wrapper exits 128+signal without a message."""
    ready = tmp_path / "pids"
    quint = python_tool(HELPER_AND_READY + "time.sleep(60)\n", ready=ready)
    async with AnyioProcessRunner().start(
        cli_request("quint", "repl", project=project, quint=quint)
    ) as cli:
        await wait_for_file(ready)
        os.kill(cli.pid, sig)
        with anyio.fail_after(15):
            assert await cli.wait() == 128 + sig
        result = await cli.terminate()
    assert (result.stdout, result.stderr) == ("", "")
    await assert_all_gone(ready)


async def test_quint_may_handle_signals_itself(project: Path, tmp_path: Path) -> None:
    """A Quint that traps Ctrl-C, like its REPL, keeps running and chooses its own exit code."""
    ready, trapped = tmp_path / "ready", tmp_path / "trapped"
    quint = python_tool(
        "import signal, sys, time\n"
        "signal.signal(signal.SIGINT, lambda *_: trapped.touch())\n"
        f"signal.signal(signal.SIGTERM, lambda *_: sys.exit({EXIT_CODE}))\n"
        "ready.touch()\n"
        "time.sleep(60)\n",
        ready=ready,
        trapped=trapped,
    )
    async with AnyioProcessRunner().start(
        cli_request("quint", "repl", project=project, quint=quint)
    ) as cli:
        await wait_for_file(ready)
        os.kill(cli.pid, signal.SIGINT)
        await wait_for_file(trapped)
        os.kill(cli.pid, signal.SIGTERM)
        with anyio.fail_after(15):
            assert await cli.wait() == EXIT_CODE


async def test_helpers_left_behind_by_quint_are_stopped(project: Path, tmp_path: Path) -> None:
    """When Quint exits on its own, a helper it left running is stopped too."""
    ready = tmp_path / "pids"
    request = cli_request(
        "quint", project=project, quint=python_tool(HELPER_AND_READY, ready=ready)
    )
    result = await AnyioProcessRunner().run(request)
    assert (result.returncode, result.stderr) == (0, "")
    await assert_all_gone(ready)
