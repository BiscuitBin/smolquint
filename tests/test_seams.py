# Copyright 2026 Steven Cutting
"""Offline tests for the downloader and process-runner seams and their fakes."""

import io
import os
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from typing import Self

import pytest

from smolquint.download import HttpsOnlyRedirectHandler, UrllibDownloader
from smolquint.errors import DownloadError, ToolExecutionError
from smolquint.fakes import FakeDownloader, FakePortAllocator, FakeProcessRunner
from smolquint.process import (
    CancellationError,
    LoopbackPortAllocator,
    ProcessRequest,
    ProcessResult,
    StdioMode,
    SubprocessRunner,
    _linux_pgid_owns_tcp_port,
    _lsof_pgid_owns_tcp_port,
    _pgid_owns_tcp_port,
    cancellation_scope,
    defer_cancellation,
)

EXPECTED_NONZERO_RC = 7
REDIRECT_CODE = 302


class _StubResponse:
    """Minimal context-managed response stream for offline UrllibDownloader tests."""

    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self._buf.close()


class _StubOpener(urllib.request.OpenerDirector):
    """OpenerDirector stub that records requests and returns a fixed payload or raises."""

    def __init__(self, payload: bytes | None = None, *, failure: Exception | None = None) -> None:
        super().__init__()
        self.payload = payload or b""
        self.failure = failure
        self.requests: list[urllib.request.Request] = []

    def open(  # type: ignore[override]
        self,
        fullurl: str | urllib.request.Request,
        data: bytes | None = None,
        timeout: float | None = None,
    ) -> _StubResponse:
        del data, timeout
        assert isinstance(fullurl, urllib.request.Request)
        self.requests.append(fullurl)
        if self.failure is not None:
            raise self.failure
        return _StubResponse(self.payload)


def _assert_process_gone(pid: int, *, timeout_seconds: float = 5.0) -> None:
    """Assert `pid` disappears, allowing init/launchd time to reap a killed orphan.

    A descendant killed after re-parenting stays a zombie until init reaps it, and
    `kill(pid, 0)` still succeeds on a zombie, so poll instead of checking once.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        assert time.monotonic() < deadline, f"process {pid} still exists"  # pragma: no branch
        time.sleep(0.02)


@pytest.mark.parametrize("bad_url", ["http://example.com/a", "file:///etc/passwd", "ftp://x/y"])
def test_urllib_downloader_rejects_non_https_urls(tmp_path: Path, bad_url: str) -> None:
    """UrllibDownloader refuses any URL whose scheme is not `https`."""
    downloader = UrllibDownloader(opener=_StubOpener(b"never"))

    with pytest.raises(DownloadError, match="HTTPS"):
        downloader.download(bad_url, tmp_path / "out.bin")


def test_https_only_redirect_handler_blocks_downgrade() -> None:
    """HTTPS-to-HTTP redirects are rejected with DownloadError."""
    handler = HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://example.com/start")
    headers = HTTPMessage()

    with pytest.raises(DownloadError, match="HTTPS"):
        handler.redirect_request(
            req,
            io.BytesIO(),
            REDIRECT_CODE,
            "Found",
            headers,
            "http://example.com/downgrade",
        )

    redirected = handler.redirect_request(
        req,
        io.BytesIO(),
        REDIRECT_CODE,
        "Found",
        headers,
        "https://cdn.example.com/asset",
    )
    assert redirected is not None
    assert redirected.full_url == "https://cdn.example.com/asset"


def test_urllib_downloader_streams_payload_and_wraps_errors(tmp_path: Path) -> None:
    """UrllibDownloader streams chunks to disk and wraps urllib errors in DownloadError."""
    payload = b"0123456789" * 100
    opener = _StubOpener(payload)
    downloader = UrllibDownloader(chunk_size=64, opener=opener)
    dest = tmp_path / "downloaded.bin"

    downloader.download("https://example.com/tool", dest)

    assert dest.read_bytes() == payload
    assert len(opener.requests) == 1
    assert opener.requests[0].headers["User-agent"].startswith("smolquint/")

    failing = UrllibDownloader(opener=_StubOpener(failure=urllib.error.URLError("offline")))
    with pytest.raises(DownloadError, match="offline"):
        failing.download("https://example.com/tool", tmp_path / "fail.bin")

    redirect_err = UrllibDownloader(
        opener=_StubOpener(failure=DownloadError("Refusing non-HTTPS redirect"))
    )
    with pytest.raises(DownloadError, match="Refusing non-HTTPS redirect"):
        redirect_err.download("https://example.com/tool", tmp_path / "fail2.bin")


def test_urllib_downloader_default_opener_constructs_cleanly(tmp_path: Path) -> None:
    """Default UrllibDownloader builds a TLS 1.2+ opener and still rejects HTTP offline."""
    downloader = UrllibDownloader()
    with pytest.raises(DownloadError, match="HTTPS"):
        downloader.download("http://example.invalid/file", tmp_path / "out.bin")


def test_subprocess_runner_captures_output_exit_code_cwd_and_clean_env(tmp_path: Path) -> None:
    """SubprocessRunner runs without a shell, respects cwd/env, and captures stdio."""
    runner = SubprocessRunner()
    script = (
        "import os, pathlib, sys; "
        "print(pathlib.Path.cwd()); "
        "print(os.environ.get('SMOLQUINT_TEST_VAR', 'MISSING')); "
        "print(os.environ.get('AMBIENT_SECRET', 'CLEAN')); "
        "sys.stderr.write('err-line\\n'); "
        f"sys.exit({EXPECTED_NONZERO_RC})"
    )

    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", script),
            cwd=tmp_path,
            env={"SMOLQUINT_TEST_VAR": "hello", "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == EXPECTED_NONZERO_RC
    assert result.stdout.splitlines() == [str(tmp_path.resolve()), "hello", "CLEAN"]
    assert result.stderr == "err-line\n"


def test_subprocess_runner_rejects_empty_argv_and_missing_executable() -> None:
    """Empty argv or a nonexistent executable raises ToolExecutionError."""
    runner = SubprocessRunner()

    with pytest.raises(ToolExecutionError, match="empty"):
        runner.run(ProcessRequest(argv=()))

    with pytest.raises(ToolExecutionError, match="Failed to start"):
        runner.run(ProcessRequest(argv=("/nonexistent/smolquint-missing-bin",)))

    with pytest.raises(ToolExecutionError, match="Failed to start"):
        runner.run(
            ProcessRequest(
                argv=("/nonexistent/smolquint-missing-bin",),
                stdio=StdioMode.INHERIT,
            )
        )


def test_subprocess_runner_terminates_process_group_on_timeout(tmp_path: Path) -> None:
    """A timed-out process and its child process group are terminated via SIGTERM."""
    pid_file = tmp_path / "child.pid"
    # Spawn a grandchild in the same session, write its PID, then sleep indefinitely.
    code = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.5)

    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.6,
        )
    )

    assert result.timed_out is True
    assert result.returncode != 0
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Sending signal 0 raises ProcessLookupError once the grandchild is gone.
    _assert_process_gone(child_pid)


def test_subprocess_runner_escalates_to_sigkill_when_sigterm_ignored() -> None:
    """If a timed-out process ignores SIGTERM, SubprocessRunner escalates to SIGKILL."""
    code = (
        "import signal, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "sys.stdout.write('armed\\n'); sys.stdout.flush(); "
        "time.sleep(60)"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.1)

    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.5,
        )
    )

    assert result.timed_out is True
    assert result.returncode == -signal.SIGKILL


def test_subprocess_runner_terminates_group_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KeyboardInterrupt during communicate tears down the child process group and re-raises."""
    import subprocess as _subprocess  # noqa: PLC0415  Local alias for Popen monkeypatch.

    observed_pids: list[int] = []
    real_popen = _subprocess.Popen

    class _InterruptingPopen(_subprocess.Popen[str]):
        def communicate(
            self,
            input: str | None = None,  # noqa: A002  Matches subprocess.Popen.communicate signature.
            timeout: float | None = None,
        ) -> tuple[str, str]:
            del input, timeout
            observed_pids.append(self.pid)
            raise KeyboardInterrupt

    monkeypatch.setattr(_subprocess, "Popen", _InterruptingPopen)
    try:
        runner = SubprocessRunner(terminate_grace_seconds=0.5)
        with pytest.raises(KeyboardInterrupt):
            runner.run(
                ProcessRequest(
                    argv=(sys.executable, "-I", "-c", "import time; time.sleep(60)"),
                    env={"PATH": "/usr/bin:/bin"},
                )
            )
    finally:
        monkeypatch.setattr(_subprocess, "Popen", real_popen)

    assert len(observed_pids) == 1
    _assert_process_gone(observed_pids[0])


def test_subprocess_runner_kills_group_when_leader_exits_before_descendant(
    tmp_path: Path,
) -> None:
    """If leader exits while a descendant ignores SIGTERM and holds pipes, SIGKILL clears group."""
    import time  # noqa: PLC0415  Local import for elapsed bound assertion.

    pid_file = tmp_path / "descendant.pid"
    descendant_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    leader_code = (
        "import pathlib, subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-I', '-c', {descendant_code!r}]); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.15, drain_timeout_seconds=0.5)

    start = time.monotonic()
    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", leader_code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.4,
        )
    )
    elapsed = time.monotonic() - start

    assert result.timed_out is True
    assert elapsed < 3.0  # noqa: PLR2004  Upper bound proving we did not block for 60s.
    assert pid_file.is_file()
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    _assert_process_gone(descendant_pid)


def test_subprocess_runner_bounds_final_pipe_drain_on_escaped_descendant(
    tmp_path: Path,
) -> None:
    """Final pipe drain is bounded even if a descendant escaped the process group."""
    import contextlib  # noqa: PLC0415  Local import for test cleanup.
    import time  # noqa: PLC0415  Local import for elapsed bound assertion.

    pid_file = tmp_path / "escaped.pid"
    leader_code = (
        "import pathlib, subprocess, sys; "
        "child = subprocess.Popen("
        "[sys.executable, '-I', '-c', 'import time; time.sleep(60)'], "
        "start_new_session=True); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.1, drain_timeout_seconds=0.15)

    try:
        start = time.monotonic()
        result = runner.run(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", leader_code),
                env={"PATH": "/usr/bin:/bin"},
                timeout_seconds=0.35,
            )
        )
        elapsed = time.monotonic() - start

        assert result.timed_out is True
        assert elapsed < 3.0  # noqa: PLR2004  Upper bound proving drain did not hang.
    finally:
        if pid_file.is_file():
            escaped_pid = int(pid_file.read_text(encoding="utf-8").strip())
            with contextlib.suppress(ProcessLookupError):
                os.kill(escaped_pid, signal.SIGKILL)


def test_subprocess_runner_cleans_up_lingering_descendant_after_normal_exit(
    tmp_path: Path,
) -> None:
    """A descendant that closes stdio and ignores SIGTERM is cleaned up after leader exits."""
    pid_file = tmp_path / "lingering.pid"
    descendant_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    leader_code = (
        "import pathlib, subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-I', '-c', {descendant_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "print('leader-done')"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.15)

    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", leader_code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=5.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0
    assert result.stdout == "leader-done\n"
    assert pid_file.is_file()
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    _assert_process_gone(descendant_pid)


def test_subprocess_runner_inherit_passes_raw_bytes_and_exit_code_unchanged(
    tmp_path: Path,
) -> None:
    """`StdioMode.INHERIT` passes stdin/stdout/stderr byte for byte without UTF-8 decoding."""
    import subprocess as _subprocess  # noqa: PLC0415  Outer harness to inspect inherited fds.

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
    driver_code = (
        "import os, pathlib, sys; "
        "from smolquint.process import ProcessRequest, StdioMode, SubprocessRunner; "
        "runner = SubprocessRunner(); "
        "res = runner.run(ProcessRequest("
        f"argv=(sys.executable, '-I', '-c', {child_code!r}), "
        f"cwd=pathlib.Path({str(tmp_path)!r}), "
        "env={'MARKER': 'ok', 'PATH': os.environ.get('PATH', '/usr/bin:/bin')}, "
        "stdio=StdioMode.INHERIT, "
        ")); "
        "assert res.stdout == '' and res.stderr == '' and res.timed_out is False; "
        "sys.exit(res.returncode)"
    )

    completed = _subprocess.run(
        [sys.executable, "-c", driver_code],
        input=raw_stdin,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == EXPECTED_NONZERO_RC
    assert completed.stdout == raw_stdin + b"\x01ok"
    assert completed.stderr == raw_stderr


def test_subprocess_runner_inherit_terminates_process_group_on_timeout(tmp_path: Path) -> None:
    """Timed-out `StdioMode.INHERIT` calls terminate the entire process group."""
    pid_file = tmp_path / "inherit-child.pid"
    code = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.3)

    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=0.5,
            stdio=StdioMode.INHERIT,
        )
    )

    assert result.timed_out is True
    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr == ""
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    _assert_process_gone(child_pid)


def test_subprocess_runner_inherit_terminates_group_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KeyboardInterrupt during `StdioMode.INHERIT` wait tears down the process group."""
    import subprocess as _subprocess  # noqa: PLC0415  Local alias for Popen monkeypatch.

    observed_pids: list[int] = []
    real_popen = _subprocess.Popen

    class _InterruptingWaitPopen(_subprocess.Popen[bytes]):
        def wait(self, timeout: float | None = None) -> int:
            if not observed_pids:
                observed_pids.append(self.pid)
                raise KeyboardInterrupt
            return super().wait(timeout=timeout)

    monkeypatch.setattr(_subprocess, "Popen", _InterruptingWaitPopen)
    try:
        runner = SubprocessRunner(terminate_grace_seconds=0.5)
        with pytest.raises(KeyboardInterrupt):
            runner.run(
                ProcessRequest(
                    argv=(sys.executable, "-I", "-c", "import time; time.sleep(60)"),
                    env={"PATH": "/usr/bin:/bin"},
                    stdio=StdioMode.INHERIT,
                )
            )
    finally:
        monkeypatch.setattr(_subprocess, "Popen", real_popen)

    assert len(observed_pids) == 1
    _assert_process_gone(observed_pids[0])


def test_subprocess_runner_inherit_cleans_up_lingering_descendant_after_exit(
    tmp_path: Path,
) -> None:
    """In `StdioMode.INHERIT`, lingering descendants are cleaned up when the leader exits."""
    pid_file = tmp_path / "inherit-lingering.pid"
    descendant_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    leader_code = (
        "import pathlib, subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-I', '-c', {descendant_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.15)

    result = runner.run(
        ProcessRequest(
            argv=(sys.executable, "-I", "-c", leader_code),
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=5.0,
            stdio=StdioMode.INHERIT,
        )
    )

    assert result.timed_out is False
    assert result.returncode == 0
    assert pid_file.is_file()
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    _assert_process_gone(descendant_pid)


def test_subprocess_runner_inherit_forwards_sigint_to_trapping_child_and_restores_handlers(
    tmp_path: Path,
) -> None:
    """In `StdioMode.INHERIT`, SIGINT reaches a trapping child and previous handlers restore."""
    import subprocess as _subprocess  # noqa: PLC0415  Outer harness to send real OS signals.

    ready_file = tmp_path / "trap-ready"
    trapped_exit = 42
    child_code = "\n".join(
        [
            "import pathlib, signal, sys, time",
            "got = []",
            "signal.signal(signal.SIGINT, lambda s, _f: got.append(s))",
            f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')",
            "deadline = time.monotonic() + 10.0",
            "while not got and time.monotonic() < deadline:",
            "    time.sleep(0.02)",
            "sys.stdout.write(f'trapped:{got[0]}\\n' if got else 'missed\\n')",
            "sys.stdout.flush()",
            f"sys.exit({trapped_exit} if got else 99)",
        ]
    )
    driver_code = "\n".join(
        [
            "import os, signal, sys",
            "from smolquint.process import ProcessRequest, StdioMode, SubprocessRunner",
            "sentinel = lambda _s, _f: None",
            "signal.signal(signal.SIGTERM, sentinel)",
            "runner = SubprocessRunner()",
            "res = runner.run(ProcessRequest(",
            f"    argv=(sys.executable, '-I', '-c', {child_code!r}),",
            "    env={'PATH': os.environ.get('PATH', '/usr/bin:/bin')},",
            "    stdio=StdioMode.INHERIT,",
            "))",
            "assert signal.getsignal(signal.SIGTERM) is sentinel",
            "sys.exit(res.returncode)",
        ]
    )

    with _subprocess.Popen(
        [sys.executable, "-c", driver_code],
        stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE,
    ) as driver:
        try:
            deadline = time.monotonic() + 5.0
            while not ready_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready_file.is_file(), "child did not become ready in time"
            os.kill(driver.pid, signal.SIGINT)
            stdout, stderr = driver.communicate(timeout=10.0)
        finally:
            if driver.poll() is None:
                driver.kill()
                driver.wait()

        assert driver.returncode == trapped_exit, stderr
    assert stdout == f"trapped:{int(signal.SIGINT)}\n".encode()
    assert stderr == b""


def test_subprocess_runner_inherit_works_from_worker_thread() -> None:
    """`StdioMode.INHERIT` from a worker thread succeeds without touching signal handlers."""
    import threading  # noqa: PLC0415  Local import for single-test worker thread.

    results: list[ProcessResult] = []
    runner = SubprocessRunner()

    def _worker() -> None:
        results.append(
            runner.run(
                ProcessRequest(
                    argv=(sys.executable, "-I", "-c", "import sys; sys.exit(0)"),
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    stdio=StdioMode.INHERIT,
                )
            )
        )

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert len(results) == 1
    assert results[0].returncode == 0


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_subprocess_runner_inherit_forwards_signal_to_untrapped_group_without_orphans(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    """SIGINT/SIGTERM/SIGHUP forwarded to an untrapped child kills its group and returns -sig."""
    import subprocess as _subprocess  # noqa: PLC0415  Outer harness to send real OS signals.

    pid_file = tmp_path / f"grandchild-{sig.name}.pid"
    child_code = (
        "import pathlib, signal, subprocess, sys, time; "
        "signal.signal(signal.SIGINT, signal.SIG_DFL); "
        "signal.signal(signal.SIGTERM, signal.SIG_DFL); "
        "signal.signal(signal.SIGHUP, signal.SIG_DFL); "
        "grand = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(grand.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    driver_code = (
        "import os, sys; "
        "from smolquint.process import ProcessRequest, StdioMode, SubprocessRunner; "
        "res = SubprocessRunner().run(ProcessRequest("
        f"argv=(sys.executable, '-I', '-c', {child_code!r}), "
        "env={'PATH': os.environ.get('PATH', '/usr/bin:/bin')}, "
        "stdio=StdioMode.INHERIT, "
        ")); "
        "sys.exit(128 + (-res.returncode) if res.returncode < 0 else res.returncode)"
    )

    with _subprocess.Popen(
        [sys.executable, "-c", driver_code],
        stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE,
    ) as driver:
        try:
            deadline = time.monotonic() + 5.0
            while not pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert pid_file.is_file(), "grandchild pid file was not written"
            os.kill(driver.pid, sig)
            _stdout, stderr = driver.communicate(timeout=10.0)
        finally:
            if driver.poll() is None:
                driver.kill()
                driver.wait()

        expected_exit = 128 + int(sig)
        assert driver.returncode == expected_exit, stderr
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    _assert_process_gone(grandchild_pid)


def test_fake_downloader_and_fake_process_runner_record_calls(tmp_path: Path) -> None:
    """In-memory fakes record every call and handle default, scripted, and missing cases."""
    downloader = FakeDownloader({"https://example.invalid/ok": b"abc"})
    dest = tmp_path / "ok.bin"
    downloader.download("https://example.invalid/ok", dest)
    assert dest.read_bytes() == b"abc"
    assert len(downloader.calls) == 1

    with pytest.raises(DownloadError, match="Unexpected download URL"):
        downloader.download("https://example.invalid/unknown", tmp_path / "missing.bin")

    default_runner = FakeProcessRunner()
    res = default_runner.run(ProcessRequest(argv=("quint", "--version")))
    assert res == ProcessResult(returncode=0, stdout="", stderr="")
    assert len(default_runner.calls) == 1
    assert default_runner.calls[0].stdio is StdioMode.CAPTURE

    res_inherit = default_runner.run(
        ProcessRequest(argv=("quint", "--help"), stdio=StdioMode.INHERIT)
    )
    assert res_inherit == ProcessResult(returncode=0, stdout="", stderr="")
    assert default_runner.calls[1].stdio is StdioMode.INHERIT


def test_loopback_port_allocator_returns_bindable_ports() -> None:
    """LoopbackPortAllocator yields ephemeral ports on 127.0.0.1 that are free to bind."""
    allocator = LoopbackPortAllocator()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occupied_port = occupied.getsockname()[1]

        port = allocator.allocate()
        max_tcp_port = 65_535
        assert 1 <= port <= max_tcp_port
        assert port != occupied_port

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))


def test_fake_port_allocator_returns_scripted_and_sequential_ports() -> None:
    """FakePortAllocator returns scripted ports first and then increments sequentially."""
    expected_scripted = (45_001, 45_002)
    expected_next = 49_000
    allocator = FakePortAllocator(expected_scripted, start=expected_next)

    assert allocator.allocate() == expected_scripted[0]
    assert allocator.allocate() == expected_scripted[1]
    assert allocator.allocate() == expected_next
    assert allocator.allocate() == expected_next + 1
    assert allocator.allocated == [
        expected_scripted[0],
        expected_scripted[1],
        expected_next,
        expected_next + 1,
    ]


def test_subprocess_runner_start_verifies_tcp_port_ownership_and_terminates() -> None:
    """`SubprocessRunner.start` proves listener ownership by pgid and tears down the group."""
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
        runner = SubprocessRunner(terminate_grace_seconds=0.3)
        handle = runner.start(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", listener_code),
                env={"PATH": "/usr/bin:/bin"},
            )
        )
        try:
            deadline = time.monotonic() + 5.0
            owned = False
            while time.monotonic() < deadline:
                if handle.owns_tcp_port(port):
                    owned = True
                    break
                time.sleep(0.02)
            assert owned is True
            assert handle.owns_tcp_port(competing_port) is False
            pid = handle.pid
        finally:
            result = handle.terminate()

        assert result.returncode != 0
        assert handle.poll() == result.returncode
        assert handle.owns_tcp_port(port) is False
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_linux_proc_port_ownership_probe_works_on_any_host(tmp_path: Path) -> None:
    """Linux `/proc` ownership probe is testable on any host via injected `proc_root`."""
    fake_proc = tmp_path / "proc"
    (fake_proc / "net").mkdir(parents=True)
    port = 43_210
    port_hex = f"{port:04X}"
    other_hex = f"{port + 1:04X}"
    # Include header, short line, non-LISTEN (01), wrong port, zero inode, and valid inode.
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
    # Intentionally omit `net/tcp6` to exercise `OSError` continuation on missing proc table.

    (fake_proc / "self").mkdir()  # Non-digit entry skipped.
    # PID 101: wrong process group.
    (fake_proc / "101" / "fd").mkdir(parents=True)
    (fake_proc / "101" / "fd" / "3").symlink_to("socket:[54321]")
    # PID 102: matching pgid, but missing `fd/` directory -> OSError handled cleanly.
    (fake_proc / "102").mkdir()
    # PID 103: matching pgid, regular file in `fd/` (readlink OSError) + non-matching socket.
    (fake_proc / "103" / "fd").mkdir(parents=True)
    (fake_proc / "103" / "fd" / "3").write_text("not-a-symlink", encoding="utf-8")
    (fake_proc / "103" / "fd" / "4").symlink_to("socket:[99999]")
    # PID 104: matching pgid and holds the listening socket inode!
    (fake_proc / "104" / "fd").mkdir(parents=True)
    (fake_proc / "104" / "fd" / "5").symlink_to("socket:[54321]")

    pgids = {101: 999, 102: 42, 103: 42, 104: 42}

    assert _pgid_owns_tcp_port(42, port, proc_root=fake_proc, getpgid_fn=pgids.__getitem__) is True
    assert (
        _pgid_owns_tcp_port(777, port, proc_root=fake_proc, getpgid_fn=pgids.__getitem__) is False
    )
    # Port with no listening inodes returns False before walking proc_root.
    assert (
        _linux_pgid_owns_tcp_port(42, port + 99, proc_root=fake_proc, getpgid_fn=pgids.__getitem__)
        is False
    )
    # Unreadable/missing `proc_root` returns False gracefully when `net/tcp` has an inode.
    assert (
        _linux_pgid_owns_tcp_port(
            42,
            port,
            proc_root=tmp_path / "missing-proc",
            proc_net_files=(fake_proc / "net" / "tcp",),
            getpgid_fn=pgids.__getitem__,
        )
        is False
    )


def test_lsof_port_ownership_fallback_uses_abs_path_capped_timeout_and_reports_errors() -> None:
    """MacOS `lsof` fallback uses `/usr/sbin/lsof`, caps timeout, and raises on launch failure."""
    import subprocess as _subprocess  # noqa: PLC0415  Local alias for subprocess error types.

    recorded_calls: list[tuple[object, object]] = []

    def fake_lsof_match(
        argv: object,
        **_kwargs: object,
    ) -> _subprocess.CompletedProcess[str]:
        recorded_calls.append((argv, _kwargs.get("timeout")))
        return _subprocess.CompletedProcess(
            args=["/usr/sbin/lsof"],
            returncode=0,
            stdout="n127.0.0.1:8822\npnotanumber\np500\np600\n",
            stderr="",
        )

    def fake_getpgid(pid: int) -> int:
        if pid == 500:  # noqa: PLR2004  Synthetic vanished PID in lsof output.
            raise ProcessLookupError
        return 42

    assert (
        _lsof_pgid_owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.35,
            run_fn=fake_lsof_match,
            getpgid_fn=fake_getpgid,
        )
        is True
    )
    assert (
        _lsof_pgid_owns_tcp_port(
            999,
            8822,
            timeout_seconds=50.0,
            run_fn=fake_lsof_match,
            getpgid_fn=fake_getpgid,
        )
        is False
    )
    assert (
        _lsof_pgid_owns_tcp_port(
            42,
            8822,
            timeout_seconds=None,
            run_fn=fake_lsof_match,
            getpgid_fn=fake_getpgid,
        )
        is True
    )
    assert (
        _lsof_pgid_owns_tcp_port(
            42,
            8822,
            timeout_seconds=0.0,
            run_fn=fake_lsof_match,
            getpgid_fn=fake_getpgid,
        )
        is False
    )

    expected_three_calls = 3
    assert len(recorded_calls) == expected_three_calls
    assert recorded_calls[0][0] == [
        "/usr/sbin/lsof",
        "-nP",
        "-iTCP:8822",
        "-sTCP:LISTEN",
        "-Fp",
    ]
    assert recorded_calls[0][1] == pytest.approx(0.35)
    assert recorded_calls[1][1] == pytest.approx(2.0)
    assert recorded_calls[2][1] == pytest.approx(2.0)

    def fake_lsof_timeout(*_args: object, **_kwargs: object) -> _subprocess.CompletedProcess[str]:
        raise _subprocess.TimeoutExpired(cmd=["/usr/sbin/lsof"], timeout=0.35)

    assert (
        _lsof_pgid_owns_tcp_port(42, 8822, timeout_seconds=0.35, run_fn=fake_lsof_timeout) is False
    )

    def fake_lsof_fail(*_args: object, **_kwargs: object) -> _subprocess.CompletedProcess[str]:
        msg = "No such file or directory"
        raise FileNotFoundError(msg)

    with pytest.raises(ToolExecutionError, match="/usr/sbin/lsof"):
        _lsof_pgid_owns_tcp_port(42, 8822, timeout_seconds=1.0, run_fn=fake_lsof_fail)

    def fake_lsof_subproc_err(
        *_args: object,
        **_kwargs: object,
    ) -> _subprocess.CompletedProcess[str]:
        raise _subprocess.CalledProcessError(returncode=2, cmd=["/usr/sbin/lsof"])

    with pytest.raises(ToolExecutionError, match="/usr/sbin/lsof"):
        _lsof_pgid_owns_tcp_port(42, 8822, timeout_seconds=1.0, run_fn=fake_lsof_subproc_err)


def test_sigterm_during_teardown_grace_period_still_escalates_to_sigkill(tmp_path: Path) -> None:
    """SIGTERM delivered during the teardown grace period is deferred until SIGKILL completes."""
    pid_file = tmp_path / "stubborn.pid"
    parent_pid = os.getpid()
    # Child installs a SIGTERM handler that immediately SIGTERMs the parent during the grace
    # period and refuses to exit, forcing SubprocessRunner to complete SIGKILL escalation.
    stubborn_code = (
        "import os, pathlib, signal, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        f"signal.signal(signal.SIGTERM, lambda _s, _f: os.kill({parent_pid}, signal.SIGTERM)); "
        "time.sleep(60)"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.35, drain_timeout_seconds=1.0)

    with pytest.raises(CancellationError, match="SIGTERM"), cancellation_scope():
        runner.run(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", stubborn_code),
                env={"PATH": "/usr/bin:/bin"},
                timeout_seconds=0.4,
            )
        )

    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_sigterm_during_managed_process_terminate_grace_period_still_sigkills(
    tmp_path: Path,
) -> None:
    """SIGTERM during ManagedProcess.terminate() grace period cannot skip SIGKILL."""
    pid_file = tmp_path / "server.pid"
    parent_pid = os.getpid()
    stubborn_code = (
        "import os, pathlib, signal, time; "
        f"signal.signal(signal.SIGTERM, lambda _s, _f: os.kill({parent_pid}, signal.SIGTERM)); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.35, drain_timeout_seconds=1.0)
    with cancellation_scope():
        handle = runner.start(
            ProcessRequest(
                argv=(sys.executable, "-I", "-c", stubborn_code),
                env={"PATH": "/usr/bin:/bin"},
            )
        )
        deadline = time.monotonic() + 5.0
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.is_file()

        with pytest.raises(CancellationError, match="SIGTERM"):
            handle.terminate()

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_sighup_is_deferred_during_defer_cancellation_and_raises_cancellation_error() -> None:
    """SIGHUP is handled by `cancellation_scope` and deferred during `defer_cancellation`."""
    reached_after_sighup = False

    def _trigger() -> None:
        nonlocal reached_after_sighup
        with defer_cancellation():
            os.kill(os.getpid(), signal.SIGHUP)
            reached_after_sighup = True

    with cancellation_scope(), pytest.raises(CancellationError, match="SIGHUP"):
        _trigger()
    assert reached_after_sighup is True


def test_sigterm_deferred_during_defer_cancellation_block_raises_on_exit() -> None:
    """Nested `defer_cancellation` blocks delay raising CancellationError until outermost exit."""
    import threading  # noqa: PLC0415  Local import for worker-thread no-op check.

    reached_after_signal = False

    def _trigger() -> None:
        nonlocal reached_after_signal
        with defer_cancellation():
            with defer_cancellation():
                os.kill(os.getpid(), signal.SIGTERM)
                os.kill(os.getpid(), signal.SIGINT)
            reached_after_signal = True

    with cancellation_scope(), pytest.raises(CancellationError, match="SIGTERM"):
        _trigger()
    assert reached_after_signal is True

    # Legacy cancellation_check_context and is_cancellation_pending remain covered until ticket 08.
    from smolquint.process import (  # noqa: PLC0415  Legacy helpers removed in ticket 08.
        cancellation_check_context,
        is_cancellation_pending,
    )

    seen_pending = False

    def _trigger_with_check_id() -> None:
        nonlocal seen_pending
        with (
            cancellation_check_context("canary:counter:canary_moves"),
            defer_cancellation(),
        ):
            assert is_cancellation_pending() is False
            os.kill(os.getpid(), signal.SIGHUP)
            seen_pending = is_cancellation_pending()

    with cancellation_scope(), pytest.raises(CancellationError) as check_exc:
        _trigger_with_check_id()
    assert seen_pending is True
    assert check_exc.value.check_id == "canary:counter:canary_moves"

    worker_ok = False

    def _worker() -> None:
        nonlocal worker_ok
        with (
            cancellation_scope(),
            cancellation_check_context("witness:counter:reached_three"),
            defer_cancellation(),
        ):
            worker_ok = not is_cancellation_pending()

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5.0)
    assert worker_ok is True


def test_subprocess_runner_start_rejects_empty_argv_and_missing_executable() -> None:
    """`SubprocessRunner.start` rejects empty argv and missing executables consistently."""
    runner = SubprocessRunner()

    with pytest.raises(ToolExecutionError, match="empty"):
        runner.start(ProcessRequest(argv=()))

    with pytest.raises(ToolExecutionError, match="Failed to start"):
        runner.start(ProcessRequest(argv=("/nonexistent/smolquint-missing-server",)))


def test_subprocess_runner_start_wraps_emfile_on_capture_files_and_closes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EMFILE when opening stdout/stderr capture files closes open handles & raises ToolError."""
    import errno  # noqa: PLC0415  Local import for EMFILE errno simulation.
    import tempfile as _tempfile  # noqa: PLC0415  Local alias for TemporaryFile monkeypatch.

    runner = SubprocessRunner()
    req = ProcessRequest(argv=(sys.executable, "-I", "-c", "pass"))
    real_temp_file = _tempfile.TemporaryFile

    # Case 1: first TemporaryFile fails with EMFILE.
    def fail_first(*_args: object, **_kwargs: object) -> object:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(_tempfile, "TemporaryFile", fail_first)
    with pytest.raises(ToolExecutionError, match="Too many open files"):
        runner.start(req)

    # Case 2: first TemporaryFile succeeds, second fails with EMFILE -> first MUST be closed.
    opened_files: list[object] = []

    def fail_second(*, mode: str = "w+b") -> object:
        if not opened_files:
            fh = real_temp_file(mode=mode)
            opened_files.append(fh)
            return fh
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(_tempfile, "TemporaryFile", fail_second)
    with pytest.raises(ToolExecutionError, match="Too many open files"):
        runner.start(req)

    assert len(opened_files) == 1
    first_fh = opened_files[0]
    assert getattr(first_fh, "closed", False) is True


def test_sigterm_during_process_registration_still_tears_down_child_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM delivered during `Popen` registration defers and cleans up the spawned child."""
    import subprocess as _subprocess  # noqa: PLC0415  Local alias for Popen monkeypatch.

    spawned_pids: list[int] = []
    real_popen = _subprocess.Popen

    class _SigtermDuringInitPopen(_subprocess.Popen[str]):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[call-overload]
            spawned_pids.append(self.pid)
            os.kill(os.getpid(), signal.SIGTERM)

    runner = SubprocessRunner(terminate_grace_seconds=0.3)
    req = ProcessRequest(
        argv=(sys.executable, "-I", "-c", "import time; time.sleep(60)"),
        env={"PATH": "/usr/bin:/bin"},
    )
    monkeypatch.setattr(_subprocess, "Popen", _SigtermDuringInitPopen)
    try:
        with cancellation_scope(), pytest.raises(CancellationError, match="SIGTERM"):
            runner.run(req)
        with cancellation_scope(), pytest.raises(CancellationError, match="SIGTERM"):
            runner.start(req)
    finally:
        monkeypatch.setattr(_subprocess, "Popen", real_popen)

    expected_two_spawns = 2
    assert len(spawned_pids) == expected_two_spawns
    for pid in spawned_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_pgid_owns_tcp_port_dispatches_to_lsof_when_proc_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `/proc/net/tcp` does not exist (macOS), `_pgid_owns_tcp_port` uses `/usr/sbin/lsof`."""
    import subprocess as _subprocess  # noqa: PLC0415  Local alias for subprocess monkeypatch.

    import smolquint.process as process_module  # noqa: PLC0415  Local alias for proc constant.

    my_pid = os.getpid()
    my_pgid = os.getpgid(my_pid)
    monkeypatch.setattr(process_module, "_PROC_NET_FILES", (tmp_path / "missing-proc-tcp",))
    monkeypatch.setattr(
        _subprocess,
        "run",
        lambda *_a, **_kw: _subprocess.CompletedProcess(
            args=["/usr/sbin/lsof"],
            returncode=0,
            stdout=f"p{my_pid}\n",
            stderr="",
        ),
    )
    assert _pgid_owns_tcp_port(my_pgid, 8822, timeout_seconds=1.5) is True


def test_fake_process_runner_default_start_tracks_port_and_terminates() -> None:
    """Default `FakeProcessRunner.start` extracts `--port=<N>` and tracks lifecycle."""
    runner = FakeProcessRunner()
    handle = runner.start(ProcessRequest(argv=("apalache-mc", "server", "--port=41234")))
    expected_port = 41_234
    assert handle.pid > 0
    assert handle.poll() is None
    assert handle.owns_tcp_port(expected_port) is True
    assert handle.owns_tcp_port(expected_port + 1) is False
    result = handle.terminate()
    assert result.returncode == -signal.SIGTERM
    assert handle.poll() == -signal.SIGTERM
    assert handle.owns_tcp_port(expected_port) is False

    no_port = runner.start(ProcessRequest(argv=("quint", "verify")))
    assert no_port.owns_tcp_port(expected_port) is False
