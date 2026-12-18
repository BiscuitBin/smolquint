# Copyright 2026 Steven Cutting
"""Offline tests for `smolquint verify` streaming progress, timings, receipts, and signals."""

import gzip
import hashlib
import io
import json
import os
import signal
import tarfile
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
import typer
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
from smolquint.config import (
    CONFIG_FILENAME,
    VerifyInstanceConfig,
    VerifyMutantConfig,
)
from smolquint.errors import ReceiptError
from smolquint.fakes import (
    FakeDownloader,
    FakeManagedProcess,
    FakePatchApplier,
    FakePortAllocator,
    FakeProcessRunner,
)
from smolquint.mutants import UnifiedDiffPatchApplier, verify_mutant
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ManagedProcess, ProcessRequest, ProcessResult
from smolquint.split import (
    RECEIPT_SCHEMA_VERSION,
    VerifyPart,
    join_verify_receipts,
    load_verify_receipt,
)
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyToolchain,
    WitnessTarget,
    format_duration,
    make_skipped_instance_result,
    verify_canary,
    verify_instance,
    verify_witness,
)
from smolquint.workflows import Runtime, run_verify

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]
VALID_PATCH = (
    "# property: ok\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -1,1 +1,1 @@\n"
    "-module counter {}\n"
    "+module counter { /* mutated */ }\n"
)


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


class _FakeClock:
    """Deterministic monotonic clock controlled solely by test handlers."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


def _exit_proc(returncode: int) -> FakeManagedProcess:
    return FakeManagedProcess(
        exit_result=ProcessResult(returncode=returncode, stdout="", stderr="")
    )


def _build_archive(files: dict[str, tuple[bytes, int]]) -> bytes:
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


def _test_pin_set() -> tuple[PinSet, dict[str, bytes]]:
    eval_bytes = _build_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    ljre = _build_archive(
        {"jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)},
    )
    djre = _build_archive(
        {"jdk-21.0.13.1+2-jre/Contents/Home/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)},
    )
    apal = _build_archive(
        {
            "apalache/bin/apalache-mc": (b"#!/bin/sh\nexit 0\n", 0o755),
            "apalache/lib/apalache.jar": (b"fake-jar", 0o644),
        },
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
        pins.quint_for(Platform.LINUX_X86_64).url: FAKE_QUINT_BYTES,
        pins.quint_for(Platform.DARWIN_ARM64).url: FAKE_QUINT_BYTES,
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
    Path(_extract_flag(request.argv, "--out=")).write_text(json.dumps(payload), encoding="utf-8")


def _write_violation_out(request: ProcessRequest) -> FakeManagedProcess:
    _write_json_out(
        request,
        {
            "stage": "verifying",
            "status": "violation",
            "message": "found a counterexample",
            "trace": NON_EMPTY_TRACE,
        },
    )
    return _exit_proc(1)


def _quint_target_label(request: ProcessRequest) -> str:
    for arg in request.argv:
        if arg.startswith("--observation="):
            return f"obs:{arg.removeprefix('--observation=')}"
        if arg.startswith("--invariant="):
            return f"inv:{arg.removeprefix('--invariant=')}"
    return "unknown"


def _default_streaming_typecheck_ir() -> dict[str, object]:
    """Minimal valid Quint 0.35 `typecheck --out` IR declaring `ok` and probe in `counter`."""
    return {
        "stage": "typechecking",
        "warnings": [],
        "modules": [
            {
                "id": 1,
                "name": "counter",
                "declarations": [
                    {
                        "id": 2,
                        "kind": "def",
                        "name": "ok",
                        "qualifier": "val",
                        "expr": {"id": 3, "kind": "bool", "value": True},
                    },
                    {
                        "id": 4,
                        "kind": "def",
                        "name": "smolquint_probe_0",
                        "qualifier": "def",
                        "expr": {"id": 5, "kind": "name", "name": "ok"},
                    },
                ],
            }
        ],
        "table": {"5": {"id": 2, "kind": "def", "name": "ok", "depth": 0}},
        "types": {},
        "effects": {},
        "errors": [],
    }


class _StreamingFakeRunner(FakeProcessRunner):
    """Fake runner dispatching server vs quint starts and supporting async wait handlers."""

    def __init__(
        self,
        quint_start_handler: Callable[[ProcessRequest], ManagedProcess],
    ) -> None:
        self._quint_start_handler = quint_start_handler
        super().__init__(handler=self._dispatch_run, start_handler=self._dispatch)

    def _dispatch_run(self, request: ProcessRequest) -> ProcessResult:
        if len(request.argv) > 1 and request.argv[1] == "typecheck":
            _write_json_out(request, _default_streaming_typecheck_ir())
        return ProcessResult(returncode=0, stdout="", stderr="")

    def _dispatch(self, request: ProcessRequest) -> ManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(_extract_flag(request.argv, "--port="))
            return FakeManagedProcess(owned_ports={port})
        return self._quint_start_handler(request)


def _make_runtime(
    tmp_path: Path,
    *,
    runner: FakeProcessRunner,
    clock: _FakeClock,
    download_seconds: float = 0.0,
) -> tuple[Runtime, PinSet]:
    pins, payloads = _test_pin_set()
    if download_seconds > 0.0:

        def timed_download(url: str, destination: Path) -> None:
            clock.advance(download_seconds)
            destination.write_bytes(payloads[url])

        downloader = FakeDownloader(handler=timed_download)
    else:
        downloader = FakeDownloader(payloads=payloads)

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "user-cache",
        downloader=downloader,
        process_runner=runner,
        pins=pins,
        port_allocator=FakePortAllocator(start=45_000),
        patch_applier=UnifiedDiffPatchApplier(),
        clock=clock,
    )
    return runtime, pins


def _make_project(tmp_path: Path, verify_toml: str, *, include_patch: bool = False) -> Path:
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    if include_patch:
        (project / "mutants").mkdir()
        (project / "mutants" / "break_ok.patch").write_text(VALID_PATCH, encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        f'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n{verify_toml}',
        encoding="utf-8",
    )
    return project


def _make_direct_toolchain(tmp_path: Path) -> VerifyToolchain:
    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir(exist_ok=True)
    apalache_mc = tmp_path / "apalache-mc"
    apalache_mc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(FAKE_QUINT_BYTES)
    quint_home = tmp_path / "quint-home"
    quint_home.mkdir(exist_ok=True)
    return VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=apalache_mc,
        apalache_version="0.62.4",
    )


def _install_echo_spy(
    monkeypatch: pytest.MonkeyPatch,
    record: Callable[[bool, str], None],
) -> None:
    real_echo = typer.echo

    def spy_echo(message: object = None, *, err: bool = False) -> None:
        record(err, str(message))
        real_echo(message, err=err)

    monkeypatch.setattr(typer, "echo", spy_echo)


# ---------------------------------------------------------------------------
# 1. Shared duration formatter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-0.5, "0.0s"),
        (0.0, "0.0s"),
        (0.04, "0.0s"),
        (4.2, "4.2s"),
        (41.34, "41.3s"),
        (59.94, "59.9s"),
        (59.95, "1m 00s"),
        (60.0, "1m 00s"),
        (65.0, "1m 05s"),
        (65.4, "1m 05s"),
        (65.6, "1m 06s"),
        (1176.0, "19m 36s"),
        (3599.4, "59m 59s"),
        (3599.6, "1h 00m 00s"),
        (3600.0, "1h 00m 00s"),
        (7342.0, "2h 02m 22s"),
        (36_000.0, "10h 00m 00s"),
    ],
)
def test_format_duration_handles_seconds_minutes_hours_and_boundaries(
    seconds: float,
    expected: str,
) -> None:
    """One formatter covers <60s (1 decimal), >=60s (zero-padded s), and >=1h (zero-padded m/s)."""
    assert format_duration(seconds) == expected


# ---------------------------------------------------------------------------
# 2. Per-check monotonic duration recording & serialization
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_verify_check_result_records_monotonic_duration_and_serializes_it(
    tmp_path: Path,
) -> None:
    """Executed checks record 3-decimal monotonic durations; skipped checks record None."""
    project = _make_project(tmp_path, "", include_patch=True)
    toolchain = _make_direct_toolchain(tmp_path)
    clock = _FakeClock(start=50.0)
    inst = VerifyInstanceConfig(
        name="demo",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=3,
        invariants=("ok",),
        canary="canary_moves",
        witnesses=("reached_one",),
        timeout_seconds=30.0,
    )
    deltas = {
        "inv:canary_moves": 1.23456,
        "inv:ok": 2.5,
        "obs:reached_one": 0.7501,
    }

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        clock.advance(deltas[label])
        if label == "inv:canary_moves" or "smolquint-mutant-" in request.argv[-1]:
            return _write_violation_out(request)
        if label == "obs:reached_one":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": ["reached_one"]},
            )
            return _exit_proc(0)
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return _exit_proc(0)

    runner = _StreamingFakeRunner(handle_quint)
    ports = FakePortAllocator(start=45_100)

    canary_res = await verify_canary(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=ports,
        clock=clock,
    )
    inst_res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=ports,
        clock=clock,
    )
    witness_res = await verify_witness(
        toolchain=toolchain,
        project_root=project,
        target=WitnessTarget(instance=inst, witness="reached_one"),
        runner=runner,
        port_allocator=ports,
        clock=clock,
    )
    mutant_res = await verify_mutant(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        mutant=VerifyMutantConfig(
            name="break_ok",
            instance="demo",
            patch=Path("mutants/break_ok.patch"),
            timeout_seconds=30.0,
        ),
        runner=runner,
        port_allocator=ports,
        patch_applier=FakePatchApplier(),
        configured_specs=(Path("specs/counter.qnt"),),
        clock=clock,
    )
    bad_patch_file = project / "mutants" / "bad_header.patch"
    bad_patch_file.write_text("no header\n", encoding="utf-8")
    mutant_err_res = await verify_mutant(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        mutant=VerifyMutantConfig(
            name="bad_header",
            instance="demo",
            patch=Path("mutants/bad_header.patch"),
            timeout_seconds=30.0,
        ),
        runner=runner,
        port_allocator=ports,
        patch_applier=FakePatchApplier(),
        configured_specs=(Path("specs/counter.qnt"),),
        clock=clock,
    )
    skipped_res = make_skipped_instance_result(
        instance=inst,
        check_id="instance:demo",
        invariants=("ok",),
        canary_outcome=VerifyOutcome.VIOLATED,
    )

    expected_canary_dur = 1.235
    expected_inst_dur = 2.5
    expected_witness_dur = 0.75
    assert canary_res.duration_seconds == expected_canary_dur
    assert inst_res.duration_seconds == expected_inst_dur
    assert witness_res.duration_seconds == expected_witness_dur
    assert mutant_res.duration_seconds == expected_inst_dur
    assert mutant_err_res.duration_seconds == 0.0
    assert skipped_res.duration_seconds is None

    for res in (canary_res, inst_res, witness_res, mutant_res, mutant_err_res):
        assert isinstance(res.duration_seconds, float)
        assert res.duration_seconds >= 0.0
        assert res.to_dict()["duration_seconds"] == res.duration_seconds
    assert skipped_res.to_dict()["duration_seconds"] is None


# ---------------------------------------------------------------------------
# 3. Workflow streaming and wall-clock duration (including tool install)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_run_verify_unsplit_streams_each_check_and_tracks_wall_clock_including_install(
    tmp_path: Path,
) -> None:
    """Unsplit `run_verify` streams each check before the next and measures full wall clock."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "sharded"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok", "inv_b"]\npass_shards = 2\n'
            'canary = "canary_ok"\nwitnesses = ["w_ok"]\n\n'
            "[[verify.instances]]\n"
            'name = "vacuous"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_vac"\nwitnesses = ["w_vac"]\n\n'
            "[[verify.mutants]]\n"
            'name = "break_ok"\ninstance = "sharded"\npatch = "mutants/break_ok.patch"\n'
        ),
        include_patch=True,
    )
    clock = _FakeClock()
    events: list[str] = []

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        is_mutant = "smolquint-mutant-" in request.argv[-1]
        events.append(f"start:{'mutant:' if is_mutant else ''}{label}")
        clock.advance(1.5)
        if label == "inv:canary_ok" or is_mutant:
            return _write_violation_out(request)
        if label.startswith("obs:"):
            obs = label.removeprefix("obs:")
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": [obs]},
            )
            return _exit_proc(0)
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return _exit_proc(0)

    # 4 pinned tool downloads * 5.0s = 20.0s install + 7 executed checks * 1.5s = 30.5s wall clock.
    runtime, _pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(handle_quint),
        clock=clock,
        download_seconds=5.0,
    )
    streamed: list[VerifyCheckResult] = []

    def on_complete(result: VerifyCheckResult) -> None:
        streamed.append(result)
        events.append(f"done:{result.check_id}:{result.outcome.value}")

    report = await run_verify(project, runtime, on_check_complete=on_complete)

    assert tuple(streamed) == report.checks
    assert events == [
        "start:inv:canary_ok",
        "done:canary:sharded:canary_ok:held",
        "start:inv:ok",
        "done:instance:sharded:shard-1-of-2:held",
        "start:inv:inv_b",
        "done:instance:sharded:shard-2-of-2:held",
        "start:obs:w_ok",
        "done:witness:sharded:w_ok:held",
        "start:inv:canary_vac",
        "done:canary:vacuous:canary_vac:violated",
        "done:instance:vacuous:skipped",
        "start:obs:w_vac",
        "done:witness:vacuous:w_vac:held",
        "start:mutant:inv:ok",
        "done:mutant:sharded:break_ok:held",
    ]
    skipped = [c for c in report.checks if c.outcome is VerifyOutcome.SKIPPED]
    assert len(skipped) == 1
    assert skipped[0].duration_seconds is None
    assert report.duration_seconds == pytest.approx(30.5)


# ---------------------------------------------------------------------------
# 4. Split receipts (schema 2, duration_seconds) and offline join
# ---------------------------------------------------------------------------


def _assert_invalid_receipt_durations_rejected(
    receipt_1: Path,
    receipt_2: Path,
    *,
    project: Path,
    pins: PinSet,
) -> None:
    receipts_dir = receipt_1.parent
    tampered = json.loads(receipt_1.read_text(encoding="utf-8"))
    tampered["checks"][0]["unexpected_extra"] = 123
    tampered_path = receipts_dir / "tampered-1.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    bad_join = join_verify_receipts(project, [tampered_path, receipt_2], pins=pins)
    assert bad_join.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("unknown keys: unexpected_extra" in issue for issue in bad_join.issues)

    for bad_val, expected_err in (
        (None, "requires a non-null duration_seconds"),
        (-1.0, "non-negative finite number"),
        (10**309, "non-negative finite number"),
        (True, "non-negative finite number"),
        ("4.2", "non-negative finite number"),
    ):
        bad_doc = json.loads(receipt_1.read_text(encoding="utf-8"))
        bad_doc["checks"][0]["duration_seconds"] = bad_val
        bad_path = receipts_dir / f"bad-{type(bad_val).__name__}.json"
        bad_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        with pytest.raises(ReceiptError, match=expected_err):
            load_verify_receipt(bad_path)
        bad_val_join = join_verify_receipts(project, [bad_path, receipt_2], pins=pins)
        assert bad_val_join.exit_code == VERIFY_EXIT_TOOL_ERROR
        assert any(expected_err in issue for issue in bad_val_join.issues)


@pytest.mark.anyio
async def test_run_verify_split_streams_records_receipt_durations_and_validates_on_join(
    tmp_path: Path,
) -> None:
    """Receipts stay schema 2 with duration_seconds; join requires it and rejects unknown keys."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "demo"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_ok"\nwitnesses = ["w_ok"]\n\n'
            "[[verify.mutants]]\n"
            'name = "break_ok"\ninstance = "demo"\npatch = "mutants/break_ok.patch"\n'
        ),
        include_patch=True,
    )
    clock = _FakeClock()
    events: list[str] = []

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        is_mutant = "smolquint-mutant-" in request.argv[-1]
        events.append(f"start:{'mutant:' if is_mutant else ''}{label}")
        clock.advance(4.2346 if label == "inv:ok" else 65.0)
        if label == "inv:canary_ok" or is_mutant:
            return _write_violation_out(request)
        if label == "obs:w_ok":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": ["w_ok"]},
            )
            return _exit_proc(0)
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return _exit_proc(0)

    runtime, pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(handle_quint),
        clock=clock,
    )
    receipts_dir = tmp_path / "receipts"
    receipt_1 = receipts_dir / "part-1.json"
    receipt_2 = receipts_dir / "part-2.json"

    for idx, receipt_path in ((1, receipt_1), (2, receipt_2)):
        events.append(f"part:{idx}")
        await run_verify(
            project,
            runtime,
            part=VerifyPart(index=idx, total=2),
            receipt_path=receipt_path,
            on_check_complete=lambda res: events.append(f"done:{res.check_id}"),
        )

    assert events == [
        "part:1",
        "start:inv:ok",
        "done:instance:demo",
        "start:obs:w_ok",
        "done:witness:demo:w_ok",
        "part:2",
        "start:inv:canary_ok",
        "done:canary:demo:canary_ok",
        "start:mutant:inv:ok",
        "done:mutant:demo:break_ok",
    ]

    raw_1 = json.loads(receipt_1.read_text(encoding="utf-8"))
    expected_schema = 2
    expected_first_dur = 4.235
    expected_second_dur = 65.0
    assert raw_1["schema_version"] == RECEIPT_SCHEMA_VERSION == expected_schema
    assert raw_1["checks"][0]["duration_seconds"] == expected_first_dur
    assert raw_1["checks"][1]["duration_seconds"] == expected_second_dur

    join_report = join_verify_receipts(project, [receipt_1, receipt_2], pins=pins)
    assert join_report.exit_code == VERIFY_EXIT_OK
    assert join_report.issues == ()

    # Missing duration_seconds (older unreleased receipt) is refused with no tolerance.
    old_doc = json.loads(receipt_1.read_text(encoding="utf-8"))
    del old_doc["checks"][0]["duration_seconds"]
    old_path = receipts_dir / "old-no-duration.json"
    old_path.write_text(json.dumps(old_doc), encoding="utf-8")
    with pytest.raises(ReceiptError, match="missing keys: duration_seconds"):
        load_verify_receipt(old_path)
    old_join = join_verify_receipts(project, [old_path, receipt_2], pins=pins)
    assert old_join.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("missing keys: duration_seconds" in issue for issue in old_join.issues)
    with pytest.raises(ReceiptError, match="Refusing to overwrite"):
        await run_verify(project, runtime, part=VerifyPart(1, 2), receipt_path=old_path)

    _assert_invalid_receipt_durations_rejected(receipt_1, receipt_2, project=project, pins=pins)


def test_skipped_receipt_check_requires_null_duration_and_join_prints_times_without_total(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipped receipt checks store null duration; join prints check times but no summary total."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "vac"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_vac"\nwitnesses = ["w_ok"]\n'
        ),
    )
    clock = _FakeClock()

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        if label == "inv:canary_vac":
            clock.advance(4.2)
            _write_json_out(request, {"stage": "verifying", "status": "ok"})
            return _exit_proc(0)
        clock.advance(65.0)
        _write_json_out(request, {"stage": "verifying", "status": "observed", "reached": ["w_ok"]})
        return _exit_proc(0)

    runtime, pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(handle_quint),
        clock=clock,
    )
    receipt_path = tmp_path / "receipts" / "part-1.json"
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)

    verify_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/1", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )
    assert verify_res.exit_code == VERIFY_EXIT_VIOLATION
    assert (
        "VIOLATED canary:vac:canary_vac (specs/counter.qnt :: counter) in 4.2s"
        in verify_res.stderr
    )
    assert "SKIPPED instance:vac (specs/counter.qnt :: counter)\n" in verify_res.stderr
    assert "SKIPPED instance:vac (specs/counter.qnt :: counter) in " not in verify_res.stderr
    assert "HELD witness:vac:w_ok (specs/counter.qnt :: counter) in 1m 05s" in verify_res.stdout
    assert f"Wrote receipt {receipt_path}" in verify_res.stdout
    assert (
        "Verified part 1/1 (3 check(s)) in 1m 09s: "
        "1 held, 1 violated, 0 tool error(s), 1 skipped." in verify_res.stderr
    )

    raw_doc = json.loads(receipt_path.read_text(encoding="utf-8"))
    by_id = {entry["check_id"]: entry for entry in raw_doc["checks"]}
    expected_canary_dur = 4.2
    expected_witness_dur = 65.0
    assert by_id["canary:vac:canary_vac"]["duration_seconds"] == expected_canary_dur
    assert by_id["instance:vac"]["duration_seconds"] is None
    assert by_id["witness:vac:w_ok"]["duration_seconds"] == expected_witness_dur

    # Mutating skipped check's duration_seconds to 0.0 is rejected by skipped-shape validator.
    bad_skipped = json.loads(receipt_path.read_text(encoding="utf-8"))
    for entry in bad_skipped["checks"]:
        if entry["outcome"] == "skipped":
            entry["duration_seconds"] = 0.0
    bad_path = tmp_path / "receipts" / "bad-skipped.json"
    bad_path.write_text(json.dumps(bad_skipped), encoding="utf-8")
    with pytest.raises(ReceiptError, match="duration_seconds must be null"):
        load_verify_receipt(bad_path)

    # `verify join` prints check times from receipt (none on SKIPPED) and unchanged summary.
    join_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(receipt_path)],
        prog_name="smolquint",
    )
    assert join_res.exit_code == VERIFY_EXIT_VIOLATION
    assert "SKIPPED instance:vac (specs/counter.qnt :: counter)\n" in join_res.stderr
    assert "SKIPPED instance:vac (specs/counter.qnt :: counter) in " not in join_res.stderr
    assert (
        "VIOLATED canary:vac:canary_vac (specs/counter.qnt :: counter) in 4.2s" in join_res.stderr
    )
    assert "HELD witness:vac:w_ok (specs/counter.qnt :: counter) in 1m 05s" in join_res.stdout
    assert (
        "Joined 1 receipt(s), 3/3 check(s): "
        "1 held, 1 violated, 0 tool error(s), 1 skipped, 0 join error(s)." in join_res.stderr
    )


# ---------------------------------------------------------------------------
# 5. CLI streaming format, ordering, routing, and exit codes
# ---------------------------------------------------------------------------


def _handle_cli_mode_quint(
    request: ProcessRequest,
    *,
    mode: str,
    clock: _FakeClock,
    timeline: list[tuple[str, str]],
) -> ManagedProcess:
    label = _quint_target_label(request)
    timeline.append(("start", label))
    if label == "inv:canary_ok":
        clock.advance(4.2)
        if mode == "violated":
            _write_json_out(request, {"stage": "verifying", "status": "ok"})
            return _exit_proc(0)
        return _write_violation_out(request)
    if label == "obs:w_ok":
        clock.advance(7342.0 if mode == "tool_error" else 65.0)
        if mode == "tool_error":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "failure", "message": "boom"},
            )
            return _exit_proc(1)
        _write_json_out(request, {"stage": "verifying", "status": "observed", "reached": ["w_ok"]})
        return _exit_proc(0)
    clock.advance(1176.0)
    if mode == "tool_error":
        return _write_violation_out(request)
    _write_json_out(request, {"stage": "verifying", "status": "ok"})
    return _exit_proc(0)


_CLI_MODE_EXPECTATIONS: dict[str, tuple[int, list[tuple[str, str]]]] = {
    "held": (
        VERIFY_EXIT_OK,
        [
            ("start", "inv:canary_ok"),
            ("stdout", "HELD canary:demo:canary_ok (specs/counter.qnt :: counter) in 4.2s"),
            ("start", "inv:ok"),
            ("stdout", "HELD instance:demo (specs/counter.qnt :: counter) in 19m 36s"),
            ("start", "obs:w_ok"),
            ("stdout", "HELD witness:demo:w_ok (specs/counter.qnt :: counter) in 1m 05s"),
            (
                "stdout",
                "Verified 3 check(s) in 20m 45s: 3 held, 0 violated, 0 tool error(s).",
            ),
        ],
    ),
    "violated": (
        VERIFY_EXIT_VIOLATION,
        [
            ("start", "inv:canary_ok"),
            ("stderr", "VIOLATED canary:demo:canary_ok (specs/counter.qnt :: counter) in 4.2s"),
            ("stderr", "SKIPPED instance:demo (specs/counter.qnt :: counter)"),
            ("start", "obs:w_ok"),
            ("stdout", "HELD witness:demo:w_ok (specs/counter.qnt :: counter) in 1m 05s"),
            (
                "stderr",
                "Verified 3 check(s) in 1m 09s: 1 held, 1 violated, 0 tool error(s), 1 skipped.",
            ),
        ],
    ),
    "tool_error": (
        VERIFY_EXIT_TOOL_ERROR,
        [
            ("start", "inv:canary_ok"),
            ("stdout", "HELD canary:demo:canary_ok (specs/counter.qnt :: counter) in 4.2s"),
            ("start", "inv:ok"),
            ("stderr", "VIOLATED instance:demo (specs/counter.qnt :: counter) in 19m 36s"),
            ("start", "obs:w_ok"),
            (
                "stderr",
                "TOOL_ERROR witness:demo:w_ok (specs/counter.qnt :: counter) in 2h 02m 22s",
            ),
            (
                "stderr",
                "Verified 3 check(s) in 2h 22m 02s: 1 held, 1 violated, 1 tool error(s).",
            ),
        ],
    ),
}


@pytest.mark.parametrize("mode", ["held", "violated", "tool_error"])
def test_cli_verify_streams_timed_lines_once_before_next_check_and_keeps_routing_and_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """CLI prints each timed check once before the next starts and preserves routing and exits."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "demo"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_ok"\nwitnesses = ["w_ok"]\n'
        ),
    )
    monkeypatch.chdir(project)
    clock = _FakeClock()
    timeline: list[tuple[str, str]] = []

    runtime, _pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(
            lambda req: _handle_cli_mode_quint(req, mode=mode, clock=clock, timeline=timeline)
        ),
        clock=clock,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    _install_echo_spy(
        monkeypatch,
        lambda err, text: (
            None
            if text.startswith("  ")
            else timeline.append(("stderr" if err else "stdout", text))
        ),
    )

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    expected_exit, expected_timeline = _CLI_MODE_EXPECTATIONS[mode]
    assert res.exit_code == expected_exit
    assert timeline == expected_timeline
    if mode == "held":
        assert res.stderr == ""


def test_cli_verify_split_streams_checks_then_wrote_receipt_then_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Split CLI streams checks before `Wrote receipt`, then prints timed part summary."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "demo"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_ok"\nwitnesses = ["w_ok"]\n'
        ),
    )
    monkeypatch.chdir(project)
    clock = _FakeClock()
    timeline: list[tuple[str, str]] = []

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        timeline.append(("start", label))
        clock.advance(20.65)
        if label == "obs:w_ok":
            _write_json_out(
                request, {"stage": "verifying", "status": "observed", "reached": ["w_ok"]}
            )
            return _exit_proc(0)
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return _exit_proc(0)

    runtime, _pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(handle_quint),
        clock=clock,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    _install_echo_spy(
        monkeypatch,
        lambda err, text: timeline.append(("stderr" if err else "stdout", text)),
    )
    receipt_path = tmp_path / "receipts" / "part-1.json"

    res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/2", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )
    assert res.exit_code == VERIFY_EXIT_OK
    assert timeline == [
        ("start", "inv:ok"),
        ("stdout", "HELD instance:demo (specs/counter.qnt :: counter) in 20.6s"),
        ("start", "obs:w_ok"),
        ("stdout", "HELD witness:demo:w_ok (specs/counter.qnt :: counter) in 20.6s"),
        ("stdout", f"Wrote receipt {receipt_path}"),
        (
            "stdout",
            "Verified part 1/2 (2 check(s)) in 41.3s: 2 held, 0 violated, 0 tool error(s).",
        ),
    ]


# ---------------------------------------------------------------------------
# 6. Interruption on SIGINT / SIGTERM
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_cli_verify_interrupted_prints_completed_checks_before_message_and_exits_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """On SIGINT or SIGTERM, already-completed checks print before the interruption message."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "demo"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_ok"\n'
        ),
    )
    monkeypatch.chdir(project)
    clock = _FakeClock()
    emitted: list[tuple[str, str]] = []

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        if label == "inv:canary_ok":
            clock.advance(4.2)
            return _write_violation_out(request)

        async def interrupt_on_wait(_proc: FakeManagedProcess) -> ProcessResult:
            os.kill(os.getpid(), sig)
            await anyio.sleep_forever()
            return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

        return FakeManagedProcess(wait_handler=interrupt_on_wait)

    runtime, _pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(handle_quint),
        clock=clock,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    _install_echo_spy(
        monkeypatch,
        lambda err, text: emitted.append(("stderr" if err else "stdout", text)),
    )

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert emitted == [
        ("stdout", "HELD canary:demo:canary_ok (specs/counter.qnt :: counter) in 4.2s"),
        ("stderr", f"Error: Verification interrupted by {sig.name} during instance:demo."),
    ]
    assert "Verified " not in res.stdout
    assert "Verified " not in res.stderr


def test_cli_verify_split_interrupted_orders_stderr_and_leaves_no_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupted split run emits finished checks before the error and writes no receipt."""
    project = _make_project(
        tmp_path,
        (
            "[[verify.instances]]\n"
            'name = "demo"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 2\ninvariants = ["ok"]\n'
            'canary = "canary_vac"\nwitnesses = ["w_hang"]\n'
        ),
    )
    monkeypatch.chdir(project)
    clock = _FakeClock()

    def handle_quint(request: ProcessRequest) -> ManagedProcess:
        label = _quint_target_label(request)
        if label == "inv:canary_vac":
            clock.advance(0.25)
            _write_json_out(request, {"stage": "verifying", "status": "ok"})
            return _exit_proc(0)

        async def interrupt_on_wait(_proc: FakeManagedProcess) -> ProcessResult:
            os.kill(os.getpid(), signal.SIGTERM)
            await anyio.sleep_forever()
            return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

        return FakeManagedProcess(wait_handler=interrupt_on_wait)

    runtime, _pins = _make_runtime(
        tmp_path,
        runner=_StreamingFakeRunner(handle_quint),
        clock=clock,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    receipt_path = tmp_path / "receipts" / "part-1.json"

    res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/1", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert not receipt_path.exists()
    assert res.stdout == ""
    violated_idx = res.stderr.index(
        "VIOLATED canary:demo:canary_vac (specs/counter.qnt :: counter) in 0.2s"
    )
    skipped_idx = res.stderr.index("SKIPPED instance:demo (specs/counter.qnt :: counter)\n")
    error_idx = res.stderr.index(
        "Error: Verification interrupted by SIGTERM during witness:demo:w_hang."
    )
    assert violated_idx < skipped_idx < error_idx
    assert "Verified " not in res.stderr
