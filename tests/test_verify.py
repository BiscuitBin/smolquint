# Copyright 2026 Steven Cutting
"""Offline tests for `smolquint verify`, Apalache lifecycle, ports, and exit codes."""

import functools
import gzip
import hashlib
import io
import json
import os
import signal
import socket
import sys
import tarfile
import time
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.async_process as async_process_module
import smolquint.cli as cli_module
import smolquint.verify as verify_module
from smolquint.async_process import AsyncManagedProcess, AsyncProcessRunner
from smolquint.command import CommandCancelledError
from smolquint.config import CONFIG_FILENAME, VerifyInstanceConfig
from smolquint.errors import DownloadError, ToolExecutionError, UnsupportedPlatformError
from smolquint.fakes import (
    FakeAsyncManagedProcess,
    FakeAsyncProcessRunner,
    FakeDownloader,
    FakePortAllocator,
    FakeProcessRunner,
)
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest, ProcessResult
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyOutcome,
    VerifyToolchain,
    parse_quint_verify_output,
    verify_instance,
)
from smolquint.workflows import Runtime

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
FAKE_QUINT_SHA256 = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]
EXPECTED_TWO_CHECKS = 2
EXPECTED_FOUR_DOWNLOADS = 4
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


def _fake_evaluator_archive() -> bytes:
    return _build_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})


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


def test_fake_archives_are_byte_identical_across_clock_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pins and payloads built in separate calls must agree even if a second ticks between them."""
    monkeypatch.setattr(time, "time", lambda: 1_000_000_000.0)
    before = _fake_evaluator_archive()
    monkeypatch.setattr(time, "time", lambda: 1_000_000_001.0)
    assert _fake_evaluator_archive() == before


def _test_verify_pin_set(
    *,
    quint_bytes: bytes = FAKE_QUINT_BYTES,
    linux_jre_bytes: bytes | None = None,
    darwin_jre_bytes: bytes | None = None,
    apalache_bytes: bytes | None = None,
) -> tuple[PinSet, dict[str, bytes]]:
    eval_bytes = _fake_evaluator_archive()
    ljre = _fake_jre_archive(Platform.LINUX_X86_64) if linux_jre_bytes is None else linux_jre_bytes
    djre = (
        _fake_jre_archive(Platform.DARWIN_ARM64) if darwin_jre_bytes is None else darwin_jre_bytes
    )
    apal = _fake_apalache_archive() if apalache_bytes is None else apalache_bytes

    quint_sha = hashlib.sha256(quint_bytes).hexdigest()
    eval_sha = hashlib.sha256(eval_bytes).hexdigest()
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
        evaluator={
            Platform.LINUX_X86_64: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/evaluator-linux.tar.gz",
                sha256=eval_sha,
                filename="evaluator-linux.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("quint_evaluator"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/evaluator-darwin.tar.gz",
                sha256=eval_sha,
                filename="evaluator-darwin.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("quint_evaluator"),),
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
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/jre-darwin.tar.gz",
                sha256=hashlib.sha256(djre).hexdigest(),
                filename="jre-darwin.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/Contents/Home/bin/java"),),
            ),
        },
        apalache=ArtifactPin(
            name="apalache",
            version="0.62.4",
            platform=None,
            url="https://example.invalid/apalache.tgz",
            sha256=hashlib.sha256(apal).hexdigest(),
            filename="apalache.tgz",
            kind=ArtifactKind.ARCHIVE,
            required_executables=(Path("apalache/bin/apalache-mc"),),
        ),
    )
    payloads = {
        pins.quint_for(Platform.LINUX_X86_64).url: quint_bytes,
        pins.quint_for(Platform.DARWIN_ARM64).url: quint_bytes,
        pins.evaluator_for(Platform.LINUX_X86_64).url: eval_bytes,
        pins.evaluator_for(Platform.DARWIN_ARM64).url: eval_bytes,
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


class _VerifyFakeRunner(FakeAsyncProcessRunner):
    """Fake async runner dispatching `start()` calls for Apalache server vs. supervised `quint`."""

    def __init__(
        self,
        quint_handler: Callable[[ProcessRequest], ProcessResult] | None = None,
        *,
        server_handler: Callable[[ProcessRequest], AsyncManagedProcess] | None = None,
    ) -> None:
        self._quint_handler = quint_handler
        self._server_handler = server_handler
        self.server_calls: list[ProcessRequest] = []
        self.quint_calls: list[ProcessRequest] = []
        super().__init__(start_handler=self._dispatch_start)

    def _dispatch_start(self, request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            self.server_calls.append(request)
            if self._server_handler is not None:
                return self._server_handler(request)
            port = int(_extract_flag(request.argv, "--port="))
            return FakeAsyncManagedProcess(owned_ports={port})
        self.quint_calls.append(request)
        if self._quint_handler is None:
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=0, stdout="", stderr="")
            )
        return FakeAsyncManagedProcess(exit_result=self._quint_handler(request))


def _make_runtime(
    tmp_path: Path,
    *,
    platform: Platform = Platform.LINUX_X86_64,
    process_runner: _VerifyFakeRunner | None = None,
    downloader: FakeDownloader | None = None,
    cache_dir: Path | None = None,
) -> tuple[Runtime, FakeDownloader, _VerifyFakeRunner, FakePortAllocator]:
    pins, payloads = _test_verify_pin_set()
    active_downloader = FakeDownloader(payloads=payloads) if downloader is None else downloader
    runner = process_runner or _VerifyFakeRunner()
    ports = FakePortAllocator(start=42_000)
    runtime = Runtime(
        platform=platform,
        cache_dir=(tmp_path / "user-cache") if cache_dir is None else cache_dir,
        downloader=active_downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=runner,
        pins=pins,
        port_allocator=ports,
    )
    return runtime, active_downloader, runner, ports


def _make_fake_apalache_mc(tmp_path: Path, script_body: str) -> tuple[Path, Path]:
    """Create a fake `apalache-mc` launcher and `QUINT_HOME` linking `apalache-dist-0.62.4`."""
    ap_tree = tmp_path / "ap-tree"
    launcher = ap_tree / "apalache" / "bin" / "apalache-mc"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(script_body, encoding="utf-8")
    launcher.chmod(0o755)
    quint_home = tmp_path / "quint-home"
    quint_home.mkdir(parents=True, exist_ok=True)
    dist_link = quint_home / "apalache-dist-0.62.4"
    if not dist_link.exists() and not dist_link.is_symlink():
        dist_link.symlink_to(ap_tree)
    return quint_home, launcher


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
                    "trace": NON_EMPTY_TRACE,
                }
            ),
            status=QuintVerifyStatus.OBSERVED,
            has_trace=True,
        ),
        _ParseCase(
            returncode=0,
            content=json.dumps({"stage": "verifying", "status": "observed", "reached": [123]}),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                }
            ),
            status=QuintVerifyStatus.VIOLATION,
            has_trace=True,
        ),
        # Finding 4: counterexample without a non-empty trace MUST classify as TOOL_ERROR.
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                }
            ),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": None,
                }
            ),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": [],
                }
            ),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": {},
                }
            ),
            status=QuintVerifyStatus.TOOL_ERROR,
        ),
        _ParseCase(
            returncode=1,
            content=json.dumps(
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "reached a deadlock",
                    "trace": NON_EMPTY_TRACE,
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


def _assert_owned_server_and_quint_invocation(
    *,
    project: Path,
    srv_call: ProcessRequest,
    quint_call: ProcessRequest,
    port: int,
) -> None:
    """Assert that Apalache server and Quint share isolated env/cwd and explicit verify flags."""
    assert srv_call.argv[0].endswith("apalache/bin/apalache-mc")
    assert srv_call.argv[1:] == ("server", f"--port={port}")
    assert srv_call.cwd is not None
    assert not srv_call.cwd.is_relative_to(project.resolve())
    assert srv_call.env is not None
    assert set(srv_call.env) == {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}
    assert srv_call.env["PATH"].split(os.pathsep)[0].endswith("jdk-21.0.13.1+2-jre/bin")

    assert quint_call.argv[1] == "verify"
    for expected_flag in (
        "--backend=apalache",
        "--apalache-version=0.62.4",
        f"--server-endpoint=127.0.0.1:{port}",
        "--main=counter",
        "--init=my_init",
        "--step=my_step",
        "--max-steps=5",
        "--invariant=inv_a,inv_b",
    ):
        assert expected_flag in quint_call.argv
    assert quint_call.argv[-1] == str((project / "specs" / "counter.qnt").resolve())
    assert quint_call.cwd == srv_call.cwd
    assert quint_call.env is not None
    assert set(quint_call.env) == {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}
    for key in ("HOME", "TMPDIR", "QUINT_HOME"):
        assert "//" not in quint_call.env[key]


def test_cli_verify_installs_tools_starts_owned_server_reuses_cache_and_isolates_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint verify` installs tools, starts pinned Apalache itself, and reuses cache."""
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
            'canary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "safe_two"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 3\n"
            'invariants = ["inv_a"]\n'
            'canary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    observed_quint_homes: list[Path] = []
    started_handles: list[FakeAsyncManagedProcess] = []

    def start_server(request: ProcessRequest) -> FakeAsyncManagedProcess:
        port = int(_extract_flag(request.argv, "--port="))
        handle = FakeAsyncManagedProcess(owned_ports={port})
        started_handles.append(handle)
        return handle

    def handle(request: ProcessRequest) -> ProcessResult:
        assert request.env is not None
        qh = Path(request.env["QUINT_HOME"])
        observed_quint_homes.append(qh)
        eval_link = qh / "rust-evaluator-v0.8.0"
        assert eval_link.is_symlink()
        assert (eval_link / "quint_evaluator").is_file()
        dist_link = qh / "apalache-dist-0.62.4"
        assert dist_link.is_symlink()
        assert (dist_link / "apalache" / "bin" / "apalache-mc").is_file()
        inv = _extract_flag(request.argv, "--invariant=")
        if inv == "canary_bad":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, downloader, proc_runner, ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(handle, server_handler=start_server),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    before_entries = sorted(p.relative_to(project) for p in project.rglob("*"))

    first = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    expected_four_checks = 4
    assert first.exit_code == VERIFY_EXIT_OK, first.output
    assert "HELD instance:safe_one" in first.stdout
    assert "HELD canary:safe_one:canary_bad" in first.stdout
    assert "HELD instance:safe_two" in first.stdout
    assert "HELD canary:safe_two:canary_bad" in first.stdout
    assert "4 held, 0 violated, 0 tool error(s)" in first.stdout
    assert first.stderr == ""
    assert len(downloader.calls) == EXPECTED_FOUR_DOWNLOADS
    assert len(proc_runner.server_calls) == expected_four_checks
    assert len(proc_runner.quint_calls) == expected_four_checks
    assert len(observed_quint_homes) == expected_four_checks
    assert len(set(observed_quint_homes)) == 1
    assert observed_quint_homes[0].is_relative_to(runtime.cache_dir.resolve())
    assert not observed_quint_homes[0].is_relative_to(project.resolve())
    assert all(h.terminated for h in started_handles)
    assert sorted(p.relative_to(project) for p in project.rglob("*")) == before_entries

    assert len(ports.allocated) == expected_four_checks
    assert len(set(ports.allocated)) == expected_four_checks
    _assert_owned_server_and_quint_invocation(
        project=project,
        srv_call=proc_runner.server_calls[0],
        quint_call=proc_runner.quint_calls[0],
        port=ports.allocated[0],
    )

    # Second run reuses all four cached tools with zero downloads.
    second = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert second.exit_code == VERIFY_EXIT_OK, second.output
    assert len(downloader.calls) == EXPECTED_FOUR_DOWNLOADS


def test_cli_verify_darwin_arm64_uses_macos_jre_bundle_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On macOS arm64, PATH starts with `<jre>/Contents/Home/bin` for both server and quint."""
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
            'canary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        if _extract_flag(request.argv, "--invariant=") == "canary_bad":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, proc_runner, _ports = _make_runtime(
        tmp_path,
        platform=Platform.DARWIN_ARM64,
        process_runner=_VerifyFakeRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_OK, res.output
    assert proc_runner.server_calls[0].env is not None
    srv_path_head = proc_runner.server_calls[0].env["PATH"].split(os.pathsep)[0]
    assert srv_path_head.endswith("jdk-21.0.13.1+2-jre/Contents/Home/bin")
    assert proc_runner.quint_calls[0].env is not None
    quint_path_head = proc_runner.quint_calls[0].env["PATH"].split(os.pathsep)[0]
    assert quint_path_head.endswith("jdk-21.0.13.1+2-jre/Contents/Home/bin")


def test_cli_verify_violation_and_deadlock_exit_1_distinct_from_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Violations (with trace) and deadlocks report VIOLATED and exit 1."""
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
            'canary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "breaks"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["inv_bad"]\n'
            'canary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "stalls"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "deadlock"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["inv_ok"]\n'
            'canary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        inv = _extract_flag(request.argv, "--invariant=")
        main = _extract_flag(request.argv, "--main=")
        if inv == "canary_bad":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        if main == "deadlock":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "reached a deadlock",
                    "trace": NON_EMPTY_TRACE,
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
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, _runner, _ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_VIOLATION
    assert "HELD instance:holds" in res.stdout
    assert "VIOLATED instance:breaks" in res.stderr
    assert "found a counterexample" in res.stderr
    assert "VIOLATED instance:stalls" in res.stderr
    assert "reached a deadlock" in res.stderr
    assert "4 held, 2 violated, 0 tool error(s)" in res.stderr


def test_cli_verify_tool_errors_exit_3_and_are_not_masked_by_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend/type/timeout/signal/launch/status/no-trace errors exit 3 even with a violation."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "viol"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_viol"\ninit = "init"\nstep = "step"\nmax_steps = 2\n'
            'invariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "no_trace"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_notrace"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "backend_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_backend"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "wrong_status"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_observed"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "timed_out"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_timeout"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "signaled"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_signal"\ninit = "init"\nstep = "step"\nmax_steps = 2\n'
            'invariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "launch_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_launch"\ninit = "init"\nstep = "step"\nmax_steps = 2\n'
            'invariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    json_reports: dict[str, tuple[int, dict[str, object]]] = {
        "m_viol": (
            1,
            {
                "stage": "verifying",
                "status": "violation",
                "message": "found a counterexample",
                "trace": NON_EMPTY_TRACE,
            },
        ),
        "m_notrace": (
            1,
            {
                "stage": "verifying",
                "status": "violation",
                "message": "found a counterexample",
            },
        ),
        "m_backend": (
            1,
            {"stage": "verifying", "status": "failure", "message": "unsupported InfSet"},
        ),
        "m_observed": (
            0,
            {"stage": "verifying", "status": "observed", "reached": ["w"]},
        ),
    }

    def handle(request: ProcessRequest) -> ProcessResult:
        if _extract_flag(request.argv, "--invariant=") == "canary_bad":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        main = _extract_flag(request.argv, "--main=")
        if main in json_reports:
            rc, payload = json_reports[main]
            _write_json_out(request, payload)
            return ProcessResult(returncode=rc, stdout="", stderr="")
        if main == "m_timeout":
            return ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True)
        if main == "m_signal":
            return ProcessResult(returncode=-signal.SIGKILL, stdout="", stderr="")
        msg = "exec format error"
        raise ToolExecutionError(msg)

    runtime, _dl, proc_runner, _ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    expected_fourteen_checks = 14
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert len(proc_runner.quint_calls) == expected_fourteen_checks
    assert "VIOLATED instance:viol" in res.stderr
    assert "TOOL_ERROR instance:no_trace" in res.stderr
    assert "trace" in res.stderr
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
    assert "7 held, 1 violated, 6 tool error(s)" in res.stderr


@pytest.mark.anyio
async def test_verify_competing_listener_triggers_port_retry_and_real_server_ownership(
    tmp_path: Path,
) -> None:
    """With a competing listener already on the chosen port, server bind fails and retries."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    server_pid_file = tmp_path / "owned-server.pid"

    # Real fake `apalache-mc` script: tries to bind 127.0.0.1:<port> without SO_REUSEADDR,
    # prints the real Apalache bind-conflict line on EADDRINUSE, or serves until terminated.
    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        (
            f"#!{sys.executable}\n"
            "import os, pathlib, socket, sys, time\n"
            "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "try:\n"
            "    sock.bind(('127.0.0.1', port))\n"
            "    sock.listen(5)\n"
            "except OSError as exc:\n"
            "    print(f'Failed to bind to address 0.0.0.0/0.0.0.0:{port}: {exc}', flush=True)\n"
            "    sys.exit(1)\n"
            f"pathlib.Path({str(server_pid_file)!r}).write_text(str(os.getpid()), "
            "encoding='utf-8')\n"
            "time.sleep(60)\n"
        ),
    )

    # Real fake `quint` script: verifies the endpoint is reachable, writes `--out` ok JSON.
    quint_bin = tmp_path / "fake-quint"
    quint_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, socket, sys\n"
        "ep = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--server-endpoint='))\n"
        "host, raw_port = ep.rsplit(':', 1)\n"
        "with socket.create_connection((host, int(raw_port)), timeout=2.0):\n"
        "    pass\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', 'status': 'ok'}), "
        "encoding='utf-8')\n",
        encoding="utf-8",
    )
    quint_bin.chmod(0o755)

    inst = VerifyInstanceConfig(
        name="retry_real",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=3,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=15.0,
    )
    toolchain = VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=apalache_mc,
        apalache_version="0.62.4",
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.05)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competing:
        competing.bind(("127.0.0.1", 0))
        competing.listen(5)
        occupied_port = competing.getsockname()[1]

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]

        result = await verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=inst,
            runner=runner,
            port_allocator=FakePortAllocator([occupied_port, free_port]),
        )

        assert result.outcome is VerifyOutcome.HELD
        assert result.raw_status is QuintVerifyStatus.OK
        assert result.attempts == EXPECTED_TWO_CHECKS
        assert result.port == free_port
        assert server_pid_file.is_file()
        owned_pid = int(server_pid_file.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(owned_pid, 0)

        # Exhausting all 3 attempts on occupied ports yields TOOL_ERROR (never VIOLATED).
        exhausted = await verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=inst,
            runner=runner,
            port_allocator=FakePortAllocator([occupied_port, occupied_port, occupied_port]),
        )
        assert exhausted.outcome is VerifyOutcome.TOOL_ERROR
        assert exhausted.raw_status is QuintVerifyStatus.TOOL_ERROR
        assert exhausted.attempts == EXPECTED_THREE_ATTEMPTS
        assert exhausted.detail is not None
        assert "3 attempt(s)" in exhausted.detail


@pytest.mark.anyio
async def test_verify_non_bind_apalache_server_crash_fails_immediately_without_retry(
    tmp_path: Path,
) -> None:
    """A non-bind Apalache server startup error fails on attempt 1 with server diagnostics."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 1\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="server_crash",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )

    def crashing_server(_request: ProcessRequest) -> FakeAsyncManagedProcess:
        return FakeAsyncManagedProcess(
            owned_ports=set(),
            exit_result=ProcessResult(returncode=1, stdout="", stderr="Error: corrupt jar"),
        )

    runner = _VerifyFakeRunner(server_handler=crashing_server)
    res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([44_201, 44_202]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.attempts == 1
    assert len(runner.server_calls) == 1
    assert len(runner.quint_calls) == 0
    assert "corrupt jar" in res.stderr


@pytest.mark.anyio
async def test_verify_single_monotonic_deadline_shared_across_port_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Port retries share one monotonic deadline: remaining time shrinks and retries stop."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="deadline_test",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )
    toolchain = VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=apalache_mc,
        apalache_version="0.62.4",
    )

    # Case 1: Attempt 1 bind conflict takes 4.0s -> Attempt 2 passes remaining 5.0s to quint.
    now = [100.0]
    monkeypatch.setattr(verify_module, "_current_time", lambda: now[0])

    attempt_idx = [0]

    def start_bind_then_ok(request: ProcessRequest) -> FakeAsyncManagedProcess:
        attempt_idx[0] += 1
        port = int(_extract_flag(request.argv, "--port="))
        if attempt_idx[0] == 1:
            now[0] += 4.0
            return FakeAsyncManagedProcess(
                owned_ports=set(),
                exit_result=ProcessResult(
                    returncode=1,
                    stdout="Failed to bind: Address already in use\n",
                    stderr="",
                ),
            )
        now[0] += 1.0
        return FakeAsyncManagedProcess(owned_ports={port})

    def ok_quint(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runner = _VerifyFakeRunner(ok_quint, server_handler=start_bind_then_ok)
    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([45_001, 45_002]),
    )
    assert res.outcome is VerifyOutcome.HELD
    assert res.attempts == EXPECTED_TWO_CHECKS
    assert len(runner.quint_calls) == 1
    expected_remaining = 5.0
    assert runner.quint_calls[0].timeout_seconds == pytest.approx(expected_remaining)

    # Case 2: Attempt 1 bind conflict consumes full 10.0s budget -> stops retrying immediately.
    now[0] = 200.0

    def start_slow_bind_conflict(_request: ProcessRequest) -> FakeAsyncManagedProcess:
        now[0] += 11.0
        return FakeAsyncManagedProcess(
            owned_ports=set(),
            exit_result=ProcessResult(
                returncode=1,
                stdout="Failed to bind: Address already in use\n",
                stderr="",
            ),
        )

    expired_runner = _VerifyFakeRunner(ok_quint, server_handler=start_slow_bind_conflict)
    expired_res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=expired_runner,
        port_allocator=FakePortAllocator([45_011, 45_012, 45_013]),
    )
    assert expired_res.outcome is VerifyOutcome.TOOL_ERROR
    assert expired_res.attempts == 1
    assert len(expired_runner.server_calls) == 1
    assert expired_res.detail is not None
    assert "timed out" in expired_res.detail


@pytest.mark.anyio
async def test_verify_hung_server_is_terminated_when_deadline_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that hangs without binding stops at the deadline and caps probe timeouts."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="hung_server",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )
    now = [300.0]
    monkeypatch.setattr(verify_module, "_current_time", lambda: now[0])
    monkeypatch.setattr(verify_module, "_SERVER_POLL_INTERVAL_SECONDS", 0.001)
    hung_handles: list[FakeAsyncManagedProcess] = []
    probe_timeouts: list[float | None] = []

    class _AdvancingNeverReadyServer(FakeAsyncManagedProcess):
        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port
            probe_timeouts.append(timeout_seconds)
            now[0] += 6.0
            return False

    def start_hung(_request: ProcessRequest) -> FakeAsyncManagedProcess:
        handle = _AdvancingNeverReadyServer(owned_ports=set())
        hung_handles.append(handle)
        return handle

    hung_runner = _VerifyFakeRunner(server_handler=start_hung)
    hung_res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=hung_runner,
        port_allocator=FakePortAllocator([45_021, 45_022]),
    )
    assert hung_res.outcome is VerifyOutcome.TOOL_ERROR
    assert hung_res.attempts == 1
    assert len(hung_handles) == 1
    assert hung_handles[0].terminated is True
    assert hung_res.detail is not None
    assert "timed out" in hung_res.detail
    assert probe_timeouts == [pytest.approx(10.0), pytest.approx(4.0)]


@pytest.mark.anyio
async def test_verify_stops_descendant_apalache_server_on_failure_and_sigterm(
    tmp_path: Path,
) -> None:
    """Real AsyncProcessRunner kills Apalache server and Quint descendants on failure & SIGTERM."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    server_pid_file = tmp_path / "apalache-server.pid"
    quint_desc_pid_file = tmp_path / "quint-desc.pid"

    # Fake Apalache server: binds port and ignores SIGTERM so SIGKILL escalation is exercised.
    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        (
            f"#!{sys.executable}\n"
            "import os, pathlib, signal, socket, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.bind(('127.0.0.1', port))\n"
            "sock.listen(5)\n"
            f"pathlib.Path({str(server_pid_file)!r}).write_text(str(os.getpid()), "
            "encoding='utf-8')\n"
            "time.sleep(60)\n"
        ),
    )

    fail_script = tmp_path / "fake-quint-fail"
    fail_script.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, signal, subprocess, sys\n"
        "desc = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(60)'\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', desc], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(quint_desc_pid_file)!r}).write_text(str(child.pid), "
        "encoding='utf-8')\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', 'status': 'violation', "
        "'message': 'found a counterexample', 'trace': [{'id': 0}]}), encoding='utf-8')\n"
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
        canary="canary_bad",
        timeout_seconds=10.0,
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.05)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as p1:
        p1.bind(("127.0.0.1", 0))
        port1 = p1.getsockname()[1]

    result = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=fail_script,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([port1]),
    )
    assert result.outcome is VerifyOutcome.VIOLATED
    for pid_path in (server_pid_file, quint_desc_pid_file):
        assert pid_path.is_file()
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    # SIGTERM delivered while quint is running stops BOTH quint descendant AND Apalache server.
    server_pid_file.unlink()
    quint_desc_pid_file.unlink()
    parent_pid = os.getpid()
    sigterm_script = tmp_path / "fake-quint-sigterm"
    sigterm_script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(quint_desc_pid_file)!r}).write_text(str(child.pid), "
        "encoding='utf-8')\n"
        f"os.kill({parent_pid}, signal.SIGTERM)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    sigterm_script.chmod(0o755)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as p2:
        p2.bind(("127.0.0.1", 0))
        port2 = p2.getsockname()[1]

    with pytest.raises(CommandCancelledError, match="SIGTERM"):
        await cli_module.run_command_async(
            lambda ctx: verify_instance(
                toolchain=VerifyToolchain(
                    quint_binary=sigterm_script,
                    quint_home=quint_home,
                    java_bin_dir=jre_bin,
                    apalache_mc=apalache_mc,
                    apalache_version="0.62.4",
                ),
                project_root=project,
                instance=inst,
                runner=runner,
                port_allocator=FakePortAllocator([port2]),
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    for pid_path in (server_pid_file, quint_desc_pid_file):
        assert pid_path.is_file()
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_cli_verify_cancellation_during_tool_preparation_exits_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM delivered during tool download is caught by whole-command handler and exits 3."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "ok_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 1\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    pins, payloads = _test_verify_pin_set()

    class _SigtermDownloader:
        async def download(self, url: str, destination: Path) -> None:
            destination.write_bytes(payloads[url])  # noqa: ASYNC240  Small test payload.
            os.kill(os.getpid(), signal.SIGTERM)
            await anyio.sleep(0)  # noqa: ASYNC115  Yield for signal watcher delivery.

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache",
        downloader=_SigtermDownloader(),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(),
        pins=pins,
        port_allocator=FakePortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "interrupted" in res.stderr.lower()


def test_cli_verify_port_allocation_and_tempdir_oserrors_are_per_instance_tool_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Port allocation and temp-workspace OSErrors become per-instance TOOL_ERROR results."""
    import tempfile as _tempfile  # noqa: PLC0415  Local alias for TemporaryDirectory monkeypatch.

    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "port_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\nmax_steps = 1\n'
            'invariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "tempdir_err"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\nmax_steps = 1\n'
            'invariants = ["ok"]\ncanary = "canary_bad"\n'
            "\n"
            "[[verify.instances]]\n"
            'name = "still_runs_ok"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\nmax_steps = 1\n'
            'invariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    class _FlakyPortAllocator:
        def __init__(self) -> None:
            self.calls = 0

        def allocate(self) -> int:
            self.calls += 1
            if self.calls == 1:
                msg = "ephemeral ports exhausted"
                raise OSError(msg)
            return 46_000 + self.calls

    real_tempdir = _tempfile.TemporaryDirectory
    tempdir_calls = [0]

    def flaky_tempdir(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | os.PathLike[str] | None = None,  # noqa: A002  Matches TemporaryDirectory.
        *,
        ignore_cleanup_errors: bool = False,
    ) -> _tempfile.TemporaryDirectory[str]:
        if prefix is not None and prefix.startswith("smolquint-verify-"):
            tempdir_calls[0] += 1
            if tempdir_calls[0] == EXPECTED_TWO_CHECKS:
                msg = "no space left on device"
                raise OSError(msg)
        return real_tempdir(
            suffix=suffix,
            prefix=prefix,
            dir=dir,
            ignore_cleanup_errors=ignore_cleanup_errors,
        )

    monkeypatch.setattr(_tempfile, "TemporaryDirectory", flaky_tempdir)

    def ok_quint(request: ProcessRequest) -> ProcessResult:
        if _extract_flag(request.argv, "--invariant=") == "canary_bad":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    pins, payloads = _test_verify_pin_set()
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=_VerifyFakeRunner(ok_quint),
        pins=pins,
        port_allocator=_FlakyPortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "TOOL_ERROR instance:port_err" in res.stderr
    assert "port allocation" in res.stderr
    assert "ephemeral ports exhausted" in res.stderr
    assert "TOOL_ERROR instance:tempdir_err" in res.stderr
    assert "temporary workspace" in res.stderr
    assert "no space left on device" in res.stderr
    assert "HELD instance:still_runs_ok" in res.stdout
    assert "4 held, 0 violated, 2 tool error(s)" in res.stderr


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
    assert proc_runner.quint_calls == []

    # 2. Missing spec file -> exits 3 without downloading.
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "missing_spec_inst"\n'
        'spec = "specs/absent.qnt"\n'
        'main = "m"\ninit = "i"\nstep = "s"\nmax_steps = 1\n'
        'invariants = ["ok"]\ncanary = "canary_bad"\n',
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
        'main = "counter"\ninit = "init"\nstep = "step"\nmax_steps = 1\n'
        'invariants = ["ok"]\ncanary = "canary_bad"\n',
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
        process_runner=_VerifyFakeRunner(interrupt_handler),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: int_rt)
    int_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert int_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "interrupted" in int_res.stderr.lower()


@pytest.mark.anyio
async def test_verify_result_model_supports_receipt_serialization(tmp_path: Path) -> None:
    """VerifyCheckResult carries stable check_id, kind, raw_status, and JSON dict serialization."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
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
        canary="canary_bad",
        timeout_seconds=30.0,
    )

    def handle(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=_VerifyFakeRunner(handle),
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
        "witness_reached": None,
    }


def test_verify_edge_cases_json_diagnostics_and_missing_required_executables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover malformed JSON, captured stdio formatting, and missing pin required executables."""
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
            'max_steps = 1\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    def noisy_failure(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "failure"})
        return ProcessResult(returncode=1, stdout="extra stdout line\n", stderr="extra stderr\n")

    noisy_rt, _, _, _ = _make_runtime(tmp_path, process_runner=_VerifyFakeRunner(noisy_failure))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: noisy_rt)
    noisy_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert noisy_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "extra stdout line" in noisy_res.stderr
    assert "extra stderr" in noisy_res.stderr

    # A custom PinSet whose JRE or Apalache pin lacks required_executables -> CLI exits 3.
    pins, payloads = _test_verify_pin_set()
    linux_jre = pins.jre_for(Platform.LINUX_X86_64)
    jre_no_exec = ArtifactPin(
        name=linux_jre.name,
        version=linux_jre.version,
        platform=linux_jre.platform,
        url=linux_jre.url,
        sha256=linux_jre.sha256,
        filename=linux_jre.filename,
        kind=ArtifactKind.ARCHIVE,
        required_executables=(),
    )
    bad_jre_pins = PinSet.create(
        quint_version=pins.quint_version,
        quint=pins.quint,
        jre={
            Platform.LINUX_X86_64: jre_no_exec,
            Platform.DARWIN_ARM64: pins.jre_for(Platform.DARWIN_ARM64),
        },
        apalache=pins.apalache,
    )
    bad_jre_rt = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "jre-no-exec-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(),
        pins=bad_jre_pins,
        port_allocator=FakePortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: bad_jre_rt)
    bad_jre_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert bad_jre_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "missing its required executable" in bad_jre_res.stderr

    apalache_no_exec = ArtifactPin(
        name=pins.apalache.name,
        version=pins.apalache.version,
        platform=pins.apalache.platform,
        url=pins.apalache.url,
        sha256=pins.apalache.sha256,
        filename=pins.apalache.filename,
        kind=ArtifactKind.ARCHIVE,
        required_executables=(),
    )
    bad_ap_pins = PinSet.create(
        quint_version=pins.quint_version,
        quint=pins.quint,
        jre=pins.jre,
        apalache=apalache_no_exec,
    )
    bad_ap_rt = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "ap-no-exec-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(),
        pins=bad_ap_pins,
        port_allocator=FakePortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: bad_ap_rt)
    bad_ap_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert bad_ap_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "missing its required executable" in bad_ap_res.stderr


@pytest.mark.anyio
async def test_verify_sighup_stops_both_apalache_and_quint_process_groups(
    tmp_path: Path,
) -> None:
    """SIGHUP during verify tears down BOTH Apalache and Quint process groups on both backends."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "hup_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    server_pid_file = tmp_path / "hup-server.pid"
    quint_desc_pid_file = tmp_path / "hup-quint-desc.pid"

    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        (
            f"#!{sys.executable}\n"
            "import os, pathlib, signal, socket, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.bind(('127.0.0.1', port))\n"
            "sock.listen(5)\n"
            f"pathlib.Path({str(server_pid_file)!r}).write_text(str(os.getpid()), "
            "encoding='utf-8')\n"
            "time.sleep(60)\n"
        ),
    )
    parent_pid = os.getpid()
    sighup_quint = tmp_path / "fake-quint-sighup"
    sighup_quint.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, signal, subprocess, sys, time\n"
        "desc = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(60)'\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', desc], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(quint_desc_pid_file)!r}).write_text(str(child.pid), "
        "encoding='utf-8')\n"
        f"os.kill({parent_pid}, signal.SIGHUP)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    sighup_quint.chmod(0o755)

    inst = VerifyInstanceConfig(
        name="hup_inst",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=15.0,
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.05)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with pytest.raises(CommandCancelledError, match="SIGHUP"):
        await cli_module.run_command_async(
            lambda ctx: verify_instance(
                toolchain=VerifyToolchain(
                    quint_binary=sighup_quint,
                    quint_home=quint_home,
                    java_bin_dir=jre_bin,
                    apalache_mc=apalache_mc,
                    apalache_version="0.62.4",
                ),
                project_root=project,
                instance=inst,
                runner=runner,
                port_allocator=FakePortAllocator([port]),
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    for pid_path in (server_pid_file, quint_desc_pid_file):
        assert pid_path.is_file()
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_cli_verify_sighup_during_download_exits_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGHUP delivered during CLI tool download exits 3 cleanly."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "hup_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)
    pins, payloads = _test_verify_pin_set()

    class _SighupDownloader:
        async def download(self, url: str, destination: Path) -> None:
            destination.write_bytes(payloads[url])  # noqa: ASYNC240  Small test payload.
            os.kill(os.getpid(), signal.SIGHUP)
            await anyio.sleep(0)  # noqa: ASYNC115  Yield for signal watcher delivery.

    hup_rt = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "hup-cli-cache",
        downloader=_SighupDownloader(),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(),
        pins=pins,
        port_allocator=FakePortAllocator(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: hup_rt)
    cli_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert cli_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "interrupted" in cli_res.stderr.lower()


@pytest.mark.anyio
async def test_verify_stops_quint_and_classifies_tool_error_when_owned_server_exits(
    tmp_path: Path,
) -> None:
    """If the owned Apalache server dies mid-run, Quint is stopped promptly and result is error."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_started = tmp_path / "quint-started.flag"
    quint_desc_pid = tmp_path / "quint-desc.pid"

    # Server binds port, waits until Quint has started, then crashes with exit code 1.
    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        (
            f"#!{sys.executable}\n"
            "import pathlib, socket, sys, time\n"
            "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.bind(('127.0.0.1', port))\n"
            "sock.listen(5)\n"
            f"flag = pathlib.Path({str(quint_started)!r})\n"
            "deadline = time.monotonic() + 10.0\n"
            "while not flag.is_file() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "sys.stderr.write('Fatal Apalache JVM crash\\n')\n"
            "sys.stderr.flush()\n"
            "sock.close()\n"
            "sys.exit(1)\n"
        ),
    )

    # Quint spawns a stubborn descendant, signals it started, then hangs for 60s.
    hanging_quint = tmp_path / "fake-quint-hang"
    hanging_quint.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, signal, subprocess, sys, time\n"
        "desc = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(60)'\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', desc], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(quint_desc_pid)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        f"pathlib.Path({str(quint_started)!r}).write_text('started', encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    hanging_quint.chmod(0o755)

    inst = VerifyInstanceConfig(
        name="server_dies_mid_run",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=15.0,
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    started_at = anyio.current_time()
    result = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=hanging_quint,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([port]),
    )
    elapsed = anyio.current_time() - started_at

    max_prompt_stop_seconds = 5.0
    assert elapsed < max_prompt_stop_seconds
    assert result.outcome is VerifyOutcome.TOOL_ERROR
    assert result.raw_status is QuintVerifyStatus.TOOL_ERROR
    assert result.detail is not None
    assert "Apalache server exited" in result.detail
    assert "Fatal Apalache JVM crash" in result.stderr
    assert quint_desc_pid.is_file()
    desc_pid = int(quint_desc_pid.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid, 0)


@pytest.mark.anyio
async def test_verify_rejects_ok_result_after_server_dies_and_foreign_listener_takes_port(
    tmp_path: Path,
) -> None:
    """Reject status=ok if owned server dies and a foreign listener takes the port."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_started = tmp_path / "quint-started.flag"
    server_exited = tmp_path / "server-exited.flag"

    # Server binds port, waits for Quint to start, closes port, marks exited, and exits 0.
    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        (
            f"#!{sys.executable}\n"
            "import pathlib, socket, sys, time\n"
            "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "sock.bind(('127.0.0.1', port))\n"
            "sock.listen(5)\n"
            f"flag = pathlib.Path({str(quint_started)!r})\n"
            "deadline = time.monotonic() + 10.0\n"
            "while not flag.is_file() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "sock.close()\n"
            f"pathlib.Path({str(server_exited)!r}).write_text('gone', encoding='utf-8')\n"
            "sys.exit(0)\n"
        ),
    )

    # Quint signals start, waits for server to exit, binds a foreign socket on the port,
    # writes a clean `status=ok` report, and exits 0.
    spoof_quint = tmp_path / "fake-quint-spoof"
    spoof_quint.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, socket, sys, time\n"
        "ep = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--server-endpoint='))\n"
        "port = int(ep.rsplit(':', 1)[1])\n"
        f"pathlib.Path({str(quint_started)!r}).write_text('started', encoding='utf-8')\n"
        f"gone = pathlib.Path({str(server_exited)!r})\n"
        "deadline = time.monotonic() + 10.0\n"
        "while not gone.is_file() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "foreign = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "foreign.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "foreign.bind(('127.0.0.1', port))\n"
        "foreign.listen(5)\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', 'status': 'ok'}), "
        "encoding='utf-8')\n"
        "foreign.close()\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    spoof_quint.chmod(0o755)

    inst = VerifyInstanceConfig(
        name="foreign_takeover",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    result = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=spoof_quint,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([port]),
    )
    assert result.outcome is VerifyOutcome.TOOL_ERROR
    assert result.raw_status is QuintVerifyStatus.TOOL_ERROR
    assert result.detail is not None
    assert "Apalache server" in result.detail


def test_cli_verify_cache_permission_error_exits_3_not_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache filesystem permission errors (e.g. QUINT_HOME link) exit 3 in verify, 1 in check."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "ok_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 1\ninvariants = ["ok"]\ncanary = "canary_bad"\n'
        ),
    )
    monkeypatch.chdir(project)

    cache_dir = tmp_path / "perm-cache"
    runtime, _dl, _runner, _ports = _make_runtime(tmp_path, cache_dir=cache_dir)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    # Pre-create QUINT_HOME directory as read-only so link_into_quint_home hits PermissionError.
    from smolquint.cache import ToolCache  # noqa: PLC0415  Direct cache path lookup for test setup.

    qh = ToolCache(cache_dir=cache_dir, downloader=FakeDownloader()).quint_home_dir(project)
    qh.mkdir(parents=True)
    qh.chmod(0o555)
    try:
        verify_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
        assert verify_res.exit_code == VERIFY_EXIT_TOOL_ERROR
        assert "Error:" in verify_res.stderr
        assert "QUINT_HOME" in verify_res.stderr
        assert verify_res.exception is None or isinstance(verify_res.exception, SystemExit)

        check_res = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")
        assert check_res.exit_code == 1
        assert "Error:" in check_res.stderr
    finally:
        qh.chmod(0o755)


@pytest.mark.anyio
async def test_cli_verify_emfile_on_capture_file_is_per_instance_tool_error_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EMFILE opening server capture files produces per-instance TOOL_ERROR and keeps going."""
    import errno  # noqa: PLC0415  Local import for EMFILE simulation.
    import tempfile as _tempfile  # noqa: PLC0415  Local alias for TemporaryFile monkeypatch.

    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        (
            f"#!{sys.executable}\n"
            "import socket, sys, time\n"
            "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.bind(('127.0.0.1', port))\n"
            "sock.listen(5)\n"
            "time.sleep(60)\n"
        ),
    )
    quint_bin = tmp_path / "fake-quint-ok"
    quint_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', 'status': 'ok'}), "
        "encoding='utf-8')\n",
        encoding="utf-8",
    )
    quint_bin.chmod(0o755)
    toolchain = VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=apalache_mc,
        apalache_version="0.62.4",
    )

    real_temp_file = _tempfile.TemporaryFile
    calls = [0]
    first_opened: list[object] = []

    def emfile_on_second(*, mode: str = "w+b") -> object:
        calls[0] += 1
        if calls[0] == 1:
            fh = real_temp_file(mode=mode)
            first_opened.append(fh)
            return fh
        if calls[0] == EXPECTED_TWO_CHECKS:
            raise OSError(errno.EMFILE, "Too many open files")
        return real_temp_file(mode=mode)

    monkeypatch.setattr(_tempfile, "TemporaryFile", emfile_on_second)

    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    inst1 = VerifyInstanceConfig(
        name="hits_emfile",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=1,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )
    inst2 = VerifyInstanceConfig(
        name="runs_after_emfile",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=1,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )

    res1 = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst1,
        runner=runner,
        port_allocator=FakePortAllocator([port]),
    )
    res2 = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst2,
        runner=runner,
        port_allocator=FakePortAllocator([port]),
    )

    assert res1.outcome is VerifyOutcome.TOOL_ERROR
    assert res1.detail is not None
    assert "Too many open files" in res1.detail
    assert len(first_opened) == 1
    assert getattr(first_opened[0], "closed", False) is True
    assert res2.outcome is VerifyOutcome.HELD


@pytest.mark.anyio
async def test_verify_lsof_launch_failure_reports_tool_error_immediately(
    tmp_path: Path,
) -> None:
    """If `/usr/sbin/lsof` cannot be launched on macOS, verify fails immediately as TOOL_ERROR."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(
        tmp_path,
        f"#!{sys.executable}\nimport time\ntime.sleep(60)\n",
    )
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)

    missing_lsof = str(tmp_path / "missing-lsof")
    inst = VerifyInstanceConfig(
        name="lsof_missing",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=1,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=30.0,
    )
    runner = AsyncProcessRunner(
        terminate_grace_seconds=0.15,
        port_checker=functools.partial(
            async_process_module.owns_tcp_port,
            proc_root=tmp_path / "no-proc",
            lsof_bin=missing_lsof,
        ),
    )
    started_at = anyio.current_time()
    res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator([44_991]),
    )
    elapsed = anyio.current_time() - started_at

    max_prompt_fail_seconds = 5.0
    assert elapsed < max_prompt_fail_seconds
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert missing_lsof in res.detail


def test_cli_init_then_verify_works_out_of_the_box(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh `smolquint init` followed immediately by `smolquint verify` verifies cleanly."""
    project = tmp_path / "fresh-project"
    project.mkdir()
    monkeypatch.chdir(project)

    init_res = _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint")
    assert init_res.exit_code == 0, init_res.output

    def handle(request: ProcessRequest) -> ProcessResult:
        if any(a.startswith("--observation=") for a in request.argv):
            obs = _extract_flag(request.argv, "--observation=")
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": [obs]},
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        if _extract_flag(request.argv, "--invariant=") == "canary_counter_moves":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, _runner, _ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    verify_res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert verify_res.exit_code == VERIFY_EXIT_OK, verify_res.output
    assert "HELD instance:counter_non_negative" in verify_res.stdout
    assert "HELD canary:counter_non_negative:canary_counter_moves" in verify_res.stdout
    assert "HELD witness:counter_non_negative:reached_three" in verify_res.stdout
    assert "3 held, 0 violated, 0 tool error(s)" in verify_res.stdout


@pytest.mark.anyio
async def test_verify_stops_quint_when_live_server_loses_port_ownership_mid_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a live owned server releases its listener port mid-run, Quint stops with TOOL_ERROR."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="lost_port_mid_run",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )
    monkeypatch.setattr(verify_module, "_OWNERSHIP_RECHECK_INTERVAL_SECONDS", 0.01)

    class _DroppingPortServer(FakeAsyncManagedProcess):
        def __init__(self, port: int) -> None:
            super().__init__(owned_ports={port})
            self._checks = 0

        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port, timeout_seconds
            self._checks += 1
            return self._checks == 1

    quint_handles: list[FakeAsyncManagedProcess] = []

    def dispatch(request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(_extract_flag(request.argv, "--port="))
            return _DroppingPortServer(port)
        handle = FakeAsyncManagedProcess()
        quint_handles.append(handle)
        return handle

    res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=dispatch),
        port_allocator=FakePortAllocator([46_111]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "lost ownership of port 46111" in res.detail
    assert len(quint_handles) == 1
    assert quint_handles[0].terminated is True


@pytest.mark.anyio
async def test_verify_supervised_quint_stops_and_times_out_when_deadline_expires(
    tmp_path: Path,
) -> None:
    """When the shared deadline expires while Quint runs, Quint is stopped and marked timed out."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="quint_deadline",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=0.04,
    )

    quint_handles: list[FakeAsyncManagedProcess] = []

    def dispatch(request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(_extract_flag(request.argv, "--port="))
            return FakeAsyncManagedProcess(owned_ports={port})
        handle = FakeAsyncManagedProcess()
        quint_handles.append(handle)
        return handle

    res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=dispatch),
        port_allocator=FakePortAllocator([46_112]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "quint verify timed out" in res.detail
    assert len(quint_handles) == 1
    assert quint_handles[0].terminated is True


@pytest.mark.anyio
async def test_verify_workspace_subdir_oserror_becomes_per_instance_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OSError creating scratch `home`/`tmp`/`cwd` becomes a per-instance TOOL_ERROR."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="subdir_err",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=1,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=10.0,
    )

    real_mkdir = Path.mkdir

    def fail_home_mkdir(
        self: Path,
        mode: int = 0o777,
        *,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if self.name == "home" and self.parent.name.startswith("smolquint-verify-"):
            msg = "read-only scratch fs"
            raise OSError(msg)
        real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", fail_home_mkdir)
    res = await verify_instance(
        toolchain=VerifyToolchain(
            quint_binary=quint_bin,
            quint_home=quint_home,
            java_bin_dir=jre_bin,
            apalache_mc=apalache_mc,
            apalache_version="0.62.4",
        ),
        project_root=project,
        instance=inst,
        runner=_VerifyFakeRunner(),
        port_allocator=FakePortAllocator([46_200]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "temporary workspace setup failed" in res.detail
    assert "read-only scratch fs" in res.detail


@pytest.mark.anyio
async def test_verify_readiness_deadline_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover deadline expiry before first readiness poll and immediately after readiness."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="ready_edge",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=1,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=5.0,
    )
    toolchain = VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=apalache_mc,
        apalache_version="0.62.4",
    )

    # Case 1: Server spawn consumes the full deadline -> first poll sees remaining <= 0, alive.
    now = [1000.0]
    monkeypatch.setattr(verify_module, "_current_time", lambda: now[0])

    def slow_start(_request: ProcessRequest) -> FakeAsyncManagedProcess:
        now[0] += 6.0
        return FakeAsyncManagedProcess(owned_ports=set())

    res1 = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=_VerifyFakeRunner(server_handler=slow_start),
        port_allocator=FakePortAllocator([46_201]),
    )
    assert res1.outcome is VerifyOutcome.TOOL_ERROR
    assert res1.detail is not None
    assert "Apalache server timed out" in res1.detail

    # Case 2: Readiness probe returns True just as deadline expires -> times out before Quint.
    now[0] = 2000.0

    class _JustInTimeReadyServer(FakeAsyncManagedProcess):
        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port, timeout_seconds
            now[0] += 6.0
            return True

    def ready_at_expiry(request: ProcessRequest) -> FakeAsyncManagedProcess:
        port = int(_extract_flag(request.argv, "--port="))
        return _JustInTimeReadyServer(owned_ports={port})

    res2 = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=_VerifyFakeRunner(server_handler=ready_at_expiry),
        port_allocator=FakePortAllocator([46_202]),
    )
    assert res2.outcome is VerifyOutcome.TOOL_ERROR
    assert res2.detail is not None
    assert "Apalache server timed out" in res2.detail


def _make_edge_toolchain(tmp_path: Path) -> tuple[Path, VerifyToolchain, VerifyInstanceConfig]:
    """Create a minimal project, fake toolchain, and single instance for supervision edge tests."""
    project = _make_project(tmp_path, "")
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    quint_home, apalache_mc = _make_fake_apalache_mc(tmp_path, "#!/bin/sh\nexit 0\n")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    inst = VerifyInstanceConfig(
        name="sup_edge",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=1,
        invariants=("ok",),
        canary="canary_bad",
        timeout_seconds=5.0,
    )
    toolchain = VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=apalache_mc,
        apalache_version="0.62.4",
    )
    return project, toolchain, inst


@pytest.mark.anyio
async def test_verify_supervision_detects_server_exit_during_quint_completion(
    tmp_path: Path,
) -> None:
    """Server exit observed right after Quint exits is reported as a server crash."""
    project, toolchain, inst = _make_edge_toolchain(tmp_path)

    class _DieOnQuintTerminate(FakeAsyncManagedProcess):
        def __init__(self, server_ref: list[FakeAsyncManagedProcess]) -> None:
            super().__init__(exit_result=ProcessResult(returncode=0, stdout="", stderr=""))
            self._server_ref = server_ref

        async def terminate(self) -> ProcessResult:
            self._server_ref[0].finish(
                ProcessResult(returncode=1, stdout="", stderr="late server exit")
            )
            return await super().terminate()

    srv_ref: list[FakeAsyncManagedProcess] = []

    def dispatch(request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            srv = FakeAsyncManagedProcess(
                owned_ports={int(_extract_flag(request.argv, "--port="))}
            )
            srv_ref[:] = [srv]
            return srv
        return _DieOnQuintTerminate(srv_ref)

    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=dispatch),
        port_allocator=FakePortAllocator([46_210]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "Apalache server exited 1 during verification" in res.detail


@pytest.mark.anyio
async def test_verify_supervision_deadline_expiry_during_quint_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deadline expiry observed while collecting a completed Quint process reports timeout."""
    project, toolchain, inst = _make_edge_toolchain(tmp_path)
    now = [4000.0]
    monkeypatch.setattr(verify_module, "_current_time", lambda: now[0])

    class _ExpireOnTerminateQuint(FakeAsyncManagedProcess):
        async def terminate(self) -> ProcessResult:
            now[0] += 6.0
            return await super().terminate()

    def dispatch(request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            return FakeAsyncManagedProcess(
                owned_ports={int(_extract_flag(request.argv, "--port="))}
            )
        return _ExpireOnTerminateQuint(
            exit_result=ProcessResult(returncode=0, stdout="", stderr="")
        )

    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=dispatch),
        port_allocator=FakePortAllocator([46_211]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "quint verify timed out" in res.detail


@pytest.mark.anyio
async def test_verify_supervision_server_exit_discovered_by_final_port_probe(
    tmp_path: Path,
) -> None:
    """If the final ownership probe fails because the server died, report the server exit."""
    project, toolchain, inst = _make_edge_toolchain(tmp_path)

    class _DieDuringFinalProbeServer(FakeAsyncManagedProcess):
        def __init__(self, port: int) -> None:
            super().__init__(owned_ports={port})
            self._probes = 0

        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port, timeout_seconds
            self._probes += 1
            if self._probes == 1:
                return True
            self.finish(ProcessResult(returncode=137, stdout="", stderr="oom"))
            return False

    def dispatch(request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            return _DieDuringFinalProbeServer(int(_extract_flag(request.argv, "--port=")))
        return FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr="")
        )

    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=dispatch),
        port_allocator=FakePortAllocator([46_212]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "Apalache server exited 137 during verification" in res.detail


@pytest.mark.anyio
async def test_verify_supervision_periodic_recheck_advances_past_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Periodic ownership recheck that succeeds while exhausting the deadline still times out."""
    project, toolchain, inst = _make_edge_toolchain(tmp_path)
    now = [6000.0]
    monkeypatch.setattr(verify_module, "_current_time", lambda: now[0])
    monkeypatch.setattr(verify_module, "_OWNERSHIP_RECHECK_INTERVAL_SECONDS", 0.01)

    class _SlowPeriodicProbeServer(FakeAsyncManagedProcess):
        def __init__(self, port: int) -> None:
            super().__init__(owned_ports={port})
            self._probes = 0

        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port, timeout_seconds
            self._probes += 1
            if self._probes > 1:
                now[0] += 6.0
            return True

    def dispatch(request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            return _SlowPeriodicProbeServer(int(_extract_flag(request.argv, "--port=")))
        return FakeAsyncManagedProcess()

    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=dispatch),
        port_allocator=FakePortAllocator([46_213]),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "quint verify timed out" in res.detail
