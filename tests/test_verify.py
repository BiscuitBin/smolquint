# Copyright 2026 Steven Cutting
"""Offline tests for `smolquint verify`, Apalache lifecycle, ports, and exit codes."""

import hashlib
import io
import json
import os
import signal
import socket
import sys
import tarfile
from pathlib import Path

import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
from smolquint.config import CONFIG_FILENAME, VerifyInstanceConfig
from smolquint.errors import DownloadError, ToolExecutionError, UnsupportedPlatformError
from smolquint.fakes import FakeDownloader, FakePortAllocator, FakeProcessRunner
from smolquint.pins import ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest, ProcessResult, SubprocessRunner
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyInterruptedError,
    VerifyOutcome,
    VerifyToolchain,
    handle_sigterm_as_interrupt,
    parse_quint_verify_output,
    verify_instance,
)
from smolquint.workflows import Runtime

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
FAKE_QUINT_SHA256 = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
EXPECTED_TWO_CHECKS = 2
EXPECTED_THREE_DOWNLOADS = 3
EXPECTED_THREE_ATTEMPTS = 3


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


def _build_archive(files: dict[str, tuple[bytes, int]]) -> bytes:
    """Create a `.tar.gz` archive containing regular files with explicit modes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, (content, mode) in files.items():
            info = tarfile.TarInfo(name=rel)
            info.type = tarfile.REGTYPE
            info.size = len(content)
            info.mode = mode
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _fake_jre_archive(platform: Platform) -> bytes:
    if platform is Platform.DARWIN_ARM64:
        entry = "jdk-21.0.13.1+2-jre/Contents/Home/bin/java"
    else:
        entry = "jdk-21.0.13.1+2-jre/bin/java"
    return _build_archive({entry: (b"#!/bin/sh\nexit 0\n", 0o755)})


def _fake_apalache_archive() -> bytes:
    return _build_archive(
        {
            "apalache/bin/apalache-mc": (b"#!/bin/sh\nexit 0\n", 0o755),
            "apalache/lib/apalache.jar": (b"fake-jar", 0o644),
        }
    )


def _test_verify_pin_set(
    *,
    quint_bytes: bytes = FAKE_QUINT_BYTES,
    linux_jre_bytes: bytes | None = None,
    darwin_jre_bytes: bytes | None = None,
    apalache_bytes: bytes | None = None,
) -> tuple[PinSet, dict[str, bytes]]:
    ljre = _fake_jre_archive(Platform.LINUX_X86_64) if linux_jre_bytes is None else linux_jre_bytes
    djre = (
        _fake_jre_archive(Platform.DARWIN_ARM64) if darwin_jre_bytes is None else darwin_jre_bytes
    )
    apal = _fake_apalache_archive() if apalache_bytes is None else apalache_bytes

    quint_sha = hashlib.sha256(quint_bytes).hexdigest()
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={
            Platform.LINUX_X86_64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/quint-linux-amd64",
                sha256=quint_sha,
                filename="quint-linux-amd64",
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/quint-macos-arm64",
                sha256=quint_sha,
                filename="quint-macos-arm64",
            ),
        },
        jre={
            Platform.LINUX_X86_64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/jre-linux.tar.gz",
                sha256=hashlib.sha256(ljre).hexdigest(),
                filename="jre-linux.tar.gz",
                entrypoint="jdk-21.0.13.1+2-jre/bin/java",
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/jre-darwin.tar.gz",
                sha256=hashlib.sha256(djre).hexdigest(),
                filename="jre-darwin.tar.gz",
                entrypoint="jdk-21.0.13.1+2-jre/Contents/Home/bin/java",
            ),
        },
        apalache=ArtifactPin(
            name="apalache",
            version="0.62.4",
            platform=None,
            url="https://example.invalid/apalache.tgz",
            sha256=hashlib.sha256(apal).hexdigest(),
            filename="apalache.tgz",
            entrypoint="apalache/bin/apalache-mc",
        ),
    )
    payloads = {
        pins.quint_for(Platform.LINUX_X86_64).url: quint_bytes,
        pins.quint_for(Platform.DARWIN_ARM64).url: quint_bytes,
        pins.jre_for(Platform.LINUX_X86_64).url: ljre,
        pins.jre_for(Platform.DARWIN_ARM64).url: djre,
        pins.apalache.url: apal,
    }
    return pins, payloads


def _extract_flag(argv: tuple[str, ...], prefix: str) -> str:
    for arg in argv:
        if arg.startswith(prefix):
            return arg.removeprefix(prefix)
    msg = f"flag {prefix!r} not found in {argv!r}"
    raise AssertionError(msg)


def _write_json_out(request: ProcessRequest, payload: dict[str, object]) -> None:
    out_path = Path(_extract_flag(request.argv, "--out="))
    out_path.write_text(json.dumps(payload), encoding="utf-8")


def _make_project(tmp_path: Path, verify_toml: str) -> Path:
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        f'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n{verify_toml}',
        encoding="utf-8",
    )
    return project


def _make_runtime(
    tmp_path: Path,
    *,
    platform: Platform = Platform.LINUX_X86_64,
    process_runner: FakeProcessRunner | None = None,
    downloader: FakeDownloader | None = None,
    cache_dir: Path | None = None,
) -> tuple[Runtime, FakeDownloader, FakeProcessRunner, FakePortAllocator]:
    pins, payloads = _test_verify_pin_set()
    active_downloader = FakeDownloader(payloads=payloads) if downloader is None else downloader
    runner = process_runner or FakeProcessRunner()
    ports = FakePortAllocator(start=42_000)
    runtime = Runtime(
        platform=platform,
        cache_dir=(tmp_path / "user-cache") if cache_dir is None else cache_dir,
        downloader=active_downloader,
        process_runner=runner,
        pins=pins,
        port_allocator=ports,
    )
    return runtime, active_downloader, runner, ports


def test_cli_help_lists_verify() -> None:
    """`smolquint --help` documents the `verify` subcommand."""
    result = _cli_runner().invoke(cli_module.app, ["--help"], prog_name="smolquint")
    assert result.exit_code == 0, result.output
    assert "verify" in result.stdout


class _ParseCase:
    """Expected result for one `parse_quint_verify_output` test case."""

    def __init__(
        self,
        *,
        returncode: int,
        content: str | None,
        status: QuintVerifyStatus,
        missing: bool = False,
        has_trace: bool = False,
    ) -> None:
        self.returncode = returncode
        self.content = content
        self.status = status
        self.missing = missing
        self.has_trace = has_trace


@pytest.mark.parametrize(
    "case",
    [
        _ParseCase(
            returncode=0,
            content=json.dumps({"stage": "verifying", "status": "ok"}),
            status=QuintVerifyStatus.OK,
        ),
        _ParseCase(
            returncode=0,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "observed",
                    "reached": ["obs_hit"],
                    "trace": {"states": []},
                }
            ),
            status=QuintVerifyStatus.OBSERVED,
            has_trace=True,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": {"states": [{}]},
                }
            ),
            status=QuintVerifyStatus.VIOLATION,
            has_trace=True,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "reached a deadlock",
                    "trace": {"states": [{}]},
                }
            ),
            status=QuintVerifyStatus.DEADLOCK,
            has_trace=True,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "not observed",
                    "message": "Observation not reached",
                }
            ),
            status=QuintVerifyStatus.NOT_OBSERVED,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps({"stage": "typechecking", "message": "typechecking failed"}),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "failure",
                    "message": "Expansion of InfSet is not supported yet",
                }
            ),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(returncode=1, content=None, status=QuintVerifyStatus.TOOL_ERROR, missing=True),
        _ParseCase(returncode=0, content=None, status=QuintVerifyStatus.TOOL_ERROR, missing=True),
        _ParseCase(returncode=0, content="{not valid json", status=QuintVerifyStatus.TOOL_ERROR),
        _ParseCase(
            returncode=0,
            content=json.dumps({"stage": "verifying", "status": "unknown"}),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps({"stage": "verifying", "status": "violation", "message": "odd"}),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=2,
            content=json.dumps({"stage": "verifying", "status": "ok"}),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
    ],
)
def test_parse_quint_verify_output_matches_decision_0011(
    tmp_path: Path,
    case: _ParseCase,
) -> None:
    """Exit code plus `--out` JSON classification follows decision 0011 strictly."""
    out_path = tmp_path / "out.json"
    if case.content is not None:
        out_path.write_text(case.content, encoding="utf-8")

    parsed = parse_quint_verify_output(case.returncode, out_path)

    assert parsed.status is case.status
    assert parsed.out_file_missing is case.missing
    assert parsed.has_trace is case.has_trace


def test_cli_verify_installs_tools_reuses_cache_and_passes_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint verify` installs Quint/JRE/Apalache, isolates env/cwd/ports, and reuses cache."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "safe_one"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "my_init"\n'
            'step = "my_step"\n'
            "max_steps = 5\n"
            'invariants = ["inv_a", "inv_b"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "safe_two"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 3\n"
            'invariants = ["inv_a"]\n'
        ),
    )
    monkeypatch.chdir(project)

    observed_quint_homes: list[bool] = []

    def handle(request: ProcessRequest) -> ProcessResult:
        assert request.env is not None
        qh = Path(request.env["QUINT_HOME"])
        observed_quint_homes.append(
            (qh / "apalache-dist-0.62.4" / "apalache" / "bin" / "apalache-mc").is_file()
        )
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, downloader, proc_runner, ports = _make_runtime(
        tmp_path,
        process_runner=FakeProcessRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    before_entries = sorted(p.relative_to(project) for p in project.rglob("*"))

    first = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert first.exit_code == VERIFY_EXIT_OK, first.output
    assert "HELD instance:safe_one" in first.stdout
    assert "HELD instance:safe_two" in first.stdout
    assert "2 held, 0 violated, 0 tool error(s)" in first.stdout
    assert first.stderr == ""
    assert len(downloader.calls) == EXPECTED_THREE_DOWNLOADS
    assert len(proc_runner.calls) == EXPECTED_TWO_CHECKS
    assert observed_quint_homes == [True, True]
    assert sorted(p.relative_to(project) for p in project.rglob("*")) == before_entries

    # Distinct ports allocated per run.
    assert len(ports.allocated) == EXPECTED_TWO_CHECKS
    assert len(set(ports.allocated)) == EXPECTED_TWO_CHECKS

    call = proc_runner.calls[0]
    assert call.argv[1] == "verify"
    assert "--backend=apalache" in call.argv
    assert "--apalache-version=0.62.4" in call.argv
    assert f"--server-endpoint=127.0.0.1:{ports.allocated[0]}" in call.argv
    assert "--main=counter" in call.argv
    assert "--init=my_init" in call.argv
    assert "--step=my_step" in call.argv
    assert "--max-steps=5" in call.argv
    assert "--invariant=inv_a,inv_b" in call.argv
    assert call.argv[-1] == str((project / "specs" / "counter.qnt").resolve())
    assert call.cwd is not None
    assert not call.cwd.is_relative_to(project.resolve())
    assert call.env is not None
    assert set(call.env) == {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}
    path_head = call.env["PATH"].split(os.pathsep)[0]
    assert path_head.endswith("jdk-21.0.13.1+2-jre/bin")
    for key in ("HOME", "TMPDIR", "QUINT_HOME"):
        assert "//" not in call.env[key]

    # Second run reuses all three cached tools with zero downloads.
    second = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert second.exit_code == VERIFY_EXIT_OK, second.output
    assert len(downloader.calls) == EXPECTED_THREE_DOWNLOADS


def test_cli_verify_darwin_arm64_uses_macos_jre_bundle_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On macOS arm64, PATH starts with `<jre>/Contents/Home/bin`."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "mac_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, proc_runner, _ports = _make_runtime(
        tmp_path,
        platform=Platform.DARWIN_ARM64,
        process_runner=FakeProcessRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_OK, res.output
    assert proc_runner.calls[0].env is not None
    path_head = proc_runner.calls[0].env["PATH"].split(os.pathsep)[0]
    assert path_head.endswith("jdk-21.0.13.1+2-jre/Contents/Home/bin")


def test_cli_verify_violation_and_deadlock_exit_1_distinct_from_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Violations and deadlocks report VIOLATED and exit 1 (distinct from exit 3 tool errors)."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "holds"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["inv_ok"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "breaks"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["inv_bad"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "stalls"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "deadlock"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["inv_ok"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        inv = _extract_flag(request.argv, "--invariant=")
        main = _extract_flag(request.argv, "--main=")
        if main == "deadlock":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "reached a deadlock",
                    "trace": {"states": []},
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        if inv == "inv_bad":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": {"states": []},
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, _runner, _ports = _make_runtime(
        tmp_path,
        process_runner=FakeProcessRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_VIOLATION
    assert "HELD instance:holds" in res.stdout
    assert "VIOLATED instance:breaks" in res.stderr
    assert "found a counterexample" in res.stderr
    assert "VIOLATED instance:stalls" in res.stderr
    assert "reached a deadlock" in res.stderr
    assert "1 held, 2 violated, 0 tool error(s)" in res.stderr


def test_cli_verify_tool_errors_exit_3_and_are_not_masked_by_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend/type/timeout/signal/launch/status errors exit 3 even alongside a violation."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "viol"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_viol"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "backend_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_backend"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "wrong_status"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_observed"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "timed_out"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_timeout"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "signaled"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_signal"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "launch_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_launch"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 2\n"
            'invariants = ["ok"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        main = _extract_flag(request.argv, "--main=")
        if main == "m_viol":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "violation", "message": "found a counterexample"},
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        if main == "m_backend":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "failure", "message": "unsupported InfSet"},
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        if main == "m_observed":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": ["w"]},
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        if main == "m_timeout":
            return ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True)
        if main == "m_signal":
            return ProcessResult(returncode=-signal.SIGKILL, stdout="", stderr="")
        msg = "exec format error"
        raise ToolExecutionError(msg)

    runtime, _dl, proc_runner, _ports = _make_runtime(
        tmp_path,
        process_runner=FakeProcessRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    expected_six_checks = 6
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert len(proc_runner.calls) == expected_six_checks
    assert "VIOLATED instance:viol" in res.stderr
    assert "TOOL_ERROR instance:backend_err" in res.stderr
    assert "unsupported InfSet" in res.stderr
    assert "TOOL_ERROR instance:wrong_status" in res.stderr
    assert "unexpected verify status" in res.stderr
    assert "TOOL_ERROR instance:timed_out" in res.stderr
    assert "timed out" in res.stderr
    assert "TOOL_ERROR instance:signaled" in res.stderr
    assert "SIGKILL" in res.stderr
    assert "TOOL_ERROR instance:launch_err" in res.stderr
    assert "exec format error" in res.stderr
    assert "0 held, 1 violated, 5 tool error(s)" in res.stderr


def test_verify_occupied_port_retries_with_fresh_port_and_bounds_retries(tmp_path: Path) -> None:
    """A pre-gRPC bind failure on an occupied port retries with a fresh port up to the bound."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    ap_tree = tmp_path / "ap-tree"
    ap_tree.mkdir()
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="retry_test",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=3,
        invariants=("ok",),
        timeout_seconds=30.0,
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occupied_port = occupied.getsockname()[1]

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]

        def bind_check_handler(request: ProcessRequest) -> ProcessResult:
            endpoint = _extract_flag(request.argv, "--server-endpoint=")
            port = int(endpoint.rsplit(":", 1)[1])
            if port == occupied_port:
                # Simulates Apalache failing to bind while Quint suppresses output under `--out`.
                return ProcessResult(returncode=1, stdout="", stderr="")
            _write_json_out(request, {"stage": "verifying", "status": "ok"})
            return ProcessResult(returncode=0, stdout="", stderr="")

        toolchain = VerifyToolchain(
            quint_binary=quint_bin,
            java_bin_dir=jre_bin,
            apalache_tree=ap_tree,
            apalache_version="0.62.4",
        )
        ports = FakePortAllocator([occupied_port, free_port])
        runner = FakeProcessRunner(bind_check_handler)
        result = verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=inst,
            runner=runner,
            port_allocator=ports,
        )

        assert result.outcome is VerifyOutcome.HELD
        assert result.raw_status is QuintVerifyStatus.OK
        assert result.attempts == EXPECTED_TWO_CHECKS
        assert result.port == free_port
        assert len(runner.calls) == EXPECTED_TWO_CHECKS

        # Exhausting every port attempt yields TOOL_ERROR (never VIOLATED).
        always_occupied_ports = FakePortAllocator([occupied_port, occupied_port, occupied_port])
        exhausted_runner = FakeProcessRunner(bind_check_handler)
        exhausted = verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=inst,
            runner=exhausted_runner,
            port_allocator=always_occupied_ports,
        )
        assert exhausted.outcome is VerifyOutcome.TOOL_ERROR
        assert exhausted.raw_status is QuintVerifyStatus.TOOL_ERROR
        assert exhausted.attempts == EXPECTED_THREE_ATTEMPTS
        assert exhausted.detail is not None
        assert "3 attempt(s)" in exhausted.detail


def test_verify_stops_descendant_apalache_server_on_failure_and_sigterm(tmp_path: Path) -> None:
    """Real SubprocessRunner kills lingering Apalache descendants on failure and SIGTERM."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    ap_tree = tmp_path / "ap-tree"
    ap_tree.mkdir()
    pid_file = tmp_path / "server.pid"

    # Fake quint script that spawns a descendant simulating Apalache, then exits with a violation.
    fail_script = tmp_path / "fake-quint-fail"
    fail_script.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, signal, subprocess, sys\n"
        "desc = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(60)'\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', desc], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', 'status': 'violation', "
        "'message': 'found a counterexample'}), encoding='utf-8')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fail_script.chmod(0o755)

    inst = VerifyInstanceConfig(
        name="teardown_fail",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        timeout_seconds=10.0,
    )
    runner = SubprocessRunner(terminate_grace_seconds=0.15)
    result = verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=fail_script,
            java_bin_dir=jre_bin,
            apalache_tree=ap_tree,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([43_111]),
    )
    assert result.outcome is VerifyOutcome.VIOLATED
    assert pid_file.is_file()
    desc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid, 0)

    # Now verify SIGTERM delivered during a running verify unwinds and kills the descendant too.
    pid_file.unlink()
    parent_pid = os.getpid()
    sigterm_script = tmp_path / "fake-quint-sigterm"
    sigterm_script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        f"os.kill({parent_pid}, signal.SIGTERM)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    sigterm_script.chmod(0o755)

    with pytest.raises(VerifyInterruptedError, match="SIGTERM"), handle_sigterm_as_interrupt():
        verify_instance(
            toolchain=VerifyToolchain(
                quint_binary=sigterm_script,
                java_bin_dir=jre_bin,
                apalache_tree=ap_tree,
                apalache_version="0.62.4",
            ),
            project_root=project,
            instance=inst,
            runner=runner,
            port_allocator=FakePortAllocator([43_112]),
        )

    assert pid_file.is_file()
    desc_pid_2 = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid_2, 0)


def test_cli_verify_preflight_and_interruption_errors_exit_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Config, missing-spec, cache-location, platform, download, checksum, and interrupt exit 3."""
    # 1. No [verify] instances configured -> exits 3 without downloading.
    project = _make_project(tmp_path, "")
    monkeypatch.chdir(project)
    runtime, downloader, proc_runner, _ports = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    no_inst = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert no_inst.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "No verify instances configured" in no_inst.stderr
    assert downloader.calls == []
    assert proc_runner.calls == []

    # 2. Missing spec file -> exits 3 without downloading.
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "missing_spec_inst"\n'
        'spec = "specs/absent.qnt"\n'
        'main = "m"\ninit = "i"\nstep = "s"\nmax_steps = 1\ninvariants = ["ok"]\n',
        encoding="utf-8",
    )
    missing_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert missing_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "specs/absent.qnt" in missing_res.stderr
    assert downloader.calls == []

    # 3. Cache inside project -> exits 3 without downloading.
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "ok_inst"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\nmax_steps = 1\ninvariants = ["ok"]\n',
        encoding="utf-8",
    )
    bad_cache_rt, bad_dl, _, _ = _make_runtime(tmp_path, cache_dir=project / ".cache")
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: bad_cache_rt)
    cache_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert cache_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "inside project" in cache_res.stderr
    assert bad_dl.calls == []

    # 4. Unsupported platform -> exits 3.
    def raise_platform() -> Runtime:
        msg = "Unsupported platform: Windows/AMD64"
        raise UnsupportedPlatformError(msg)

    monkeypatch.setattr(cli_module, "_build_runtime", raise_platform)
    plat_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert plat_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "Unsupported platform" in plat_res.stderr

    # 5. JRE checksum mismatch -> exits 3.
    pins, base_payloads = _test_verify_pin_set()
    jre_url = pins.jre_for(Platform.LINUX_X86_64).url
    tampered_dl = FakeDownloader(payloads={**base_payloads, jre_url: b"corrupt-jre"})
    tampered_rt, _, _, _ = _make_runtime(tmp_path, downloader=tampered_dl)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: tampered_rt)
    sha_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert sha_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "Checksum mismatch" in sha_res.stderr

    # 6. Apalache download failure -> exits 3.
    err_dl = FakeDownloader(
        payloads=base_payloads,
        errors={pins.apalache.url: DownloadError("apalache offline")},
    )
    dl_err_rt, _, _, _ = _make_runtime(tmp_path, downloader=err_dl)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: dl_err_rt)
    dl_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert dl_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "apalache offline" in dl_res.stderr

    # 7. Interruption (KeyboardInterrupt) -> exits 3.
    def interrupt_handler(_request: ProcessRequest) -> ProcessResult:
        raise KeyboardInterrupt

    int_rt, _, _, _ = _make_runtime(
        tmp_path,
        process_runner=FakeProcessRunner(interrupt_handler),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: int_rt)
    int_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert int_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "interrupted" in int_res.stderr.lower()


def test_verify_result_model_supports_receipt_serialization(tmp_path: Path) -> None:
    """VerifyCheckResult carries stable check_id, kind, raw_status, and JSON dict serialization."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    ap_tree = tmp_path / "ap-tree"
    ap_tree.mkdir()
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="counter_safe",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=4,
        invariants=("non_negative",),
        timeout_seconds=30.0,
    )

    def handle(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    res = verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            java_bin_dir=jre_bin,
            apalache_tree=ap_tree,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=FakeProcessRunner(handle),
        port_allocator=FakePortAllocator([44_100]),
    )
    assert res.check_id == "instance:counter_safe"
    assert res.kind is VerifyCheckKind.INSTANCE
    serialized = res.to_dict()
    assert serialized == {
        "check_id": "instance:counter_safe",
        "kind": "instance",
        "instance": "counter_safe",
        "spec": "specs/counter.qnt",
        "main": "counter",
        "outcome": "held",
        "raw_status": "ok",
        "target": None,
        "invariants": ["non_negative"],
        "detail": None,
        "returncode": 0,
        "port": 44_100,
        "attempts": 1,
        "has_trace": False,
    }


def test_verify_edge_cases_thread_json_diagnostics_and_missing_jre_entrypoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover non-main-thread SIGTERM guard, non-object/empty JSON, stdio details, and JRE pin."""
    import threading  # noqa: PLC0415  Local import for worker-thread guard check.

    ran_in_thread = False

    def worker() -> None:
        nonlocal ran_in_thread
        with handle_sigterm_as_interrupt():
            ran_in_thread = True

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=5.0)
    assert ran_in_thread is True

    # Non-object JSON array and empty object on exit 1 both classify as TOOL_ERROR.
    arr_out = tmp_path / "array.json"
    arr_out.write_text("[]", encoding="utf-8")
    assert parse_quint_verify_output(0, arr_out).status is QuintVerifyStatus.TOOL_ERROR

    empty_out = tmp_path / "empty.json"
    empty_out.write_text("{}", encoding="utf-8")
    parsed_empty = parse_quint_verify_output(1, empty_out)
    assert parsed_empty.status is QuintVerifyStatus.TOOL_ERROR
    assert parsed_empty.detail == "quint verify reported a tool failure"

    # CLI formats captured stdout and stderr for tool errors.
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "noisy_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 1\ninvariants = ["ok"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def noisy_failure(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "failure"})
        return ProcessResult(returncode=1, stdout="extra stdout line\n", stderr="extra stderr\n")

    noisy_rt, _, _, _ = _make_runtime(tmp_path, process_runner=FakeProcessRunner(noisy_failure))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: noisy_rt)
    noisy_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert noisy_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "extra stdout line" in noisy_res.stderr
    assert "extra stderr" in noisy_res.stderr

    # A custom PinSet whose JRE pin lacks an entrypoint raises ArchiveError -> CLI exits 3.
    pins, payloads = _test_verify_pin_set()
    linux_jre = pins.jre_for(Platform.LINUX_X86_64)
    jre_no_entry = ArtifactPin(
        name=linux_jre.name,
        version=linux_jre.version,
        platform=linux_jre.platform,
        url=linux_jre.url,
        sha256=linux_jre.sha256,
        filename=linux_jre.filename,
        entrypoint=None,
    )
    bad_pins = PinSet.create(
        quint_version=pins.quint_version,
        quint=pins.quint,
        jre={
            Platform.LINUX_X86_64: jre_no_entry,
            Platform.DARWIN_ARM64: pins.jre_for(Platform.DARWIN_ARM64),
        },
        apalache=pins.apalache,
    )
    bad_rt = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "jre-no-entry-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        pins=bad_pins,
        port_allocator=FakePortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: bad_rt)
    bad_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert bad_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "missing its entrypoint" in bad_res.stderr
