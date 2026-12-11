# Copyright 2026 Steven Cutting
"""Offline tests for canary and witness verification checks (ticket 08, decision 0021)."""

import gzip
import hashlib
import io
import json
import os
import signal
import socket
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.verify as verify_module
from smolquint.async_process import AsyncManagedProcess, AsyncProcessRunner
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME, VerifyInstanceConfig
from smolquint.errors import ToolExecutionError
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
    ParsedQuintVerify,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyOutcome,
    VerifyToolchain,
    WitnessTarget,
    canary_check_id,
    classify_canary_outcome,
    classify_witness_outcome,
    parse_quint_verify_output,
    verify_canary,
    verify_instance_checks,
    verify_witness,
    witness_check_id,
)
from smolquint.workflows import Runtime

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]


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


def _extract_flag(argv: tuple[str, ...], prefix: str) -> str:
    for arg in argv:
        if arg.startswith(prefix):
            return arg.removeprefix(prefix)
    msg = f"flag {prefix!r} not found in {argv!r}"
    raise AssertionError(msg)


def _has_flag_prefix(argv: tuple[str, ...], prefix: str) -> bool:
    return any(arg.startswith(prefix) for arg in argv)


def _write_json_out(request: ProcessRequest, payload: dict[str, object]) -> None:
    out_path = Path(_extract_flag(request.argv, "--out="))
    out_path.write_text(json.dumps(payload), encoding="utf-8")


class _VerifyFakeRunner(FakeAsyncProcessRunner):
    """Fake async runner dispatching `start()` calls for Apalache server vs. supervised `quint`."""

    def __init__(
        self,
        quint_handler: Callable[[ProcessRequest], ProcessResult],
        *,
        server_handler: Callable[[ProcessRequest], AsyncManagedProcess] | None = None,
    ) -> None:
        self._quint_handler = quint_handler
        self._server_handler = server_handler
        self.server_calls: list[ProcessRequest] = []
        self.quint_calls: list[ProcessRequest] = []
        self.server_handles: list[FakeAsyncManagedProcess] = []
        super().__init__(start_handler=self._dispatch_start)

    def _dispatch_start(self, request: ProcessRequest) -> AsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            self.server_calls.append(request)
            if self._server_handler is not None:
                return self._server_handler(request)
            port = int(_extract_flag(request.argv, "--port="))
            handle = FakeAsyncManagedProcess(owned_ports={port})
            self.server_handles.append(handle)
            return handle
        self.quint_calls.append(request)
        return FakeAsyncManagedProcess(exit_result=self._quint_handler(request))


def _make_runtime(
    tmp_path: Path,
    *,
    process_runner: _VerifyFakeRunner,
) -> tuple[Runtime, FakeDownloader, _VerifyFakeRunner, FakePortAllocator]:
    eval_bytes = _build_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    jre_bytes = _build_archive({"jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)})
    ap_bytes = _build_archive(
        {
            "apalache/bin/apalache-mc": (b"#!/bin/sh\nexit 0\n", 0o755),
            "apalache/lib/apalache.jar": (b"fake-jar", 0o644),
        }
    )
    quint_sha = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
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
                sha256=hashlib.sha256(jre_bytes).hexdigest(),
                filename="jre-linux.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/jre-darwin.tar.gz",
                sha256=hashlib.sha256(jre_bytes).hexdigest(),
                filename="jre-darwin.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
            ),
        },
        apalache=ArtifactPin(
            name="apalache",
            version="0.62.4",
            platform=None,
            url="https://example.invalid/apalache.tgz",
            sha256=hashlib.sha256(ap_bytes).hexdigest(),
            filename="apalache.tgz",
            kind=ArtifactKind.ARCHIVE,
            required_executables=(Path("apalache/bin/apalache-mc"),),
        ),
    )
    downloader = FakeDownloader(
        payloads={
            pins.quint_for(Platform.LINUX_X86_64).url: FAKE_QUINT_BYTES,
            pins.evaluator_for(Platform.LINUX_X86_64).url: eval_bytes,
            pins.jre_for(Platform.LINUX_X86_64).url: jre_bytes,
            pins.apalache.url: ap_bytes,
        }
    )
    ports = FakePortAllocator(start=45_000)
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "user-cache",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=process_runner,
        pins=pins,
        port_allocator=ports,
    )
    return runtime, downloader, process_runner, ports


def _make_project(tmp_path: Path, verify_toml: str) -> Path:
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        f'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n{verify_toml}',
        encoding="utf-8",
    )
    return project


def _make_toolchain(tmp_path: Path) -> VerifyToolchain:
    qh = tmp_path / "quint-home"
    qh.mkdir(exist_ok=True)
    return VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=qh,
        java_bin_dir=tmp_path / "jre-bin",
        apalache_mc=tmp_path / "apalache-mc",
        apalache_version="0.62.4",
    )


def _sample_instance(
    *,
    name: str = "counter_safe",
    canary: str = "canary_moves",
    witnesses: tuple[str, ...] = ("reached_three",),
) -> VerifyInstanceConfig:
    return VerifyInstanceConfig(
        name=name,
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=5,
        invariants=("non_negative", "bounded"),
        canary=canary,
        witnesses=witnesses,
        timeout_seconds=30.0,
    )


def test_check_kinds_and_deterministic_check_ids() -> None:
    """Canary and witness check kinds and deterministic check IDs follow the uniform scheme."""
    assert VerifyCheckKind.CANARY.value == "canary"
    assert VerifyCheckKind.WITNESS.value == "witness"
    assert canary_check_id("counter_safe", "canary_moves") == "canary:counter_safe:canary_moves"
    assert (
        witness_check_id("counter_safe", "M::reached_three")
        == "witness:counter_safe:M::reached_three"
    )


@pytest.mark.parametrize(
    ("parsed", "expected_outcome", "detail_fragment"),
    [
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.VIOLATION,
                detail="found a counterexample",
                has_trace=True,
            ),
            VerifyOutcome.HELD,
            None,
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.VIOLATION,
                detail="found a counterexample",
                has_trace=False,
            ),
            VerifyOutcome.TOOL_ERROR,
            "non-empty trace",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.OK),
            VerifyOutcome.VIOLATED,
            "held instead of failing",
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.DEADLOCK,
                detail="reached a deadlock",
                has_trace=True,
            ),
            VerifyOutcome.VIOLATED,
            "deadlock",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.OBSERVED, reached=("c",)),
            VerifyOutcome.TOOL_ERROR,
            "unexpected verify status 'observed'",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.NOT_OBSERVED, detail="not reached"),
            VerifyOutcome.TOOL_ERROR,
            "unexpected verify status 'not_observed'",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.TOOL_ERROR, detail="stage=typechecking"),
            VerifyOutcome.TOOL_ERROR,
            "stage=typechecking",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.TOOL_ERROR, detail=None),
            VerifyOutcome.TOOL_ERROR,
            "canary 'canary_moves' hit a tool error",
        ),
    ],
)
def test_classify_canary_outcome_matrix(
    parsed: ParsedQuintVerify,
    expected_outcome: VerifyOutcome,
    detail_fragment: str | None,
) -> None:
    """Canary passes ONLY on a verified VIOLATION with a non-empty trace."""
    outcome, detail = classify_canary_outcome(parsed, canary="canary_moves")
    assert outcome is expected_outcome
    if detail_fragment is None:
        assert detail is None
    else:
        assert detail is not None
        assert detail_fragment in detail


@pytest.mark.parametrize(
    ("parsed", "expected_outcome", "detail_fragment"),
    [
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.OBSERVED,
                reached=("reached_three",),
                has_trace=True,
            ),
            VerifyOutcome.HELD,
            None,
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.OBSERVED,
                reached=("other_obs", "reached_three"),
                has_trace=True,
            ),
            VerifyOutcome.HELD,
            None,
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.OBSERVED,
                reached=(),
                has_trace=True,
            ),
            VerifyOutcome.TOOL_ERROR,
            "not listed in reached",
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.OBSERVED,
                reached=("some_other_witness",),
                has_trace=True,
            ),
            VerifyOutcome.TOOL_ERROR,
            "not listed in reached",
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.NOT_OBSERVED,
                detail="Observation not reached",
            ),
            VerifyOutcome.VIOLATED,
            "was not observed",
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.NOT_OBSERVED,
                detail=None,
            ),
            VerifyOutcome.VIOLATED,
            "was not observed",
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.DEADLOCK,
                detail="reached a deadlock",
                has_trace=True,
            ),
            VerifyOutcome.VIOLATED,
            "deadlock",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.OK),
            VerifyOutcome.TOOL_ERROR,
            "unexpected verify status 'ok'",
        ),
        (
            ParsedQuintVerify(
                status=QuintVerifyStatus.VIOLATION,
                detail="found a counterexample",
                has_trace=True,
            ),
            VerifyOutcome.TOOL_ERROR,
            "unexpected verify status 'violation'",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.TOOL_ERROR, detail="stage=typechecking"),
            VerifyOutcome.TOOL_ERROR,
            "stage=typechecking",
        ),
        (
            ParsedQuintVerify(status=QuintVerifyStatus.TOOL_ERROR, detail=None),
            VerifyOutcome.TOOL_ERROR,
            "witness 'reached_three' hit a tool error",
        ),
    ],
)
def test_classify_witness_outcome_matrix(
    parsed: ParsedQuintVerify,
    expected_outcome: VerifyOutcome,
    detail_fragment: str | None,
) -> None:
    """Witness passes ONLY when status is OBSERVED and its own name is in `reached`."""
    outcome, detail = classify_witness_outcome(parsed, witness="reached_three")
    assert outcome is expected_outcome
    if detail_fragment is None:
        assert detail is None
    else:
        assert detail is not None
        assert detail_fragment in detail


@pytest.mark.anyio
async def test_verify_canary_runs_single_invariant_flag_and_passes_on_counterexample_with_trace(
    tmp_path: Path,
) -> None:
    """`verify_canary` passes exactly one `--invariant=<canary>` flag and checks trace."""
    inst = _sample_instance()
    toolchain = _make_toolchain(tmp_path)

    def handle(request: ProcessRequest) -> ProcessResult:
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

    runner = _VerifyFakeRunner(handle)
    ports = FakePortAllocator(start=46_000)

    res = await verify_canary(
        toolchain=toolchain,
        project_root=tmp_path,
        instance=inst,
        runner=runner,
        port_allocator=ports,
    )

    assert res.check_id == "canary:counter_safe:canary_moves"
    assert res.kind is VerifyCheckKind.CANARY
    assert res.instance == "counter_safe"
    assert res.target == "canary_moves"
    assert res.invariants == ("canary_moves",)
    assert res.outcome is VerifyOutcome.HELD
    assert res.raw_status is QuintVerifyStatus.VIOLATION
    assert res.has_trace is True
    assert res.detail is None
    assert all(h.terminated for h in runner.server_handles)

    # Verify exact single-property CLI invocation.
    assert len(runner.quint_calls) == 1
    argv = runner.quint_calls[0].argv
    inv_flags = [a for a in argv if a.startswith("--invariant")]
    assert inv_flags == ["--invariant=canary_moves"]
    assert not _has_flag_prefix(argv, "--observation")
    assert "--no-invariant" not in argv

    as_dict = res.to_dict()
    assert as_dict["check_id"] == "canary:counter_safe:canary_moves"
    assert as_dict["kind"] == "canary"
    assert as_dict["target"] == "canary_moves"
    assert as_dict["outcome"] == "held"
    assert as_dict["raw_status"] == "violation"
    assert as_dict["has_trace"] is True


@pytest.mark.anyio
async def test_verify_canary_rejects_missing_trace_and_deadlock(tmp_path: Path) -> None:
    """Missing trace is TOOL_ERROR and deadlock is VIOLATED — neither passes a canary."""
    inst = _sample_instance()
    toolchain = _make_toolchain(tmp_path)

    def no_trace_handler(request: ProcessRequest) -> ProcessResult:
        _write_json_out(
            request,
            {
                "stage": "verifying",
                "status": "violation",
                "message": "found a counterexample",
                "trace": [],
            },
        )
        return ProcessResult(returncode=1, stdout="", stderr="")

    no_trace_res = await verify_canary(
        toolchain=toolchain,
        project_root=tmp_path,
        instance=inst,
        runner=_VerifyFakeRunner(no_trace_handler),
        port_allocator=FakePortAllocator(start=46_100),
    )
    assert no_trace_res.outcome is VerifyOutcome.TOOL_ERROR
    assert no_trace_res.raw_status is QuintVerifyStatus.TOOL_ERROR
    assert no_trace_res.has_trace is False

    def deadlock_handler(request: ProcessRequest) -> ProcessResult:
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

    deadlock_res = await verify_canary(
        toolchain=toolchain,
        project_root=tmp_path,
        instance=inst,
        runner=_VerifyFakeRunner(deadlock_handler),
        port_allocator=FakePortAllocator(start=46_200),
    )
    assert deadlock_res.outcome is VerifyOutcome.VIOLATED
    assert deadlock_res.raw_status is QuintVerifyStatus.DEADLOCK
    assert deadlock_res.detail is not None
    assert "canary_moves" in deadlock_res.detail
    assert "deadlock" in deadlock_res.detail


@pytest.mark.anyio
async def test_verify_witness_runs_single_observation_flag_and_checks_reached(
    tmp_path: Path,
) -> None:
    """`verify_witness` passes `--no-invariant` + single `--observation=<witness>`."""
    inst = _sample_instance(witnesses=("reached_three", "other_w"))
    toolchain = _make_toolchain(tmp_path)

    def handle(request: ProcessRequest) -> ProcessResult:
        _write_json_out(
            request,
            {
                "stage": "verifying",
                "status": "observed",
                "reached": ["reached_three"],
                "trace": NON_EMPTY_TRACE,
            },
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    runner = _VerifyFakeRunner(handle)
    res = await verify_witness(
        toolchain=toolchain,
        project_root=tmp_path,
        target=WitnessTarget(instance=inst, witness="reached_three"),
        runner=runner,
        port_allocator=FakePortAllocator(start=46_300),
    )

    assert res.check_id == "witness:counter_safe:reached_three"
    assert res.kind is VerifyCheckKind.WITNESS
    assert res.instance == "counter_safe"
    assert res.target == "reached_three"
    assert res.invariants == ()
    assert res.outcome is VerifyOutcome.HELD
    assert res.raw_status is QuintVerifyStatus.OBSERVED
    assert res.detail is None
    assert all(h.terminated for h in runner.server_handles)

    # Verify exact single-property CLI invocation.
    assert len(runner.quint_calls) == 1
    argv = runner.quint_calls[0].argv
    obs_flags = [a for a in argv if a.startswith("--observation")]
    assert obs_flags == ["--observation=reached_three"]
    assert "--no-invariant" in argv
    assert not _has_flag_prefix(argv, "--invariant")

    as_dict = res.to_dict()
    assert as_dict["check_id"] == "witness:counter_safe:reached_three"
    assert as_dict["kind"] == "witness"
    assert as_dict["target"] == "reached_three"
    assert as_dict["outcome"] == "held"
    assert as_dict["raw_status"] == "observed"
    assert as_dict["witness_reached"] is True


@pytest.mark.anyio
async def test_verify_instance_checks_runs_instance_canary_and_each_witness_in_order(
    tmp_path: Path,
) -> None:
    """`verify_instance_checks` emits instance, canary, and each witness result in order."""
    inst = _sample_instance(witnesses=("w_one", "w_two"))
    toolchain = _make_toolchain(tmp_path)

    def handle(request: ProcessRequest) -> ProcessResult:
        if _has_flag_prefix(request.argv, "--observation="):
            obs = _extract_flag(request.argv, "--observation=")
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": [obs]},
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        inv = _extract_flag(request.argv, "--invariant=")
        if inv == "canary_moves":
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

    runner = _VerifyFakeRunner(handle)
    ports = FakePortAllocator(start=46_400)
    results = await verify_instance_checks(
        toolchain=toolchain,
        project_root=tmp_path,
        instance=inst,
        runner=runner,
        port_allocator=ports,
    )

    assert [r.check_id for r in results] == [
        "instance:counter_safe",
        "canary:counter_safe:canary_moves",
        "witness:counter_safe:w_one",
        "witness:counter_safe:w_two",
    ]
    assert [r.kind for r in results] == [
        VerifyCheckKind.INSTANCE,
        VerifyCheckKind.CANARY,
        VerifyCheckKind.WITNESS,
        VerifyCheckKind.WITNESS,
    ]
    assert all(r.outcome is VerifyOutcome.HELD for r in results)
    assert len(ports.allocated) == len(results)
    assert len(set(ports.allocated)) == len(results)
    assert all(h.terminated for h in runner.server_handles)


def test_cli_verify_passes_when_instance_canary_and_witnesses_all_succeed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint verify` exits 0 when instance, canary, and all witnesses succeed."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "counter_ok"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
            'witnesses = ["reached_one", "reached_three"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        assert request.env is not None
        qh = Path(request.env["QUINT_HOME"])
        assert (qh / "rust-evaluator-v0.8.0" / "quint_evaluator").is_file()
        assert (qh / "apalache-dist-0.62.4" / "apalache" / "bin" / "apalache-mc").is_file()
        if _has_flag_prefix(request.argv, "--observation="):
            obs = _extract_flag(request.argv, "--observation=")
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "observed",
                    "reached": [obs],
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        inv = _extract_flag(request.argv, "--invariant=")
        if inv == "canary_moves":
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

    runtime, _dl, runner, ports = _make_runtime(tmp_path, process_runner=_VerifyFakeRunner(handle))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_OK, res.output
    assert res.stderr == ""
    assert "HELD instance:counter_ok" in res.stdout
    assert "HELD canary:counter_ok:canary_moves" in res.stdout
    assert "HELD witness:counter_ok:reached_one" in res.stdout
    assert "HELD witness:counter_ok:reached_three" in res.stdout
    assert "Verified 4 check(s): 4 held, 0 violated, 0 tool error(s)." in res.stdout
    assert len(runner.server_calls) == len(ports.allocated) == len(runner.quint_calls)
    assert all(h.terminated for h in runner.server_handles)


def test_cli_verify_fails_when_canary_holds_on_vacuous_instance_and_names_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vacuous instance whose canary holds fails verify (exit 1) and reports which canary/why."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "vacuous_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "vacuous_init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        # Both invariant and canary vacuously return status=ok.
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, _runner, _ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_VIOLATION
    assert "HELD instance:vacuous_inst" in res.stdout
    assert "VIOLATED canary:vacuous_inst:canary_moves" in res.stderr
    assert "canary 'canary_moves' held instead of failing" in res.stderr
    assert "1 held, 1 violated, 0 tool error(s)" in res.stderr


def test_cli_verify_fails_when_witness_is_not_observed_and_names_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable witness fails verify (exit 1) and names the failing witness and cause."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "counter_w"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
            'witnesses = ["reached_one", "unreachable_ten"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        if _has_flag_prefix(request.argv, "--observation="):
            obs = _extract_flag(request.argv, "--observation=")
            if obs == "unreachable_ten":
                _write_json_out(
                    request,
                    {
                        "stage": "verifying",
                        "status": "not observed",
                        "message": "Observation not reached",
                    },
                )
                return ProcessResult(returncode=1, stdout="", stderr="")
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": [obs]},
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        inv = _extract_flag(request.argv, "--invariant=")
        if inv == "canary_moves":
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
    assert "HELD instance:counter_w" in res.stdout
    assert "HELD canary:counter_w:canary_moves" in res.stdout
    assert "HELD witness:counter_w:reached_one" in res.stdout
    assert "VIOLATED witness:counter_w:unreachable_ten" in res.stderr
    assert "witness 'unreachable_ten' was not observed" in res.stderr
    assert "3 held, 1 violated, 0 tool error(s)" in res.stderr


def test_cli_verify_tool_errors_in_canary_and_witness_never_count_as_expected_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool errors in canary or witness runs (type error, wrong reached, signal, launch) exit 3."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "bad_canary"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "m_bad_canary"\n'
            'init = "init"\nstep = "step"\nmax_steps = 3\n'
            'invariants = ["non_negative"]\n'
            'canary = "missing_canary"\n'
            'witnesses = ["wrong_reached", "signal_witness", "launch_witness"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        if _has_flag_prefix(request.argv, "--observation="):
            obs = _extract_flag(request.argv, "--observation=")
            if obs == "wrong_reached":
                _write_json_out(
                    request,
                    {
                        "stage": "verifying",
                        "status": "observed",
                        "reached": ["different_name"],
                    },
                )
                return ProcessResult(returncode=0, stdout="", stderr="")
            if obs == "signal_witness":
                return ProcessResult(returncode=-signal.SIGKILL, stdout="", stderr="")
            msg = "spawn failure on witness"
            raise ToolExecutionError(msg)
        inv = _extract_flag(request.argv, "--invariant=")
        if inv == "missing_canary":
            _write_json_out(
                request,
                {"stage": "typechecking", "message": "Argument error"},
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _dl, runner, _ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "HELD instance:bad_canary" in res.stdout
    assert "TOOL_ERROR canary:bad_canary:missing_canary" in res.stderr
    assert "Argument error" in res.stderr
    assert "TOOL_ERROR witness:bad_canary:wrong_reached" in res.stderr
    assert "not listed in reached" in res.stderr
    assert "TOOL_ERROR witness:bad_canary:signal_witness" in res.stderr
    assert "TOOL_ERROR witness:bad_canary:launch_witness" in res.stderr
    assert "1 held, 0 violated, 4 tool error(s)" in res.stderr
    assert all(h.terminated for h in runner.server_handles)


def test_cli_verify_rejects_missing_canary_in_config_with_exit_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing `canary` in `smolquint.toml` exits 3 before any downloads or server runs."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "no_canary"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
        ),
    )
    monkeypatch.chdir(project)

    def fail_if_called(request: ProcessRequest) -> ProcessResult:
        msg = f"unexpected process call: {request.argv!r}"
        raise AssertionError(msg)

    runtime, downloader, runner, _ports = _make_runtime(
        tmp_path,
        process_runner=_VerifyFakeRunner(fail_if_called),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "canary" in res.stderr
    assert downloader.calls == []
    assert runner.server_calls == []
    assert runner.quint_calls == []


@pytest.mark.parametrize(
    "bad_trace",
    [
        [None],
        [{}],
        [NON_EMPTY_TRACE[0], None],
        [None, NON_EMPTY_TRACE[0]],
        [NON_EMPTY_TRACE[0], {}],
        [NON_EMPTY_TRACE[0], "not-a-state"],
        [NON_EMPTY_TRACE[0], 42],
    ],
)
def test_canary_rejects_null_empty_and_mixed_trace_elements_as_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_trace: list[object],
) -> None:
    """Traces containing null, empty objects, or non-record items fail as TOOL_ERROR (exit 3)."""
    out_path = tmp_path / "out.json"
    out_path.write_text(
        json.dumps(
            {
                "stage": "verifying",
                "status": "violation",
                "message": "found a counterexample",
                "trace": bad_trace,
            }
        ),
        encoding="utf-8",
    )
    parsed = parse_quint_verify_output(1, out_path)
    assert parsed.status is QuintVerifyStatus.TOOL_ERROR
    assert parsed.has_trace is False

    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "bad_trace_inst"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
        ),
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        if _extract_flag(request.argv, "--invariant=") == "canary_moves":
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": bad_trace,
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
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "HELD instance:bad_trace_inst" in res.stdout
    assert "TOOL_ERROR canary:bad_trace_inst:canary_moves" in res.stderr
    assert "1 held, 0 violated, 1 tool error(s)" in res.stderr


def test_cli_verify_witness_exits_3_when_deadline_crosses_during_final_ownership_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crossing the monotonic deadline during the final ownership probe fails a passing witness."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "witness_probe_deadline"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
            'witnesses = ["reached_three"]\n'
            "timeout_seconds = 5\n"
        ),
    )
    monkeypatch.chdir(project)

    now = [1000.0]
    monkeypatch.setattr(verify_module, "_current_time", lambda: now[0])

    server_index = [0]

    class _SlowFinalProbeServer(FakeAsyncManagedProcess):
        """Returns True on final ownership probe after advancing clock past the deadline."""

        def __init__(self, port: int) -> None:
            super().__init__(owned_ports={port})
            self._probes = 0

        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port, timeout_seconds
            self._probes += 1
            if self._probes > 1:
                now[0] += 6.0
            return True

    def start_server(request: ProcessRequest) -> FakeAsyncManagedProcess:
        server_index[0] += 1
        port = int(_extract_flag(request.argv, "--port="))
        expected_witness_server_idx = 3
        if server_index[0] == expected_witness_server_idx:
            return _SlowFinalProbeServer(port)
        return FakeAsyncManagedProcess(owned_ports={port})

    def handle(request: ProcessRequest) -> ProcessResult:
        if _has_flag_prefix(request.argv, "--observation="):
            obs = _extract_flag(request.argv, "--observation=")
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "observed",
                    "reached": [obs],
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        if _extract_flag(request.argv, "--invariant=") == "canary_moves":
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
        process_runner=_VerifyFakeRunner(handle, server_handler=start_server),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "HELD instance:witness_probe_deadline" in res.stdout
    assert "HELD canary:witness_probe_deadline:canary_moves" in res.stdout
    assert "TOOL_ERROR witness:witness_probe_deadline:reached_three" in res.stderr
    assert "timed out" in res.stderr
    assert "2 held, 0 violated, 1 tool error(s)" in res.stderr


def test_cli_verify_interruption_during_witness_reports_check_id_and_signal_and_tears_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM during a witness tears down server + Quint descendants and reports check/signal."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "counter_sig"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
            'witnesses = ["reached_three"]\n'
        ),
    )
    monkeypatch.chdir(project)

    server_pid_file = tmp_path / "witness-server.pid"
    quint_desc_pid_file = tmp_path / "witness-quint-desc.pid"
    parent_pid = os.getpid()

    fake_apalache_script = (
        f"#!{sys.executable}\n"
        "import os, pathlib, signal, socket, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.bind(('127.0.0.1', port))\n"
        "sock.listen(5)\n"
        # Publish the PID atomically: smolquint may SIGKILL the server mid-write.
        f"pathlib.Path({str(server_pid_file)!r} + '.tmp').write_text(str(os.getpid()), "
        "encoding='utf-8')\n"
        f"os.replace({str(server_pid_file)!r} + '.tmp', {str(server_pid_file)!r})\n"
        "time.sleep(60)\n"
    ).encode()

    fake_quint_script = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, subprocess, sys, time\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "obs = [a for a in sys.argv if a.startswith('--observation=')]\n"
        "if obs:\n"
        "    desc = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(60)'\n"
        "    child = subprocess.Popen([sys.executable, '-I', '-c', desc], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    pathlib.Path({str(quint_desc_pid_file)!r} + '.tmp').write_text("
        "str(child.pid), encoding='utf-8')\n"
        f"    os.replace({str(quint_desc_pid_file)!r} + '.tmp', {str(quint_desc_pid_file)!r})\n"
        f"    os.kill({parent_pid}, signal.SIGTERM)\n"
        "    time.sleep(60)\n"
        "inv = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--invariant='))\n"
        "if inv == 'canary_moves':\n"
        "    pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', "
        "'status': 'violation', 'message': 'found a counterexample', "
        "'trace': [{'id': 0}]}), encoding='utf-8')\n"
        "    sys.exit(1)\n"
        "pathlib.Path(out).write_text(json.dumps({'stage': 'verifying', 'status': 'ok'}), "
        "encoding='utf-8')\n"
    ).encode()

    eval_bytes = _build_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    jre_bytes = _build_archive({"jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)})
    ap_bytes = _build_archive(
        {
            "apalache/bin/apalache-mc": (fake_apalache_script, 0o755),
            "apalache/lib/apalache.jar": (b"fake-jar", 0o644),
        }
    )
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={
            Platform.LINUX_X86_64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/quint-sig",
                sha256=hashlib.sha256(fake_quint_script).hexdigest(),
                filename="quint-sig",
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/quint-sig-mac",
                sha256=hashlib.sha256(fake_quint_script).hexdigest(),
                filename="quint-sig-mac",
            ),
        },
        evaluator={
            Platform.LINUX_X86_64: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/eval-sig.tar.gz",
                sha256=hashlib.sha256(eval_bytes).hexdigest(),
                filename="eval-sig.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("quint_evaluator"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/eval-sig-mac.tar.gz",
                sha256=hashlib.sha256(eval_bytes).hexdigest(),
                filename="eval-sig-mac.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("quint_evaluator"),),
            ),
        },
        jre={
            Platform.LINUX_X86_64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/jre-sig.tar.gz",
                sha256=hashlib.sha256(jre_bytes).hexdigest(),
                filename="jre-sig.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/jre-sig-mac.tar.gz",
                sha256=hashlib.sha256(jre_bytes).hexdigest(),
                filename="jre-sig-mac.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
            ),
        },
        apalache=ArtifactPin(
            name="apalache",
            version="0.62.4",
            platform=None,
            url="https://example.invalid/ap-sig.tgz",
            sha256=hashlib.sha256(ap_bytes).hexdigest(),
            filename="ap-sig.tgz",
            kind=ArtifactKind.ARCHIVE,
            required_executables=(Path("apalache/bin/apalache-mc"),),
        ),
    )
    downloader = FakeDownloader(
        payloads={
            pins.quint_for(Platform.LINUX_X86_64).url: fake_quint_script,
            pins.evaluator_for(Platform.LINUX_X86_64).url: eval_bytes,
            pins.jre_for(Platform.LINUX_X86_64).url: jre_bytes,
            pins.apalache.url: ap_bytes,
        }
    )

    free_ports: list[int] = []
    for _ in range(3):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_ports.append(probe.getsockname()[1])

    monkeypatch.setattr(verify_module, "_SERVER_POLL_INTERVAL_SECONDS", 0.005)
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "sig-cache",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.04),
        pins=pins,
        port_allocator=FakePortAllocator(free_ports),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")

    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "SIGTERM" in res.stderr
    assert "witness:counter_sig:reached_three" in res.stderr
    for pid_path in (server_pid_file, quint_desc_pid_file):
        assert pid_path.is_file()
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.anyio
async def test_command_context_preserves_check_id_across_shielded_teardown_on_sighup() -> None:
    """CommandContext preserves active check_id across shielded teardown on real SIGHUP."""

    async def _body(ctx: CommandContext) -> None:
        with ctx.check_context("canary:counter:canary_moves"):
            with anyio.move_on_after(2.0, shield=True):
                os.kill(os.getpid(), signal.SIGHUP)
                await anyio.sleep(0.02)
            await ctx.settle_signals()

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(_body, command_label="Verification")

    assert exc_info.value.signal_name == "SIGHUP"
    assert exc_info.value.check_id == "canary:counter:canary_moves"
    assert "SIGHUP" in str(exc_info.value)
    assert "canary:counter:canary_moves" in str(exc_info.value)
