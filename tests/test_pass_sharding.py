# Copyright 2026 Steven Cutting
"""Offline tests for instance pass sharding, planning, mutants, and receipt join."""

import gzip
import hashlib
import io
import json
import re
import tarfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.mutants as mutants_module
from smolquint.config import CONFIG_FILENAME, VerifyInstanceConfig, load_config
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
    compute_config_hash,
    join_verify_receipts,
    load_verify_receipt,
    plan_verify_checks,
    select_verify_part,
)
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    VerifyCheckKind,
    VerifyOutcome,
    VerifyToolchain,
    instance_check_id,
    instance_check_spec,
    instance_pass_shards,
    instance_shard_check_id,
    partition_instance_invariants,
    verify_instance_checks,
)
from smolquint.workflows import Runtime, run_verify

NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]
EXPECTED_THREE_SHARDS = 3
EXPECTED_FIVE_CHECKS = 5
EXPECTED_SEVEN_CHECKS = 7
EXPECTED_TEN_SHARDS = 10
EXPECTED_THIRTY_SIX_INVS = 36

SHARDED_SPEC = (
    "module counter {\n"
    "  var count: int\n"
    "  action init = { count' = 0 }\n"
    "  action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
    "  val inv1 = count >= 0\n"
    "  val inv2 = count <= 3\n"
    "  val inv3 = count >= -1\n"
    "  val inv4 = count <= 4\n"
    "  val inv5 = count >= -2\n"
    "  val canary_moves = count < 1\n"
    "  val reached_one = count == 1\n"
    "}\n"
)

MUTANT_INV2_PATCH = (
    "# property: inv2\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -3,2 +3,2 @@\n"
    "   action init = { count' = 0 }\n"
    "-  action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
    "+  action step = { if (count < 3) { count' = count + 2 } else { count' = 3 } }\n"
)

MUTANT_INV3_PATCH = (
    "# property: inv3\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -3,2 +3,2 @@\n"
    "-  action init = { count' = 0 }\n"
    "+  action init = { count' = -5 }\n"
    "   action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
)


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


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
    ljre = _build_archive({"jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)})
    djre = _build_archive(
        {"jdk-21.0.13.1+2-jre/Contents/Home/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)}
    )
    apal = _build_archive(
        {
            "apalache/bin/apalache-mc": (b"#!/bin/sh\nexit 0\n", 0o755),
            "apalache/lib/apalache.jar": (b"fake-jar", 0o644),
        }
    )
    evaluator = _build_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    eval_sha = hashlib.sha256(evaluator).hexdigest()
    quint_bytes = b"#!/bin/sh\n# fake quint\n"
    quint_sha = hashlib.sha256(quint_bytes).hexdigest()
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={
            Platform.LINUX_X86_64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/quint-linux",
                sha256=quint_sha,
                filename="quint-linux-amd64",
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/quint-darwin",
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
        pins.evaluator_for(Platform.LINUX_X86_64).url: evaluator,
        pins.evaluator_for(Platform.DARWIN_ARM64).url: evaluator,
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


def _default_sharded_typecheck_ir(spec_path: Path) -> dict[str, object]:
    """Minimal valid Quint 0.35 `typecheck --out` IR declaring sharded counter invariants."""
    declarations: list[dict[str, object]] = [
        {
            "id": idx + 2,
            "kind": "def",
            "name": f"inv{idx}",
            "qualifier": "val",
            "expr": {"id": idx + 20, "kind": "bool", "value": True},
        }
        for idx in range(1, 6)
    ]
    ids_by_name = {f"inv{idx}": idx + 2 for idx in range(1, 6)}
    table: dict[str, object] = {}
    text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    next_id = 100
    for probe_name, prop_name in re.findall(r"\bdef\s+(smolquint_probe_\d+)\s*=\s*([\w:]+)", text):
        if prop_name in ids_by_name:
            expr_id = next_id + 1
            declarations.append(
                {
                    "id": next_id,
                    "kind": "def",
                    "name": probe_name,
                    "qualifier": "def",
                    "expr": {"id": expr_id, "kind": "name", "name": prop_name},
                }
            )
            table[str(expr_id)] = {
                "id": ids_by_name[prop_name],
                "kind": "def",
                "name": prop_name,
                "depth": 0,
            }
            next_id += 2
    return {
        "stage": "typechecking",
        "warnings": [],
        "modules": [{"id": 1, "name": "counter", "declarations": declarations}],
        "table": table,
        "types": {},
        "effects": {},
        "errors": [],
    }


class _ShardVerifyFakeRunner(FakeProcessRunner):
    """Fake async runner handling Apalache server + Quint verify invocations."""

    def __init__(
        self,
        quint_handler: Callable[[ProcessRequest], ProcessResult | ManagedProcess] | None = None,
    ) -> None:
        self._quint_handler = quint_handler
        self.quint_calls: list[ProcessRequest] = []
        super().__init__(handler=self._dispatch_run, start_handler=self._dispatch_start)

    def _dispatch_run(self, request: ProcessRequest) -> ProcessResult:
        if len(request.argv) > 1 and request.argv[1] == "typecheck":
            _write_json_out(request, _default_sharded_typecheck_ir(Path(request.argv[-1])))
        return ProcessResult(returncode=0, stdout="", stderr="")

    def _dispatch_start(self, request: ProcessRequest) -> ManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(_extract_flag(request.argv, "--port="))
            return FakeManagedProcess(owned_ports={port})
        self.quint_calls.append(request)
        if self._quint_handler is not None:
            handled = self._quint_handler(request)
            if isinstance(handled, ProcessResult):
                return FakeManagedProcess(exit_result=handled)
            return handled
        return FakeManagedProcess(exit_result=_default_passing_quint_handler(request))


def _default_passing_quint_handler(request: ProcessRequest) -> ProcessResult:
    """Make instance shards hold, canaries violate, witnesses observe, and mutants violate."""
    obs = next(
        (a.removeprefix("--observation=") for a in request.argv if a.startswith("--observation=")),
        "",
    )
    if obs:
        _write_json_out(
            request,
            {"stage": "verifying", "status": "observed", "reached": [obs]},
        )
        return ProcessResult(returncode=0, stdout="", stderr="")
    inv = _extract_flag(request.argv, "--invariant=")
    is_mutant_copy = "smolquint-mutant-" in request.argv[-1]
    if inv.startswith("canary_") or is_mutant_copy:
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


def _make_runtime(
    tmp_path: Path,
    *,
    pins: PinSet | None = None,
    payloads: dict[str, bytes] | None = None,
    runner: _ShardVerifyFakeRunner | None = None,
) -> tuple[Runtime, _ShardVerifyFakeRunner]:
    if pins is None or payloads is None:
        pins, payloads = _test_pin_set()
    active_runner = _ShardVerifyFakeRunner() if runner is None else runner
    rt = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader(payloads),
        process_runner=active_runner,
        pins=pins,
        port_allocator=FakePortAllocator(start=45_000),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    return rt, active_runner


def _make_sharded_project(
    root: Path,
    *,
    shards: int | None = 3,
    invariants: tuple[str, ...] = ("inv1", "inv2", "inv3", "inv4", "inv5"),
    include_mutants: bool = True,
) -> Path:
    """Create a synthetic project with a single verify instance and optional sharding/mutants."""
    (root / "specs").mkdir(parents=True, exist_ok=True)
    (root / "mutants").mkdir(parents=True, exist_ok=True)
    (root / "specs" / "counter.qnt").write_text(SHARDED_SPEC, encoding="utf-8")
    (root / "mutants" / "mut_inv2.patch").write_text(MUTANT_INV2_PATCH, encoding="utf-8")
    (root / "mutants" / "mut_inv3.patch").write_text(MUTANT_INV3_PATCH, encoding="utf-8")
    inv_toml = ", ".join(f'"{name}"' for name in invariants)
    shard_line = "" if shards is None else f"pass_shards = {shards}\n"
    mutants_toml = (
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_inv2"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_inv2.patch"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_inv3"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_inv3.patch"\n'
        if include_mutants
        else ""
    )
    (root / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "alpha"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        f"invariants = [{inv_toml}]\n"
        f"{shard_line}"
        'canary = "canary_moves"\n'
        'witnesses = ["reached_one"]\n'
        f"{mutants_toml}",
        encoding="utf-8",
    )
    return root


def _make_fake_toolchain(tmp_path: Path) -> VerifyToolchain:
    return VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=tmp_path / "quint-home",
        java_bin_dir=tmp_path / "jre-bin",
        apalache_mc=tmp_path / "apalache-mc",
        apalache_version="0.62.4",
    )


# ---------------------------------------------------------------------------
# 1. Round-robin partitioning and shard check IDs
# ---------------------------------------------------------------------------


def test_partition_instance_invariants_round_robin_in_configured_order() -> None:
    """Invariants are assigned round-robin (`invariants[k - 1 :: n]`) with exact coverage."""
    five = ("inv1", "inv2", "inv3", "inv4", "inv5")
    assert partition_instance_invariants(five, 1) == (five,)
    assert partition_instance_invariants(five, 2) == (("inv1", "inv3", "inv5"), ("inv2", "inv4"))
    assert partition_instance_invariants(five, 3) == (
        ("inv1", "inv4"),
        ("inv2", "inv5"),
        ("inv3",),
    )
    assert partition_instance_invariants(five, 5) == tuple((inv,) for inv in five)

    thirty_six = tuple(f"P{idx:02d}" for idx in range(1, EXPECTED_THIRTY_SIX_INVS + 1))
    ten_shards = partition_instance_invariants(thirty_six, EXPECTED_TEN_SHARDS)
    assert len(ten_shards) == EXPECTED_TEN_SHARDS
    assert tuple(len(shard) for shard in ten_shards) == (4, 4, 4, 4, 4, 4, 3, 3, 3, 3)
    assert ten_shards[0] == ("P01", "P11", "P21", "P31")
    flattened = [inv for shard in ten_shards for inv in shard]
    assert len(flattened) == len(set(flattened)) == EXPECTED_THIRTY_SIX_INVS
    assert set(flattened) == set(thirty_six)

    for bad_shards in (0, -1, len(five) + 1):
        with pytest.raises(ValueError, match="pass_shards"):
            partition_instance_invariants(five, bad_shards)


def test_instance_shard_check_id_preserves_unsharded_and_sorts_numerically() -> None:
    """Unsharded ID is `instance:<name>`; multi-shard IDs zero-pad to `len(str(n))`."""
    assert instance_shard_check_id("alpha", shard_index=1, shard_count=1) == instance_check_id(
        "alpha"
    )
    assert instance_shard_check_id("alpha", shard_index=1, shard_count=1) == "instance:alpha"

    four_ids = [
        instance_shard_check_id("alpha", shard_index=idx, shard_count=4) for idx in range(1, 5)
    ]
    assert four_ids == [
        "instance:alpha:shard-1-of-4",
        "instance:alpha:shard-2-of-4",
        "instance:alpha:shard-3-of-4",
        "instance:alpha:shard-4-of-4",
    ]
    assert sorted(four_ids) == four_ids

    ten_ids = [
        instance_shard_check_id("pachinko_walk", shard_index=idx, shard_count=10)
        for idx in range(1, 11)
    ]
    assert ten_ids == [
        "instance:pachinko_walk:shard-01-of-10",
        "instance:pachinko_walk:shard-02-of-10",
        "instance:pachinko_walk:shard-03-of-10",
        "instance:pachinko_walk:shard-04-of-10",
        "instance:pachinko_walk:shard-05-of-10",
        "instance:pachinko_walk:shard-06-of-10",
        "instance:pachinko_walk:shard-07-of-10",
        "instance:pachinko_walk:shard-08-of-10",
        "instance:pachinko_walk:shard-09-of-10",
        "instance:pachinko_walk:shard-10-of-10",
    ]
    assert sorted(ten_ids) == ten_ids
    assert ten_ids[1] < ten_ids[9]

    for shard_index, shard_count in ((1, 0), (0, 3), (4, 3)):
        with pytest.raises(ValueError, match="shard"):
            instance_shard_check_id("alpha", shard_index=shard_index, shard_count=shard_count)


# ---------------------------------------------------------------------------
# 2. Instance pass execution (unsharded parity + sharded execution)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_unsharded_instance_omitted_and_one_preserve_exact_id_and_run(
    tmp_path: Path,
) -> None:
    """Omitting `pass_shards` or setting `1` keeps exact existing check ID and run."""
    proj_omitted = _make_sharded_project(tmp_path / "omitted", shards=None, include_mutants=False)
    proj_one = _make_sharded_project(tmp_path / "one", shards=1, include_mutants=False)

    rt_a, runner_a = _make_runtime(tmp_path / "rt-a")
    rt_b, runner_b = _make_runtime(tmp_path / "rt-b")
    rep_a = await run_verify(proj_omitted, rt_a)
    rep_b = await run_verify(proj_one, rt_b)

    assert [c.check_id for c in rep_a.checks] == [
        "canary:alpha:canary_moves",
        "instance:alpha",
        "witness:alpha:reached_one",
    ]
    assert [c.check_id for c in rep_b.checks] == [c.check_id for c in rep_a.checks]
    assert rep_a.checks[1].invariants == ("inv1", "inv2", "inv3", "inv4", "inv5")
    assert rep_b.checks[1].invariants == rep_a.checks[1].invariants
    expected_flag = "inv1,inv2,inv3,inv4,inv5"
    assert _extract_flag(runner_a.quint_calls[0].argv, "--invariant=") == "canary_moves"
    assert _extract_flag(runner_b.quint_calls[0].argv, "--invariant=") == "canary_moves"
    assert _extract_flag(runner_a.quint_calls[1].argv, "--invariant=") == expected_flag
    assert _extract_flag(runner_b.quint_calls[1].argv, "--invariant=") == expected_flag


@pytest.mark.anyio
async def test_verify_instance_checks_runs_canary_before_each_shard_and_witnesses(
    tmp_path: Path,
) -> None:
    """`verify_instance_checks` runs canary before all `n` pass shards, then witnesses."""
    project = _make_sharded_project(tmp_path / "proj", shards=3, include_mutants=False)
    inst = load_config(project).verify.instances[0]
    expected_shards = instance_pass_shards(inst)
    assert [s.check_id for s in expected_shards] == [
        "instance:alpha:shard-1-of-3",
        "instance:alpha:shard-2-of-3",
        "instance:alpha:shard-3-of-3",
    ]
    runner = _ShardVerifyFakeRunner()

    results = await verify_instance_checks(
        toolchain=_make_fake_toolchain(tmp_path),
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=FakePortAllocator(start=46_000),
    )

    assert len(results) == EXPECTED_FIVE_CHECKS
    assert results[0].kind is VerifyCheckKind.CANARY
    assert results[0].check_id == "canary:alpha:canary_moves"
    shard_results = results[1 : 1 + EXPECTED_THREE_SHARDS]
    assert [r.check_id for r in shard_results] == [
        "instance:alpha:shard-1-of-3",
        "instance:alpha:shard-2-of-3",
        "instance:alpha:shard-3-of-3",
    ]
    assert [r.invariants for r in shard_results] == [
        ("inv1", "inv4"),
        ("inv2", "inv5"),
        ("inv3",),
    ]
    assert all(r.kind is VerifyCheckKind.INSTANCE and r.instance == "alpha" for r in shard_results)
    assert all(r.target is None and r.outcome is VerifyOutcome.HELD for r in shard_results)
    assert _extract_flag(runner.quint_calls[0].argv, "--invariant=") == "canary_moves"
    assert [
        _extract_flag(call.argv, "--invariant=")
        for call in runner.quint_calls[1 : 1 + EXPECTED_THREE_SHARDS]
    ] == ["inv1,inv4", "inv2,inv5", "inv3"]
    assert results[4].kind is VerifyCheckKind.WITNESS
    assert _extract_flag(runner.quint_calls[4].argv, "--observation=") == "reached_one"


def test_cli_verify_sharded_violation_reports_failing_shard_and_check_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing shard reports its shard ID, only its invariants, and total check count."""
    project = _make_sharded_project(tmp_path / "proj", shards=3, include_mutants=False)

    def fail_shard_two(request: ProcessRequest) -> ProcessResult:
        if any(arg == "--invariant=inv2,inv5" for arg in request.argv):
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
        return _default_passing_quint_handler(request)

    rt, _ = _make_runtime(tmp_path, runner=_ShardVerifyFakeRunner(fail_shard_two))
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt)

    res = _cli_runner().invoke(cli_module.app, ["verify"], prog_name="smolquint")
    assert res.exit_code == VERIFY_EXIT_VIOLATION
    assert "HELD instance:alpha:shard-1-of-3" in res.stdout
    assert "HELD instance:alpha:shard-3-of-3" in res.stdout
    assert "VIOLATED instance:alpha:shard-2-of-3" in res.stderr
    assert "invariants: inv2, inv5" in res.stderr
    assert "inv1" not in res.stderr
    assert re.search(
        r"Verified 5 check\(s\) in \d+\.\ds: 4 held, 1 violated, 0 tool error\(s\)\.",
        res.stderr,
    )


@pytest.mark.parametrize(
    ("canary_mode", "expected_exit", "expected_outcome_label"),
    [
        ("violated", VERIFY_EXIT_VIOLATION, "violated"),
        ("tool_error", VERIFY_EXIT_TOOL_ERROR, "tool_error"),
    ],
)
def test_failed_canary_skips_all_pass_shards_while_witnesses_and_mutants_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    canary_mode: str,
    expected_exit: int,
    expected_outcome_label: str,
) -> None:
    """When a canary fails (violated or tool_error), every shard is skipped; witness/mutant run."""
    project = _make_sharded_project(tmp_path / "proj", shards=3, include_mutants=True)

    def handle(request: ProcessRequest) -> ProcessResult:
        if any(arg == "--invariant=canary_moves" for arg in request.argv):
            if canary_mode == "violated":
                _write_json_out(request, {"stage": "verifying", "status": "ok"})
                return ProcessResult(returncode=0, stdout="", stderr="")
            _write_json_out(request, {"stage": "typechecking", "message": "bad canary"})
            return ProcessResult(returncode=1, stdout="", stderr="")
        if any(arg.startswith("--invariant=inv") for arg in request.argv) and (
            "smolquint-mutant-" not in request.argv[-1]
        ):
            msg = f"shard pass should have been skipped: {request.argv!r}"
            raise AssertionError(msg)
        return _default_passing_quint_handler(request)

    receipt_path = tmp_path / "unsplit.json"
    cli_rt, runner = _make_runtime(tmp_path / "cli-rt", runner=_ShardVerifyFakeRunner(handle))
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: cli_rt)
    cli_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )

    assert cli_res.exit_code == expected_exit
    # Only canary (1) + witness (1) + mutants (2) = 4 quint calls; all 3 shards skipped.
    expected_executed_calls = 4
    assert len(runner.quint_calls) == expected_executed_calls
    loaded = load_verify_receipt(receipt_path)
    skipped_checks = [c for c in loaded.checks if c.outcome is VerifyOutcome.SKIPPED]
    assert [c.check_id for c in skipped_checks] == [
        "instance:alpha:shard-1-of-3",
        "instance:alpha:shard-2-of-3",
        "instance:alpha:shard-3-of-3",
    ]
    assert [c.invariants for c in skipped_checks] == [
        ("inv1", "inv4"),
        ("inv2", "inv5"),
        ("inv3",),
    ]
    expected_detail = f"skipped: canary 'canary_moves' did not hold ({expected_outcome_label})"
    for item in skipped_checks:
        assert item.kind is VerifyCheckKind.INSTANCE
        assert item.raw_status is None
        assert item.target is None
        assert item.returncode is None
        assert item.port is None
        assert item.attempts == 0
        assert item.has_trace is False
        assert item.witness_reached is None
        assert item.detail == expected_detail

    assert [c.check_id for c in loaded.checks if c.outcome is VerifyOutcome.HELD] == [
        "witness:alpha:reached_one",
        "mutant:alpha:mut_inv2",
        "mutant:alpha:mut_inv3",
    ]
    assert "HELD witness:alpha:reached_one" in cli_res.stdout
    assert "HELD mutant:alpha:mut_inv2" in cli_res.stdout
    assert "HELD mutant:alpha:mut_inv3" in cli_res.stdout
    for shard_idx in (1, 2, 3):
        assert f"SKIPPED instance:alpha:shard-{shard_idx}-of-3" in cli_res.stderr
    assert f"  {expected_detail}" in cli_res.stderr
    assert ", 3 skipped." in cli_res.stderr


# ---------------------------------------------------------------------------
# 3. Mutant attachment against logical instance and full invariant list
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_mutants_validate_against_full_invariants_and_do_not_inherit_sharding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutants on a sharded instance validate against all invariants and run as single-prop."""
    project = _make_sharded_project(tmp_path / "proj", shards=3, include_mutants=True)
    config = load_config(project)
    inst = config.verify.instances[0]
    assert inst.pass_shards == EXPECTED_THREE_SHARDS

    seen_mutant_instances: list[VerifyInstanceConfig] = []

    def spy_instance_check_spec(
        target_inst: VerifyInstanceConfig,
        *,
        check_id: str | None = None,
        invariants: tuple[str, ...] | None = None,
    ) -> object:
        seen_mutant_instances.append(target_inst)
        return instance_check_spec(target_inst, check_id=check_id, invariants=invariants)

    monkeypatch.setattr(mutants_module, "instance_check_spec", spy_instance_check_spec)

    rt, runner = _make_runtime(tmp_path)
    rep = await run_verify(project, rt)
    assert rep.exit_code == VERIFY_EXIT_OK
    assert len(rep.checks) == EXPECTED_SEVEN_CHECKS
    assert [m_inst.pass_shards for m_inst in seen_mutant_instances] == [1, 1]

    mutant_results = [c for c in rep.checks if c.kind is VerifyCheckKind.MUTANT]
    assert [
        (m.check_id, m.instance, m.target, m.invariants, m.outcome) for m in mutant_results
    ] == [
        ("mutant:alpha:mut_inv2", "alpha", "inv2", ("inv2",), VerifyOutcome.HELD),
        ("mutant:alpha:mut_inv3", "alpha", "inv3", ("inv3",), VerifyOutcome.HELD),
    ]
    # Three shard runs + canary + witness + two single-property mutant runs.
    assert len(runner.quint_calls) == EXPECTED_SEVEN_CHECKS
    assert _extract_flag(runner.quint_calls[-2].argv, "--invariant=") == "inv2"
    assert _extract_flag(runner.quint_calls[-1].argv, "--invariant=") == "inv3"

    # A mutant naming an invariant absent from the sharded instance fails with TOOL_ERROR.
    bad_patch = project / "mutants" / "bad_prop.patch"
    bad_patch.write_text(
        MUTANT_INV2_PATCH.replace("# property: inv2", "# property: unknown_inv"),
        encoding="utf-8",
    )
    bad_mutant = replace(
        config.verify.mutants[0],
        name="bad_prop",
        patch=Path("mutants/bad_prop.patch"),
    )
    bad_res = await verify_mutant(
        toolchain=_make_fake_toolchain(tmp_path),
        project_root=project,
        instance=inst,
        mutant=bad_mutant,
        runner=_ShardVerifyFakeRunner(),
        port_allocator=FakePortAllocator(start=47_000),
        patch_applier=FakePatchApplier(),
        configured_specs=config.specs,
    )
    assert bad_res.outcome is VerifyOutcome.TOOL_ERROR
    assert "unknown_inv" in (bad_res.detail or "")
    assert "inv5" in (bad_res.detail or "")


# ---------------------------------------------------------------------------
# 4. Planner, config_hash, split execution, and offline join
# ---------------------------------------------------------------------------


def test_plan_and_select_verify_part_spread_ten_pass_shards_in_numeric_order(
    tmp_path: Path,
) -> None:
    """`plan_verify_checks` sorts 10+ shards numerically and spreads them evenly across parts."""
    twelve_invs = tuple(f"p{idx:02d}" for idx in range(1, 13))
    inv_toml = ", ".join(f'"{name}"' for name in twelve_invs)
    project = tmp_path / "proj"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text(SHARDED_SPEC, encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "big"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        f"invariants = [{inv_toml}]\n"
        "pass_shards = 10\n"
        'canary = "canary_moves"\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "small"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        'invariants = ["inv1"]\n'
        'canary = "canary_moves"\n',
        encoding="utf-8",
    )

    cfg = load_config(project)
    planned = plan_verify_checks(cfg)
    big_planned = [
        c for c in planned if c.kind is VerifyCheckKind.INSTANCE and c.instance.name == "big"
    ]
    small_planned = [
        c for c in planned if c.kind is VerifyCheckKind.INSTANCE and c.instance.name == "small"
    ]

    assert len(big_planned) == EXPECTED_TEN_SHARDS
    assert [c.invariants for c in big_planned] == list(
        partition_instance_invariants(twelve_invs, EXPECTED_TEN_SHARDS)
    )
    assert [c.check_id for c in big_planned] == [
        "instance:big:shard-01-of-10",
        "instance:big:shard-02-of-10",
        "instance:big:shard-03-of-10",
        "instance:big:shard-04-of-10",
        "instance:big:shard-05-of-10",
        "instance:big:shard-06-of-10",
        "instance:big:shard-07-of-10",
        "instance:big:shard-08-of-10",
        "instance:big:shard-09-of-10",
        "instance:big:shard-10-of-10",
    ]
    assert [c.check_id for c in small_planned] == ["instance:small"]
    assert small_planned[0].invariants == ("inv1",)

    slices = [select_verify_part(planned, VerifyPart(index=i, total=4)) for i in range(1, 5)]
    sizes = [len(s) for s in slices]
    assert max(sizes) - min(sizes) <= 1
    combined_ids = [c.check_id for s in slices for c in s]
    assert len(combined_ids) == len(set(combined_ids)) == len(planned)


def test_config_hash_unchanged_without_pass_shards_and_sensitive_when_sharded(
    tmp_path: Path,
) -> None:
    """Unsharded configs keep exact `config_hash`; sharded configs hash `pass_shards` + order."""
    invs = ("inv1", "inv2", "inv3", "inv4", "inv5")
    reordered = ("inv2", "inv1", "inv3", "inv4", "inv5")

    omitted = load_config(
        _make_sharded_project(tmp_path / "omitted", shards=None, invariants=invs)
    )
    one = load_config(_make_sharded_project(tmp_path / "one", shards=1, invariants=invs))
    one_reordered = load_config(
        _make_sharded_project(tmp_path / "one_reordered", shards=1, invariants=reordered)
    )
    two = load_config(_make_sharded_project(tmp_path / "two", shards=2, invariants=invs))
    two_reordered = load_config(
        _make_sharded_project(tmp_path / "two_reordered", shards=2, invariants=reordered)
    )
    three = load_config(_make_sharded_project(tmp_path / "three", shards=3, invariants=invs))

    assert compute_config_hash(omitted) == compute_config_hash(one)
    assert compute_config_hash(omitted) == compute_config_hash(one_reordered)
    assert compute_config_hash(two) != compute_config_hash(omitted)
    assert compute_config_hash(two) != compute_config_hash(three)
    assert compute_config_hash(two) != compute_config_hash(two_reordered)


@pytest.mark.anyio
async def test_split_and_unsplit_receipts_join_and_catch_shard_tampering(tmp_path: Path) -> None:
    """Split and unsplit runs with shards join cleanly and fail on missing/tampered shards."""
    project = _make_sharded_project(tmp_path / "proj", shards=3, include_mutants=True)
    pins, payloads = _test_pin_set()

    # 1. Split across 3 parts and join -> exits 0, schema_version unchanged (1).
    part_paths = [tmp_path / f"part-{i}.json" for i in range(1, 4)]
    for idx, receipt_path in enumerate(part_paths, start=1):
        rt, _ = _make_runtime(tmp_path / f"rt-{idx}", pins=pins, payloads=payloads)
        rep = await run_verify(
            project,
            rt,
            part=VerifyPart(index=idx, total=3),
            receipt_path=receipt_path,
        )
        assert rep.exit_code == VERIFY_EXIT_OK
        loaded = load_verify_receipt(receipt_path)
        assert loaded.schema_version == RECEIPT_SCHEMA_VERSION

    joined = join_verify_receipts(project, part_paths, pins=pins)
    assert joined.exit_code == VERIFY_EXIT_OK
    assert joined.issues == ()
    assert joined.expected_check_count == EXPECTED_SEVEN_CHECKS
    assert joined.held_count == EXPECTED_SEVEN_CHECKS

    # 2. Unsplit run with `--receipt` writes shard checks that also join cleanly.
    unsplit_receipt = tmp_path / "unsplit.json"
    rt_unsplit, _ = _make_runtime(tmp_path / "rt-unsplit", pins=pins, payloads=payloads)
    unsplit_rep = await run_verify(project, rt_unsplit, receipt_path=unsplit_receipt)
    assert unsplit_rep.exit_code == VERIFY_EXIT_OK
    unsplit_join = join_verify_receipts(project, [unsplit_receipt], pins=pins)
    assert unsplit_join.exit_code == VERIFY_EXIT_OK
    assert unsplit_join.expected_check_count == EXPECTED_SEVEN_CHECKS

    # 3. Missing shard check fails join with exit 3.
    d1 = json.loads(part_paths[0].read_text(encoding="utf-8"))
    dropped_shard = next(c for c in d1["checks"] if c["kind"] == "instance")
    d1["checks"] = [c for c in d1["checks"] if c["check_id"] != dropped_shard["check_id"]]
    missing_path = tmp_path / "part-1-missing-shard.json"
    missing_path.write_text(json.dumps(d1), encoding="utf-8")
    missing_join = join_verify_receipts(
        project, [missing_path, part_paths[1], part_paths[2]], pins=pins
    )
    assert missing_join.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any(f"Missing check: {dropped_shard['check_id']}" in msg for msg in missing_join.issues)

    # 4. Tampered shard invariants (full list or another shard's subset) fails join with exit 3.
    for label, bogus_invs in (
        ("full", ["inv1", "inv2", "inv3", "inv4", "inv5"]),
        ("other-shard", ["inv2", "inv5"]),
    ):
        d1_tampered = json.loads(part_paths[0].read_text(encoding="utf-8"))
        for check in d1_tampered["checks"]:
            if check["kind"] == "instance":
                check["invariants"] = bogus_invs
        tampered_path = tmp_path / f"part-1-tampered-{label}.json"
        tampered_path.write_text(json.dumps(d1_tampered), encoding="utf-8")
        tampered_join = join_verify_receipts(
            project, [tampered_path, part_paths[1], part_paths[2]], pins=pins
        )
        assert tampered_join.exit_code == VERIFY_EXIT_TOOL_ERROR
        assert any("metadata" in msg.lower() for msg in tampered_join.issues)

    # 5. Reordering invariants in smolquint.toml after split run fails join via config_hash.
    reordered_project = _make_sharded_project(
        tmp_path / "proj-reordered",
        shards=3,
        invariants=("inv2", "inv1", "inv3", "inv4", "inv5"),
        include_mutants=True,
    )
    reordered_join = join_verify_receipts(reordered_project, part_paths, pins=pins)
    assert reordered_join.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Config mismatch" in msg for msg in reordered_join.issues)


@pytest.mark.anyio
async def test_split_verify_join_exits_one_when_one_shard_is_violated(tmp_path: Path) -> None:
    """Complete consistent split receipts with one violated shard exit 1 on join."""
    project = _make_sharded_project(tmp_path / "proj", shards=3, include_mutants=False)
    pins, payloads = _test_pin_set()

    def violate_shard_three(request: ProcessRequest) -> ProcessResult:
        if any(arg == "--invariant=inv3" for arg in request.argv):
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
        return _default_passing_quint_handler(request)

    part_paths = [tmp_path / f"vpart-{i}.json" for i in range(1, 3)]
    for idx, receipt_path in enumerate(part_paths, start=1):
        rt, _ = _make_runtime(
            tmp_path / f"vrt-{idx}",
            pins=pins,
            payloads=payloads,
            runner=_ShardVerifyFakeRunner(violate_shard_three),
        )
        await run_verify(
            project,
            rt,
            part=VerifyPart(index=idx, total=2),
            receipt_path=receipt_path,
        )

    joined = join_verify_receipts(project, part_paths, pins=pins)
    assert joined.exit_code == VERIFY_EXIT_VIOLATION
    assert joined.issues == ()
    assert joined.violated_count == 1
    assert joined.held_count == EXPECTED_FIVE_CHECKS - 1
