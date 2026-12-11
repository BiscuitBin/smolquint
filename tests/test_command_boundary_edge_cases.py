# Copyright 2026 Steven Cutting
"""Dual-backend regression tests for REVIEW 03 edge cases on command boundary and async check."""

import contextlib
import gzip
import hashlib
import io
import os
import signal
import sys
import tarfile
from pathlib import Path

import anyio
import pytest
import typer
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.quint as quint_module
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME, SpecTestTarget
from smolquint.errors import CacheError
from smolquint.fakes import FakeDownloader, FakeProcessRunner
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult
from smolquint.quint import QuintToolchain, TypecheckSpecResult, run_spec_test, typecheck_spec
from smolquint.workflows import CheckReport, Runtime, run_check

SIGNAL_EXIT_OFFSET = 128
VERIFY_TOOL_ERROR_EXIT = 3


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


def _kill_pid_quietly(pid_file: Path) -> None:
    if not pid_file.is_file():
        return
    for line in pid_file.read_text(encoding="utf-8").splitlines():
        if line.strip().isdigit():
            pid = int(line.strip())
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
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
        "from smolquint.process import AnyioProcessRunner",
        "from smolquint.fakes import FakeDownloader",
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
        (
            "    process_runner=AnyioProcessRunner("
            f"terminate_grace_seconds={terminate_grace_seconds!r}),"
        ),
        "    pins=pins,",
        ")",
        "cli_module._build_runtime = lambda: rt",
    ]


# ---------------- Finding (1): Late signals landing as the command finishes ---


@pytest.mark.anyio
@pytest.mark.parametrize(
    "signals_to_send",
    [
        (signal.SIGTERM,),
        (signal.SIGTERM, signal.SIGHUP),
        (signal.SIGINT, signal.SIGTERM, signal.SIGHUP),
    ],
)
async def test_run_command_async_drains_late_signals_at_body_exit(
    signals_to_send: tuple[signal.Signals, ...],
) -> None:
    """Signals sent right as the body returns are drained, reporting the first without killing."""

    async def _body(_ctx: CommandContext) -> str:
        for sig in signals_to_send:
            os.kill(os.getpid(), sig)
        return "should-not-succeed"

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(_body, command_label="Check")

    assert exc_info.value.sig is signals_to_send[0]
    assert str(exc_info.value) == f"Check interrupted by {signals_to_send[0].name}."


@pytest.mark.anyio
async def test_late_sigterm_during_final_test_out_read_interrupts_check_cli(
    tmp_path: Path,
) -> None:
    """SIGTERM arriving while `check` reads final `test-out.json` exits 143, never 0."""
    project = tmp_path / "late-sig-project"
    _write_project(project, with_tests=True)
    cache_dir = tmp_path / "late-sig-cache"

    # Fake quint writes valid test-out.json, immediately delivers SIGTERM to its parent
    # (`smolquint check`), and exits 0 — reproducing the race during final JSON read.
    fake_quint = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, sys\n"
        "if sys.argv[1] == 'test':\n"
        "    for tok in sys.argv:\n"
        "        if tok.startswith('--out='):\n"
        "            pathlib.Path(tok.removeprefix('--out=')).write_text(\n"
        "                json.dumps({'stage': 'testing', 'passed': ['incrementTest'], "
        "'failed': [], 'ignored': []}),\n"
        "                encoding='utf-8',\n"
        "            )\n"
        "    os.kill(os.getppid(), signal.SIGTERM)\n"
        "sys.exit(0)\n"
    ).encode()
    eval_tar = _build_deterministic_evaluator_tar()
    driver_lines = [
        *_build_driver_setup(
            project=project,
            cache_dir=cache_dir,
            fake_quint=fake_quint,
            eval_tar=eval_tar,
        ),
        "cli_module.app(['check'], prog_name='smolquint')",
    ]

    runner = AnyioProcessRunner(terminate_grace_seconds=0.5)
    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-c", "\n".join(driver_lines)),
            cwd=project,
            env=_subprocess_env(),
            timeout_seconds=10.0,
        )
    )

    assert result.timed_out is False
    assert result.returncode == SIGNAL_EXIT_OFFSET + int(signal.SIGTERM), (
        f"stdout={result.stdout!r}, stderr={result.stderr!r}"
    )
    assert "Error: Check interrupted by SIGTERM." in result.stderr


# ------- Finding (2): Inherited SIG_IGN and restoring host signal handlers ---


@pytest.mark.anyio
async def test_inherited_sig_ign_is_preserved_for_nohup_style_check_in_subprocess(
    tmp_path: Path,
) -> None:
    """`nohup`-style inherited `SIG_IGN` on SIGHUP stays ignored across `smolquint check`."""
    project = tmp_path / "nohup-project"
    _write_project(project, with_tests=False)
    cache_dir = tmp_path / "nohup-cache"
    ready_file = tmp_path / "nohup-ready"
    release_file = tmp_path / "nohup-release"

    fake_quint = (
        f"#!{sys.executable}\n"
        "import pathlib, sys, time\n"
        f"release = pathlib.Path({str(release_file)!r})\n"
        f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')\n"
        "deadline = time.monotonic() + 5.0\n"
        "while not release.is_file() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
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
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)",
        "cli_module.app(['check'], prog_name='smolquint', standalone_mode=False)",
        "assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN",
    ]

    outer = AnyioProcessRunner(terminate_grace_seconds=0.5)
    async with outer.start(
        ProcessRequest(
            argv=(sys.executable, "-c", "\n".join(driver_lines)),
            cwd=project,
            env=_subprocess_env(),
        )
    ) as host_proc:
        await _wait_for_file(ready_file, timeout_seconds=5.0)
        os.kill(host_proc.pid, signal.SIGHUP)
        await anyio.sleep(0.05)
        release_file.write_text("go", encoding="utf-8")
        with anyio.fail_after(10.0):
            rc = await host_proc.wait()
        result = await host_proc.terminate()

    assert rc == 0, f"stdout={result.stdout!r}, stderr={result.stderr!r}"
    assert "PASS specs/counter.qnt" in result.stdout
    assert result.stderr == ""


@pytest.mark.anyio
async def test_embedded_cli_check_restores_exact_host_signal_handlers_in_subprocess(
    tmp_path: Path,
) -> None:
    """Embedded `cli.app(['check'], standalone_mode=False)` restores prior host signal handlers."""
    project = tmp_path / "embedded-project"
    _write_project(project, with_tests=False)
    cache_dir = tmp_path / "embedded-cache"

    fake_quint = f"#!{sys.executable}\nimport sys\nsys.exit(0)\n".encode()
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
        "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):",
        "    signal.signal(sig, host_handler)",
        "cli_module.app(['check'], prog_name='smolquint', standalone_mode=False)",
        "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):",
        "    assert signal.getsignal(sig) is host_handler, (sig, signal.getsignal(sig))",
        "os.kill(os.getpid(), signal.SIGTERM)",
        "assert seen == [int(signal.SIGTERM)], seen",
    ]

    runner = AnyioProcessRunner(terminate_grace_seconds=0.5)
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
    assert "PASS specs/counter.qnt" in result.stdout


@pytest.mark.anyio
async def test_run_command_async_with_all_handled_signals_ignored_runs_cleanly(
    anyio_backend: str,
) -> None:
    """When SIGINT, SIGTERM, and SIGHUP are all SIG_IGN, `run_command_async` succeeds cleanly."""
    driver = "\n".join(
        [
            "import os, signal, anyio",
            "import smolquint.cli as cli_module",
            "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):",
            "    signal.signal(sig, signal.SIG_IGN)",
            "async def _body(_ctx):",
            "    os.kill(os.getpid(), signal.SIGHUP)",
            "    return 'ignored-ok'",
            "async def _main():",
            "    return await cli_module.run_command_async(_body, command_label='Check')",
            f"res = anyio.run(_main, backend={anyio_backend!r})",
            "assert res == 'ignored-ok', res",
            "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):",
            "    assert signal.getsignal(sig) == signal.SIG_IGN",
        ]
    )

    runner = AnyioProcessRunner(terminate_grace_seconds=0.5)
    result = await runner.run(
        ProcessRequest(
            argv=(sys.executable, "-c", driver),
            env=_subprocess_env(),
            timeout_seconds=10.0,
        )
    )
    assert result.timed_out is False
    assert result.returncode == 0, f"stdout={result.stdout!r}, stderr={result.stderr!r}"


# - Finding (3): Timed-out check discards partial output on incomplete drain --


def _make_escaped_drain_toolchain(tmp_path: Path) -> tuple[Path, Path, QuintToolchain]:
    project = tmp_path / "drain-project"
    _write_project(project, with_tests=True)
    escaped_pid_file = tmp_path / "escaped.pid"
    fake_quint_path = tmp_path / "fake-quint"
    fake_quint_path.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys\n"
        "if sys.argv[1:] == ['--warm']:\n"
        "    sys.exit(0)\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-I', '-c', 'import time; time.sleep(60)'],\n"
        "    start_new_session=True,\n"
        ")\n"
        f"pathlib.Path({str(escaped_pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "sys.stdout.write('stdout before timeout\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('stderr before timeout\\n')\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )
    fake_quint_path.chmod(0o755)
    quint_home = tmp_path / "quint-home"
    quint_home.mkdir()
    return project, escaped_pid_file, QuintToolchain(binary=fake_quint_path, quint_home=quint_home)


# The first exec of a freshly written script can stall ~0.5 s on macOS while
# the system vets it, so warm the fake once and leave the drain cases headroom.
_DRAIN_CASE_TIMEOUT_SECONDS = 1.0


async def _warm_fake_quint(
    runner: AnyioProcessRunner, toolchain: QuintToolchain, cwd: Path
) -> None:
    warm = await runner.run(
        ProcessRequest(
            argv=(str(toolchain.binary), "--warm"),
            cwd=cwd,
            env={"PATH": "/usr/bin:/bin"},
            timeout_seconds=30.0,
        )
    )
    assert warm.returncode == 0, warm


def _clear_escaped(escaped_pid_file: Path) -> None:
    _kill_pid_quietly(escaped_pid_file)
    escaped_pid_file.unlink(missing_ok=True)


@pytest.mark.anyio
async def test_timed_out_check_discards_incomplete_drain_output_while_runner_keeps_partial_bytes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Incomplete timeout drain sets `drain_completed=False`; runner keeps bytes, check drops."""
    project, escaped_pid_file, toolchain = _make_escaped_drain_toolchain(tmp_path)
    runner = AnyioProcessRunner(terminate_grace_seconds=0.1, drain_timeout_seconds=0.15)

    try:
        await _warm_fake_quint(runner, toolchain, project)
        # 1. Direct AnyioProcessRunner client still gets partial bytes AND drain_completed=False.
        raw = await runner.run(
            ProcessRequest(
                argv=(str(toolchain.binary), "typecheck"),
                cwd=project,
                env={"PATH": "/usr/bin:/bin"},
                timeout_seconds=_DRAIN_CASE_TIMEOUT_SECONDS,
            )
        )
        assert raw.timed_out is True
        assert raw.drain_completed is False
        assert "stdout before timeout" in raw.stdout
        assert "stderr before timeout" in raw.stderr
        _clear_escaped(escaped_pid_file)

        # 2. `typecheck_spec` discards incomplete-drain partial output (base parity).
        tc_res = await typecheck_spec(
            toolchain=toolchain,
            project_root=project,
            spec_relpath=Path("specs/counter.qnt"),
            runner=runner,
            timeout_seconds=_DRAIN_CASE_TIMEOUT_SECONDS,
        )
        assert tc_res.passed is False
        assert tc_res.tool_error is True
        assert tc_res.error is not None
        assert "timed out" in tc_res.error
        assert (tc_res.stdout, tc_res.stderr) == ("", "")
        with pytest.raises(typer.Exit) as report_exit:
            cli_module._emit_check_report(CheckReport(specs=(tc_res,)))  # noqa: SLF001  Direct render parity check.
        assert report_exit.value.exit_code == 1
        rendered_err = capsys.readouterr().err
        assert "timed out" in rendered_err
        assert "stdout before timeout" not in rendered_err
        assert "stderr before timeout" not in rendered_err
        _clear_escaped(escaped_pid_file)

        # 3. `run_spec_test` also discards incomplete-drain partial output (base parity).
        test_res = await run_spec_test(
            toolchain=toolchain,
            project_root=project,
            target=SpecTestTarget(spec=Path("specs/counter.qnt")),
            runner=runner,
            timeout_seconds=_DRAIN_CASE_TIMEOUT_SECONDS,
        )
        assert test_res.passed is False
        assert test_res.tool_error is True
        assert test_res.error is not None
        assert "timed out" in test_res.error
        assert (test_res.stdout, test_res.stderr) == ("", "")
        _clear_escaped(escaped_pid_file)

        # 4. Completed drain on timeout (`drain_completed=True`) preserves captured streams.
        completed_fake = FakeProcessRunner(
            lambda _req: ProcessResult(
                returncode=-signal.SIGTERM,
                stdout="flushed out\n",
                stderr="flushed err\n",
                timed_out=True,
                drain_completed=True,
            )
        )
        completed_tc = await typecheck_spec(
            toolchain=toolchain,
            project_root=project,
            spec_relpath=Path("specs/counter.qnt"),
            runner=completed_fake,
            timeout_seconds=_DRAIN_CASE_TIMEOUT_SECONDS,
        )
        assert (completed_tc.stdout, completed_tc.stderr) == ("flushed out\n", "flushed err\n")
    finally:
        _kill_pid_quietly(escaped_pid_file)


# ----- Finding (5): Signal during check report rendering stays in boundary ---


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signal_during_check_report_rendering_exits_with_interrupt_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """A signal delivered while `smolquint check` prints its report exits 128+sig with message."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)
    project = tmp_path / f"report-sig-{sig.name}"
    _write_project(project, with_tests=False)
    monkeypatch.chdir(project)

    quint_bytes = b"#!/bin/sh\nexit 0\n"
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(quint_bytes, eval_tar)
    q_pin = pins.quint_for(Platform.LINUX_X86_64)
    e_pin = pins.evaluator_for(Platform.LINUX_X86_64)
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-{sig.name}",
        downloader=FakeDownloader({q_pin.url: quint_bytes, e_pin.url: eval_tar}),
        process_runner=FakeProcessRunner(
            lambda _req: ProcessResult(returncode=0, stdout="", stderr="")
        ),
        pins=pins,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    real_echo_spec = cli_module._echo_spec_result  # noqa: SLF001  Wrap report rendering in test.

    def _echo_and_signal(item: TypecheckSpecResult) -> None:
        real_echo_spec(item)
        os.kill(os.getpid(), sig)

    monkeypatch.setattr(cli_module, "_echo_spec_result", _echo_and_signal)

    result = CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"}).invoke(
        cli_module.app,
        ["check"],
        prog_name="smolquint",
    )

    assert result.exit_code == SIGNAL_EXIT_OFFSET + int(sig)
    assert f"Error: Check interrupted by {sig.name}." in result.stderr


@pytest.mark.anyio
async def test_signal_during_report_step_in_run_command_async_on_both_backends(
    tmp_path: Path,
) -> None:
    """Report step inside `run_command_async` turns a late signal into CommandCancelledError."""
    project = tmp_path / "async-report-sig"
    _write_project(project, with_tests=False)
    quint_bytes = b"#!/bin/sh\nexit 0\n"
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(quint_bytes, eval_tar)
    q_pin = pins.quint_for(Platform.LINUX_X86_64)
    e_pin = pins.evaluator_for(Platform.LINUX_X86_64)
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache-async-report",
        downloader=FakeDownloader({q_pin.url: quint_bytes, e_pin.url: eval_tar}),
        process_runner=FakeProcessRunner(
            lambda _req: ProcessResult(returncode=0, stdout="", stderr="")
        ),
        pins=pins,
    )

    async def _body(_ctx: CommandContext) -> None:
        report = await run_check(project, runtime)
        assert report.passed is True
        os.kill(os.getpid(), signal.SIGTERM)
        # Simulate non-zero report exit raised right as the signal lands.
        raise typer.Exit(code=1)

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(_body, command_label="Check")

    assert exc_info.value.sig is signal.SIGTERM
    assert isinstance(exc_info.value.__cause__, typer.Exit)


# -------- Finding (6): on_cancel errors never hide the primary interrupt -----


def test_on_cancel_error_keeps_interrupt_as_primary_result(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failing `on_cancel` callback reports cleanup failure as context without hiding cancel."""

    def _boom_cleanup() -> None:
        msg = "receipt directory read-only"
        raise CacheError(msg)

    async def _cancelled(_ctx: CommandContext) -> None:
        raise CommandCancelledError(
            signal.SIGTERM,
            command_label="Verification",
            check_id="instance:demo",
        )

    with pytest.raises(typer.Exit) as cancel_exit:
        cli_module.run_command(
            _cancelled,
            command_label="Verification",
            cancel_exit_code=VERIFY_TOOL_ERROR_EXIT,
            on_cancel=_boom_cleanup,
        )
    assert cancel_exit.value.exit_code == VERIFY_TOOL_ERROR_EXIT
    err = capsys.readouterr().err
    assert "Error: Verification interrupted by SIGTERM during instance:demo." in err
    assert "receipt directory read-only" in err

    async def _kbd(_ctx: CommandContext) -> None:
        raise KeyboardInterrupt

    with pytest.raises(typer.Exit) as kbd_exit:
        cli_module.run_command(
            _kbd,
            command_label="Check",
            on_cancel=_boom_cleanup,
        )
    assert kbd_exit.value.exit_code == SIGNAL_EXIT_OFFSET + int(signal.SIGINT)
    kbd_err = capsys.readouterr().err
    assert "Error: Check interrupted." in kbd_err
    assert "receipt directory read-only" in kbd_err


# --- Round 2 (8): settle_signals() cancels before irreversible rendering -----


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_settle_signals_cancels_before_rendering_on_both_backends(
    sig: signal.Signals,
) -> None:
    """A signal sent synchronously before `await ctx.settle_signals()` aborts before rendering."""
    rendered: list[str] = []

    async def _body(ctx: CommandContext) -> None:
        os.kill(os.getpid(), sig)
        await ctx.settle_signals()
        rendered.append("PASS specs/counter.qnt")

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(_body, command_label="Check")

    assert rendered == []
    assert exc_info.value.sig is sig
    assert exc_info.value.__cause__ is None
    assert str(exc_info.value) == f"Check interrupted by {sig.name}."


@pytest.mark.anyio
async def test_settle_signals_proceeds_when_no_signal_and_checkpoints_without_drainer() -> None:
    """`settle_signals()` lets rendering proceed with no signal and checkpoints when standalone."""
    rendered: list[str] = []

    async def _body(ctx: CommandContext) -> str:
        await ctx.settle_signals()
        rendered.append("PASS specs/counter.qnt")
        return "ok"

    assert await cli_module.run_command_async(_body, command_label="Check") == "ok"
    assert rendered == ["PASS specs/counter.qnt"]

    # Standalone CommandContext (no signal drainer, matching the all-SIG_IGN path).
    standalone = CommandContext()
    await standalone.settle_signals()
    reached_after_cancel = False
    with anyio.CancelScope() as scope:
        scope.cancel()
        await standalone.settle_signals()
        reached_after_cancel = True  # pragma: no cover  Must be cancelled at checkpoint.
    assert scope.cancelled_caught is True
    assert reached_after_cancel is False


def test_sigint_during_final_test_out_json_read_renders_empty_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGINT during `quint._read_out_json` exits 130 with empty stdout and interrupt stderr."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)
    project = tmp_path / "settle-check-project"
    _write_project(project, with_tests=True)
    monkeypatch.chdir(project)

    def _handle(request: ProcessRequest) -> ProcessResult:
        if request.argv[1] == "test":
            for tok in request.argv:
                if tok.startswith("--out="):
                    Path(tok.removeprefix("--out=")).write_text(
                        '{"stage": "testing", "passed": ["incrementTest"], '
                        '"failed": [], "ignored": []}',
                        encoding="utf-8",
                    )
                    break
        return ProcessResult(returncode=0, stdout="", stderr="")

    quint_bytes = b"#!/bin/sh\nexit 0\n"
    eval_tar = _build_deterministic_evaluator_tar()
    pins = _make_pins(quint_bytes, eval_tar)
    q_pin = pins.quint_for(Platform.LINUX_X86_64)
    e_pin = pins.evaluator_for(Platform.LINUX_X86_64)
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "settle-check-cache",
        downloader=FakeDownloader({q_pin.url: quint_bytes, e_pin.url: eval_tar}),
        process_runner=FakeProcessRunner(_handle),
        pins=pins,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    real_read_out = quint_module._read_out_json  # noqa: SLF001  Reproduce final-read SIGINT race.

    def _read_out_and_sigint(out_json: Path) -> dict[str, object] | None:
        payload = real_read_out(out_json)
        os.kill(os.getpid(), signal.SIGINT)
        return payload

    monkeypatch.setattr(quint_module, "_read_out_json", _read_out_and_sigint)

    result = CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"}).invoke(
        cli_module.app,
        ["check"],
        prog_name="smolquint",
    )

    assert result.exit_code == SIGNAL_EXIT_OFFSET + int(signal.SIGINT)
    assert result.stdout == ""
    assert result.stderr == "Error: Check interrupted by SIGINT.\n"


# ------ Round 2 (9): Outer cancellation propagates natively on exit ----------


@pytest.mark.anyio
async def test_outer_cancel_not_swallowed_on_return_error_or_local_signal() -> None:
    """Cancelling an enclosing scope always propagates natively out of `run_command_async`."""
    # 1. Body cancels outer scope and returns a value (41).
    returned: list[int] = []
    with anyio.CancelScope() as outer_return:

        async def _return_after_outer_cancel(_ctx: CommandContext) -> int:
            outer_return.cancel()
            return 41

        returned.append(
            await cli_module.run_command_async(_return_after_outer_cancel, command_label="Check")
        )
    assert outer_return.cancelled_caught is True
    assert returned == []

    # 2. Body cancels outer scope and raises CacheError.
    with anyio.CancelScope() as outer_error:

        async def _raise_after_outer_cancel(_ctx: CommandContext) -> None:
            outer_error.cancel()
            msg = "should not hide outer cancel"
            raise CacheError(msg)

        await cli_module.run_command_async(_raise_after_outer_cancel, command_label="Check")
    assert outer_error.cancelled_caught is True

    # 3. Local signal is recorded AND outer scope is cancelled before body returns.
    with anyio.CancelScope() as outer_and_signal:

        async def _signal_and_outer_cancel(ctx: CommandContext) -> int:
            with anyio.move_on_after(2.0, shield=True):
                os.kill(os.getpid(), signal.SIGTERM)
                await ctx.settle_signals()
                outer_and_signal.cancel()
            return 41

        await cli_module.run_command_async(_signal_and_outer_cancel, command_label="Check")
    assert outer_and_signal.cancelled_caught is True
