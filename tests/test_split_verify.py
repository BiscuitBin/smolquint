# Copyright 2026 Steven Cutting
"""Offline tests for split `smolquint verify --part N/M`, receipts, and `verify join`."""

import gzip
import hashlib
import io
import json
import os
import re
import signal
import sys
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.split as split_module
import smolquint.workflows as workflows_module
from smolquint.command import CommandCancelledError
from smolquint.config import CONFIG_FILENAME, load_config
from smolquint.errors import (
    ConfigError,
    MutantPreflightError,
    ReceiptError,
    UnsupportedPlatformError,
)
from smolquint.fakes import (
    FakeDownloader,
    FakeManagedProcess,
    FakePatchApplier,
    FakePortAllocator,
    FakeProcessRunner,
)
from smolquint.mutants import UnifiedDiffPatchApplier, discover_spec_files
from smolquint.pins import SHIPPED_PINS, ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import AnyioProcessRunner, ManagedProcess, ProcessRequest, ProcessResult
from smolquint.split import (
    RECEIPT_SCHEMA_VERSION,
    PinSetSummary,
    ReceiptIdentity,
    VerifyPart,
    VerifyReceipt,
    build_verify_receipt,
    compute_config_hash,
    compute_pin_set_hash,
    join_verify_receipts,
    load_verify_receipt,
    parse_verify_part,
    plan_verify_checks,
    select_verify_part,
    validate_receipt_output_path,
    write_verify_receipt,
)
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyReport,
)
from smolquint.workflows import Runtime, run_verify, run_verify_join

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]
USAGE_ERROR = 2
EXPECTED_EIGHT_CHECKS = 8
EXPECTED_THREE_PARTS = 3
EXPECTED_FOUR_PARTS = 4
EXPECTED_TWO_PARTS = 2

COUNTER_SPEC = (
    "module counter {\n"
    "  var count: int\n"
    "  action init = { count' = 0 }\n"
    "  action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
    "  val non_negative = count >= 0\n"
    "  val bounded_ok = count >= 0 and count <= 3\n"
    "  val canary_moves = count < 1\n"
    "  val reached_one = count == 1\n"
    "  val reached_three = count == 3\n"
    "}\n"
)

MUTANT_PATCH_A = (
    "# property: bounded_ok\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -3,2 +3,2 @@\n"
    "   action init = { count' = 0 }\n"
    "-  action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
    "+  action step = { if (count < 3) { count' = count + 2 } else { count' = 3 } }\n"
)

MUTANT_PATCH_B = (
    "# property: non_negative\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -3,2 +3,2 @@\n"
    "-  action init = { count' = 0 }\n"
    "+  action init = { count' = -1 }\n"
    "   action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
)

FULL_VERIFY_TOML = (
    "[[verify.instances]]\n"
    'name = "alpha"\n'
    'spec = "specs/counter.qnt"\n'
    'main = "counter"\n'
    'init = "init"\n'
    'step = "step"\n'
    "max_steps = 5\n"
    'invariants = ["non_negative", "bounded_ok"]\n'
    'canary = "canary_moves"\n'
    'witnesses = ["reached_one", "reached_three"]\n'
    "\n"
    "[[verify.instances]]\n"
    'name = "beta"\n'
    'spec = "specs/counter.qnt"\n'
    'main = "counter"\n'
    'init = "init"\n'
    'step = "step"\n'
    "max_steps = 4\n"
    'invariants = ["non_negative"]\n'
    'canary = "canary_moves"\n'
    "\n"
    "[[verify.mutants]]\n"
    'name = "mut_a"\n'
    'instance = "alpha"\n'
    'patch = "mutants/mut_a.patch"\n'
    "\n"
    "[[verify.mutants]]\n"
    'name = "mut_b"\n'
    'instance = "beta"\n'
    'patch = "mutants/mut_b.patch"\n'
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


def _test_pin_set(*, quint_version: str = "0.35.0") -> tuple[PinSet, dict[str, bytes]]:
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
    quint_bytes = f"#!/bin/sh\n# fake quint {quint_version}\n".encode()
    quint_sha = hashlib.sha256(quint_bytes).hexdigest()
    pins = PinSet.create(
        quint_version=quint_version,
        quint={
            Platform.LINUX_X86_64: ArtifactPin(
                name="quint",
                version=quint_version,
                platform=Platform.LINUX_X86_64,
                url=f"https://example.invalid/quint-{quint_version}-linux",
                sha256=quint_sha,
                filename="quint-linux-amd64",
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="quint",
                version=quint_version,
                platform=Platform.DARWIN_ARM64,
                url=f"https://example.invalid/quint-{quint_version}-darwin",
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


def _make_full_project(root: Path, verify_toml: str = FULL_VERIFY_TOML) -> Path:
    (root / "specs").mkdir(parents=True, exist_ok=True)
    (root / "mutants").mkdir(parents=True, exist_ok=True)
    (root / "specs" / "counter.qnt").write_text(COUNTER_SPEC, encoding="utf-8")
    (root / "mutants" / "mut_a.patch").write_text(MUTANT_PATCH_A, encoding="utf-8")
    (root / "mutants" / "mut_b.patch").write_text(MUTANT_PATCH_B, encoding="utf-8")
    (root / CONFIG_FILENAME).write_text(
        f'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n{verify_toml}',
        encoding="utf-8",
    )
    return root


def _extract_flag(argv: tuple[str, ...], prefix: str) -> str:
    for arg in argv:
        if arg.startswith(prefix):
            return arg.removeprefix(prefix)
    msg = f"flag {prefix!r} not found in {argv!r}"
    raise AssertionError(msg)


def _write_json_out(request: ProcessRequest, payload: dict[str, object]) -> None:
    out_path = Path(_extract_flag(request.argv, "--out="))
    out_path.write_text(json.dumps(payload), encoding="utf-8")


def _default_split_typecheck_ir(spec_path: Path) -> dict[str, object]:
    """Minimal valid Quint 0.35 `typecheck --out` IR declaring split-verify counter properties."""
    text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    probes = re.findall(r"\bdef\s+(smolquint_probe_\d+)\s*=\s*([\w:]+)", text)
    modules: list[dict[str, object]] = []
    table: dict[str, object] = {}
    next_id = 100
    for idx, mod_name in enumerate(("counter", "real_a", "real_b")):
        base = idx * 10
        decls: list[dict[str, object]] = [
            {
                "id": base + 2,
                "kind": "def",
                "name": "non_negative",
                "qualifier": "val",
                "expr": {"id": base + 3, "kind": "bool", "value": True},
            },
            {
                "id": base + 4,
                "kind": "def",
                "name": "bounded_ok",
                "qualifier": "val",
                "expr": {"id": base + 5, "kind": "bool", "value": True},
            },
        ]
        ids_by_name = {"non_negative": base + 2, "bounded_ok": base + 4}
        for probe_name, prop_name in probes:
            if prop_name in ids_by_name:
                expr_id = next_id + 1
                decls.append(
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
        modules.append({"id": base + 1, "name": mod_name, "declarations": decls})
    return {
        "stage": "typechecking",
        "warnings": [],
        "modules": modules,
        "table": table,
        "types": {},
        "effects": {},
        "errors": [],
    }


class _SplitVerifyFakeRunner(FakeProcessRunner):
    """Fake async runner responding cleanly to instance, canary, witness, and mutant calls."""

    def __init__(
        self,
        quint_handler: Callable[[ProcessRequest], ProcessResult | ManagedProcess] | None = None,
    ) -> None:
        self._quint_handler = quint_handler
        self.server_calls: list[ProcessRequest] = []
        self.quint_calls: list[ProcessRequest] = []
        super().__init__(handler=self._dispatch_run, start_handler=self._dispatch_start)

    def _dispatch_run(self, request: ProcessRequest) -> ProcessResult:
        if len(request.argv) > 1 and request.argv[1] == "typecheck":
            _write_json_out(request, _default_split_typecheck_ir(Path(request.argv[-1])))
        return ProcessResult(returncode=0, stdout="", stderr="")

    def _dispatch_start(self, request: ProcessRequest) -> ManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            self.server_calls.append(request)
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
    """Make instances hold, canaries violate with trace, witnesses observe, mutants violate."""
    obs = next(
        (a.removeprefix("--observation=") for a in request.argv if "--observation=" in a),
        "",
    )
    if obs:
        _write_json_out(
            request,
            {"stage": "verifying", "status": "observed", "reached": [obs]},
        )
        return ProcessResult(returncode=0, stdout="", stderr="")
    inv = _extract_flag(request.argv, "--invariant=")
    spec_arg = request.argv[-1]
    is_mutant_copy = "smolquint-mutant-" in spec_arg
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


def _touch_copied_spec(*, patch_text: str, target_root: Path, patch_path: Path) -> None:
    """Mutate one copied `.qnt` file inside `target_root` so fake patches are not no-ops."""
    del patch_text, patch_path
    for qnt_file in sorted(target_root.rglob("*.qnt")):
        if qnt_file.is_file():
            qnt_file.write_text(
                qnt_file.read_text(encoding="utf-8") + "// mutated\n",
                encoding="utf-8",
            )
            return


def _make_runtime(
    tmp_path: Path,
    *,
    pins: PinSet | None = None,
    payloads: dict[str, bytes] | None = None,
    platform: Platform = Platform.LINUX_X86_64,
    runner: FakeProcessRunner | None = None,
) -> tuple[Runtime, FakeDownloader, _SplitVerifyFakeRunner, FakePatchApplier]:
    if pins is None or payloads is None:
        pins, payloads = _test_pin_set()
    downloader = FakeDownloader(payloads)
    active_runner = _SplitVerifyFakeRunner() if runner is None else runner
    active_patcher = FakePatchApplier(handler=_touch_copied_spec)
    cache_dir = tmp_path / "cache"
    rt = Runtime(
        platform=platform,
        cache_dir=cache_dir,
        downloader=downloader,
        process_runner=active_runner,
        pins=pins,
        port_allocator=FakePortAllocator(start=43_000),
        patch_applier=active_patcher,
    )
    assert isinstance(active_runner, _SplitVerifyFakeRunner)
    return rt, downloader, active_runner, active_patcher


# ---------------------------------------------------------------------------
# 1. Part specification parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1/1", VerifyPart(index=1, total=1)),
        ("1/4", VerifyPart(index=1, total=4)),
        ("4/4", VerifyPart(index=4, total=4)),
        ("12/20", VerifyPart(index=12, total=20)),
    ],
)
def test_parse_verify_part_valid(raw: str, expected: VerifyPart) -> None:
    """Valid 1-based `N/M` part specs parse cleanly and preserve their label."""
    parsed = parse_verify_part(raw)
    assert parsed == expected
    assert parsed.label == raw


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "1",
        "1/2/3",
        "0/4",
        "5/4",
        "1/0",
        "0/0",
        "-1/2",
        "1/-2",
        "+1/2",
        "01/4",
        "1/04",
        " 1/4",
        "1/4 ",
        "a/b",
        "1/999999999",
    ],
)
def test_parse_verify_part_rejects_invalid(bad: str) -> None:
    """Invalid `--part` strings raise ValueError with a clear message."""
    with pytest.raises(ValueError, match=r"N/M|part|between|range"):
        parse_verify_part(bad)


# ---------------------------------------------------------------------------
# 2. Deterministic cross-machine planning & partitioning
# ---------------------------------------------------------------------------


def test_plan_and_partition_cover_all_four_kinds_disjointly_and_balanced(tmp_path: Path) -> None:
    """All instance, canary, witness, and mutant checks split into disjoint, balanced parts."""
    project = _make_full_project(tmp_path / "proj")
    config = load_config(project)
    planned = plan_verify_checks(config)

    assert len(planned) == EXPECTED_EIGHT_CHECKS
    assert {c.kind for c in planned} == {
        VerifyCheckKind.INSTANCE,
        VerifyCheckKind.CANARY,
        VerifyCheckKind.WITNESS,
        VerifyCheckKind.MUTANT,
    }
    assert [c.check_id for c in planned] == [
        "instance:alpha",
        "instance:beta",
        "canary:alpha:canary_moves",
        "canary:beta:canary_moves",
        "witness:alpha:reached_one",
        "witness:alpha:reached_three",
        "mutant:alpha:mut_a",
        "mutant:beta:mut_b",
    ]

    for total in (1, 2, 3, 4, 5, 10):
        slices = [
            select_verify_part(planned, VerifyPart(index=i, total=total))
            for i in range(1, total + 1)
        ]
        sizes = [len(s) for s in slices]
        assert max(sizes) - min(sizes) <= 1
        combined_ids = [c.check_id for s in slices for c in s]
        assert len(combined_ids) == len(set(combined_ids)) == len(planned)
        assert set(combined_ids) == {c.check_id for c in planned}


def test_plan_partition_and_config_hash_are_order_and_path_independent(tmp_path: Path) -> None:
    """Reordering TOML tables/lists or moving checkout root preserves parts and config_hash."""
    proj_a = _make_full_project(tmp_path / "checkout-alpha")
    reordered_toml = (
        "[[verify.instances]]\n"
        'name = "beta"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 4\n"
        'invariants = ["non_negative"]\n'
        'canary = "canary_moves"\n'
        "timeout_seconds = 300\n"
        "\n"
        "[[verify.instances]]\n"
        'name = "alpha"\n'
        'spec = "./specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        'invariants = ["bounded_ok", "non_negative"]\n'
        'canary = "canary_moves"\n'
        'witnesses = ["reached_three", "reached_one"]\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_b"\n'
        'instance = "beta"\n'
        'patch = "mutants/mut_b.patch"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_a"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_a.patch"\n'
        "\n"
        "[[tests]]\n"
        'spec = "specs/counter.qnt"\n'
    )
    proj_b = _make_full_project(tmp_path / "other" / "nested-checkout", reordered_toml)

    cfg_a = load_config(proj_a)
    cfg_b = load_config(proj_b)

    assert compute_config_hash(cfg_a) == compute_config_hash(cfg_b)
    plan_a = plan_verify_checks(cfg_a)
    plan_b = plan_verify_checks(cfg_b)
    assert [c.check_id for c in plan_a] == [c.check_id for c in plan_b]
    for i in range(1, 5):
        part = VerifyPart(index=i, total=4)
        assert [c.check_id for c in select_verify_part(plan_a, part)] == [
            c.check_id for c in select_verify_part(plan_b, part)
        ]


@pytest.mark.anyio
async def test_partition_and_hashes_are_identical_across_python_hash_seeds(tmp_path: Path) -> None:
    """Separate Python processes with different PYTHONHASHSEED agree byte-for-byte."""
    project = _make_full_project(tmp_path / "proj")
    probe = (
        "import json, sys; from pathlib import Path; "
        "from smolquint.config import load_config; "
        "from smolquint.pins import SHIPPED_PINS; "
        "from smolquint.split import VerifyPart, compute_config_hash, compute_pin_set_hash, "
        "plan_verify_checks, select_verify_part; "
        "cfg = load_config(Path(sys.argv[1])); "
        "plan = plan_verify_checks(cfg); "
        "print(json.dumps({"
        "'config_hash': compute_config_hash(cfg), "
        "'pin_set_hash': compute_pin_set_hash(SHIPPED_PINS), "
        "'parts': [[c.check_id for c in select_verify_part(plan, VerifyPart(i, 3))] "
        "for i in range(1, 4)]"
        "}))"
    )
    runner = AnyioProcessRunner()
    outputs: list[str] = []
    for seed in ("1", "424242"):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = seed
        proc = await runner.run(
            ProcessRequest(
                argv=(sys.executable, "-c", probe, str(project)),
                env=env,
                timeout_seconds=10.0,
            )
        )
        assert proc.returncode == 0, proc.stderr
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1]


# ---------------------------------------------------------------------------
# 3. Config hash and pin set hash sensitivity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutation_name", "mutated_toml"),
    [
        ("max_steps", FULL_VERIFY_TOML.replace("max_steps = 5", "max_steps = 6")),
        (
            "timeout",
            FULL_VERIFY_TOML.replace("max_steps = 5", "max_steps = 5\ntimeout_seconds = 60"),
        ),
        (
            "invariants",
            FULL_VERIFY_TOML.replace(
                'invariants = ["non_negative", "bounded_ok"]',
                'invariants = ["bounded_ok"]',
            ),
        ),
        (
            "canary",
            FULL_VERIFY_TOML.replace('canary = "canary_moves"', 'canary = "reached_one"', 1),
        ),
        (
            "witnesses",
            FULL_VERIFY_TOML.replace(
                'witnesses = ["reached_one", "reached_three"]',
                'witnesses = ["reached_one"]',
            ),
        ),
        ("mutant_name", FULL_VERIFY_TOML.replace('name = "mut_a"', 'name = "mut_a_renamed"')),
    ],
)
def test_config_hash_changes_on_any_effective_verify_change(
    tmp_path: Path,
    mutation_name: str,
    mutated_toml: str,
) -> None:
    """Changing any effective verify field produces a distinct SHA-256 config hash."""
    base_cfg = load_config(_make_full_project(tmp_path / "base"))
    alt_cfg = load_config(_make_full_project(tmp_path / f"alt-{mutation_name}", mutated_toml))
    base_hash = compute_config_hash(base_cfg)
    alt_hash = compute_config_hash(alt_cfg)
    assert re.fullmatch(r"[0-9a-f]{64}", base_hash)
    assert alt_hash != base_hash


def test_pin_set_hash_changes_when_any_pinned_artifact_changes() -> None:
    """Modifying any tool version, URL, or SHA-256 changes `compute_pin_set_hash`."""
    base_hash = compute_pin_set_hash(SHIPPED_PINS)
    assert re.fullmatch(r"[0-9a-f]{64}", base_hash)

    alt_quint_pin = replace(
        SHIPPED_PINS.quint_for(Platform.LINUX_X86_64),
        sha256="0" * 64,
    )
    pins_diff_quint = PinSet.create(
        quint_version=SHIPPED_PINS.quint_version,
        quint={
            Platform.LINUX_X86_64: alt_quint_pin,
            Platform.DARWIN_ARM64: SHIPPED_PINS.quint_for(Platform.DARWIN_ARM64),
        },
        evaluator_version=SHIPPED_PINS.evaluator_version,
        evaluator=SHIPPED_PINS.evaluator,
        jre=SHIPPED_PINS.jre,
        apalache=SHIPPED_PINS.apalache,
    )
    assert compute_pin_set_hash(pins_diff_quint) != base_hash

    pins_diff_apalache = PinSet.create(
        quint_version=SHIPPED_PINS.quint_version,
        quint=SHIPPED_PINS.quint,
        evaluator_version=SHIPPED_PINS.evaluator_version,
        evaluator=SHIPPED_PINS.evaluator,
        jre=SHIPPED_PINS.jre,
        apalache=replace(SHIPPED_PINS.apalache, version="0.62.5"),
    )
    assert compute_pin_set_hash(pins_diff_apalache) != base_hash


# ---------------------------------------------------------------------------
# 4. Receipt write/load & tamper validation
# ---------------------------------------------------------------------------


def _sample_receipt(project: Path, pins: PinSet) -> VerifyReceipt:
    cfg = load_config(project)
    check = VerifyCheckResult(
        check_id="instance:alpha",
        kind=VerifyCheckKind.INSTANCE,
        instance="alpha",
        spec=Path("specs/counter.qnt"),
        main="counter",
        outcome=VerifyOutcome.HELD,
        raw_status=QuintVerifyStatus.OK,
        target=None,
        invariants=("non_negative", "bounded_ok"),
        detail=None,
        returncode=0,
        port=43_000,
        attempts=1,
        has_trace=False,
    )
    return build_verify_receipt(
        identity=ReceiptIdentity.capture(cfg, pins=pins, smolquint_version="0.1.0"),
        platform=Platform.LINUX_X86_64,
        part=VerifyPart(index=1, total=2),
        report=VerifyReport(checks=(check,)),
    )


def test_receipt_round_trip_write_and_load(tmp_path: Path) -> None:
    """Writing and reloading a receipt preserves every field and creates missing parents."""
    project = _make_full_project(tmp_path / "proj")
    pins, _ = _test_pin_set()
    receipt = _sample_receipt(project, pins)

    out_path = tmp_path / "nested" / "receipts" / "part-1.json"
    written = write_verify_receipt(out_path, receipt)
    assert written == out_path
    assert out_path.is_file()

    reloaded = load_verify_receipt(out_path)
    assert reloaded == receipt
    assert reloaded.schema_version == RECEIPT_SCHEMA_VERSION
    assert reloaded.pin_set == PinSetSummary.from_pin_set(pins)


def test_validate_and_write_receipt_rejects_bad_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bad receipt output paths (NUL, dir, symlink, file parent, OSError) raise ReceiptError."""
    project = _make_full_project(tmp_path / "proj")
    pins, _ = _test_pin_set()
    receipt = _sample_receipt(project, pins)

    with pytest.raises(ReceiptError, match="NUL"):
        validate_receipt_output_path(Path("bad\x00.json"))

    as_dir = tmp_path / "already-dir"
    as_dir.mkdir()
    with pytest.raises(ReceiptError, match="directory"):
        validate_receipt_output_path(as_dir)

    real_file = tmp_path / "real.json"
    real_file.write_text("{}", encoding="utf-8")
    sym = tmp_path / "link.json"
    sym.symlink_to(real_file)
    with pytest.raises(ReceiptError, match="symlink"):
        validate_receipt_output_path(sym)

    with pytest.raises(ReceiptError, match="not a directory"):
        validate_receipt_output_path(real_file / "child.json")

    def boom_replace(self: Path, target: Path) -> Path:
        del self, target
        err = "disk full"
        raise OSError(err)

    monkeypatch.setattr(Path, "replace", boom_replace)
    with pytest.raises(ReceiptError, match="disk full"):
        write_verify_receipt(tmp_path / "out.json", receipt)


def test_load_receipt_rejects_missing_dir_fifo_bad_json_and_tampered_fields(
    tmp_path: Path,
) -> None:
    """`load_verify_receipt` fails closed on non-regular files, bad JSON, and tampered schemas."""
    project = _make_full_project(tmp_path / "proj")
    pins, _ = _test_pin_set()
    valid_path = tmp_path / "valid.json"
    write_verify_receipt(valid_path, _sample_receipt(project, pins))
    base_data = json.loads(valid_path.read_text(encoding="utf-8"))

    with pytest.raises(ReceiptError, match="NUL"):
        load_verify_receipt(Path("bad\x00.json"))

    with pytest.raises(ReceiptError, match=r"not found|read|open"):
        load_verify_receipt(tmp_path / "missing.json")

    d = tmp_path / "subdir"
    d.mkdir()
    with pytest.raises(ReceiptError, match=r"regular file|directory"):
        load_verify_receipt(d)

    fifo = tmp_path / "pipe.json"
    os.mkfifo(fifo)
    with pytest.raises(ReceiptError, match="regular file"):
        load_verify_receipt(fifo)

    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(ReceiptError, match="UTF-8"):
        load_verify_receipt(bad_utf8)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ReceiptError, match="JSON"):
        load_verify_receipt(bad_json)

    non_obj = tmp_path / "list.json"
    non_obj.write_text("[]", encoding="utf-8")
    with pytest.raises(ReceiptError, match="JSON object"):
        load_verify_receipt(non_obj)

    tamper_updates: list[tuple[str, dict[str, object], tuple[str, ...]]] = [
        ("unknown_key", {"extra": 1}, ()),
        ("missing_key", {}, ("config_hash",)),
        ("bad_format", {"format": "other.receipt"}, ()),
        ("bad_schema_bool", {"schema_version": True}, ()),
        ("bad_schema_ver_old", {"schema_version": 1}, ()),
        ("bad_schema_ver_new", {"schema_version": 3}, ()),
        ("empty_smolquint_ver", {"smolquint_version": ""}, ()),
        ("bad_part_type", {"part": "1/2"}, ()),
        ("bad_part_keys", {"part": {"index": 1}}, ()),
        ("bad_part_bool", {"part": {"index": True, "total": 2}}, ()),
        ("bad_part_bounds", {"part": {"index": 3, "total": 2}}, ()),
        ("bad_platform", {"platform": "windows-x86_64"}, ()),
        ("bad_config_hash", {"config_hash": "not-a-sha256"}, ()),
        ("bad_pin_hash", {"pin_set_hash": "ABC"}, ()),
        ("bad_pin_set_type", {"pin_set": []}, ()),
        ("bad_pin_set_keys", {"pin_set": {"quint_version": "0.35.0"}}, ()),
        (
            "bad_pin_set_empty",
            {
                "pin_set": {
                    "quint_version": "",
                    "evaluator_version": "v0.8.0",
                    "jre_version": "jdk-21",
                    "apalache_version": "0.62.4",
                }
            },
            (),
        ),
        ("bad_outcome", {"outcome": "passed"}, ()),
        ("bad_checks_type", {"checks": {}}, ()),
        ("bad_check_item_type", {"checks": ["nope"]}, ()),
        ("inconsistent_top_outcome", {"outcome": "violated"}, ()),
    ]
    for name, updates, removals in tamper_updates:
        data = json.loads(json.dumps(base_data))
        data.update(updates)
        for key in removals:
            data.pop(key, None)
        p = tmp_path / f"tamper_{name}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ReceiptError, match=r".+"):
            load_verify_receipt(p)

    # Tampered check-level fields and forged HELD outcomes.
    check_tamper_cases: list[tuple[str, dict[str, object]]] = [
        ("missing_check_key", {k: v for k, v in base_data["checks"][0].items() if k != "kind"}),
        ("bad_check_id", {**base_data["checks"][0], "check_id": ""}),
        ("bad_kind", {**base_data["checks"][0], "kind": "unknown"}),
        ("bad_outcome", {**base_data["checks"][0], "outcome": "ok"}),
        ("bad_raw_status", {**base_data["checks"][0], "raw_status": "bogus"}),
        ("bad_target", {**base_data["checks"][0], "target": 123}),
        ("bad_invariants", {**base_data["checks"][0], "invariants": [1]}),
        ("bad_detail", {**base_data["checks"][0], "detail": 5}),
        ("bad_returncode_bool", {**base_data["checks"][0], "returncode": True}),
        ("bad_port_bool", {**base_data["checks"][0], "port": False}),
        ("bad_attempts", {**base_data["checks"][0], "attempts": 0}),
        ("bad_has_trace", {**base_data["checks"][0], "has_trace": "yes"}),
        (
            "forged_instance_held_with_violation",
            {**base_data["checks"][0], "outcome": "held", "raw_status": "violation"},
        ),
        (
            "forged_canary_held_without_trace",
            {
                **base_data["checks"][0],
                "check_id": "canary:alpha:canary_moves",
                "kind": "canary",
                "target": "canary_moves",
                "invariants": ["canary_moves"],
                "outcome": "held",
                "raw_status": "violation",
                "has_trace": False,
            },
        ),
        (
            "forged_witness_held_not_observed",
            {
                **base_data["checks"][0],
                "check_id": "witness:alpha:reached_one",
                "kind": "witness",
                "target": "reached_one",
                "invariants": [],
                "outcome": "held",
                "raw_status": "not_observed",
            },
        ),
        (
            "forged_mutant_held_ok",
            {
                **base_data["checks"][0],
                "check_id": "mutant:alpha:mut_a",
                "kind": "mutant",
                "target": "bounded_ok",
                "invariants": ["bounded_ok"],
                "outcome": "held",
                "raw_status": "ok",
                "has_trace": False,
            },
        ),
    ]
    for name, bad_check in check_tamper_cases:
        data = json.loads(json.dumps(base_data))
        data["checks"] = [bad_check]
        p = tmp_path / f"tamper_check_{name}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ReceiptError, match=r".+"):
            load_verify_receipt(p)


# ---------------------------------------------------------------------------
# 5. End-to-end split verify + join workflows and CLI
# ---------------------------------------------------------------------------


def test_split_verify_three_parts_and_join_passes_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running 3 split parts executes every check once across parts and joins with exit 0."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    receipt_dir = tmp_path / "receipts"
    seen_ids_by_part: list[list[str]] = []
    receipt_paths: list[Path] = []

    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)

    for idx in range(1, EXPECTED_THREE_PARTS + 1):
        rt, _dl, runner, patcher = _make_runtime(tmp_path, pins=pins, payloads=payloads)
        monkeypatch.setattr(cli_module, "_build_runtime", lambda r=rt: r)
        out_path = receipt_dir / f"part-{idx}.json"
        res = _cli_runner().invoke(
            cli_module.app,
            ["verify", "--part", f"{idx}/3", "--receipt", str(out_path)],
            prog_name="smolquint",
        )
        assert res.exit_code == VERIFY_EXIT_OK, f"part {idx} failed:\n{res.stdout}\n{res.stderr}"
        assert out_path.is_file()
        receipt = load_verify_receipt(out_path)
        assert receipt.part == VerifyPart(index=idx, total=3)
        assert receipt.outcome is VerifyOutcome.HELD
        assert len(runner.quint_calls) == len(receipt.checks)
        mutant_count = sum(1 for c in receipt.checks if c.kind is VerifyCheckKind.MUTANT)
        # Non-empty parts preflight all 2 configured mutants before running their own mutants.
        assert len(patcher.calls) == EXPECTED_TWO_PARTS + mutant_count
        seen_ids_by_part.append([c.check_id for c in receipt.checks])
        receipt_paths.append(out_path)

    # 8 checks split into 3 parts -> sizes 3, 3, 2; pairwise disjoint; union is all 8.
    assert [len(ids) for ids in seen_ids_by_part] == [3, 3, 2]
    all_ids = [cid for ids in seen_ids_by_part for cid in ids]
    assert len(all_ids) == len(set(all_ids)) == EXPECTED_EIGHT_CHECKS

    join_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", *(str(p) for p in receipt_paths)],
        prog_name="smolquint",
    )
    assert join_res.exit_code == VERIFY_EXIT_OK, join_res.stdout + join_res.stderr
    expected_summary = (
        "Joined 3 receipt(s), 8/8 check(s): 8 held, 0 violated, 0 tool error(s), 0 join error(s)"
    )
    assert expected_summary in join_res.stdout
    assert join_res.stderr == ""


def test_verify_receipt_without_part_writes_single_part_receipt_and_joins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint verify --receipt PATH` runs all checks and writes a valid 1/1 receipt."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    rt, _dl, _runner, _patcher = _make_runtime(tmp_path, pins=pins, payloads=payloads)
    receipt_path = tmp_path / "single.json"

    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt)
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)

    res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )
    assert res.exit_code == VERIFY_EXIT_OK, res.stdout + res.stderr
    receipt = load_verify_receipt(receipt_path)
    assert receipt.part == VerifyPart(index=1, total=1)
    assert len(receipt.checks) == EXPECTED_EIGHT_CHECKS

    join_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(receipt_path)],
        prog_name="smolquint",
    )
    assert join_res.exit_code == VERIFY_EXIT_OK, join_res.stdout + join_res.stderr


@pytest.mark.anyio
async def test_empty_part_skips_downloads_writes_receipt_and_is_required_by_join(
    tmp_path: Path,
) -> None:
    """When M > checks, empty parts write valid empty receipts offline and join requires them."""
    project = _make_full_project(
        tmp_path / "small",
        (
            "[[verify.instances]]\n"
            'name = "only_one"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 3\n"
            'invariants = ["non_negative"]\n'
            'canary = "canary_moves"\n'
        ),
    )
    pins, payloads = _test_pin_set()
    receipt_paths: list[Path] = []
    for idx in range(1, EXPECTED_FOUR_PARTS + 1):
        rt, dl, runner, _patcher = _make_runtime(tmp_path, pins=pins, payloads=payloads)
        out = tmp_path / f"part-{idx}.json"
        report = await run_verify(
            project, rt, part=VerifyPart(index=idx, total=4), receipt_path=out
        )
        assert report.exit_code == VERIFY_EXIT_OK
        receipt = load_verify_receipt(out)
        if idx > EXPECTED_TWO_PARTS:
            assert receipt.checks == ()
            assert dl.calls == []
            assert runner.quint_calls == []
        else:
            assert len(receipt.checks) == 1
        receipt_paths.append(out)

    # All 4 parts join cleanly.
    ok_join = await run_verify_join(project, receipt_paths, pins=pins)
    assert ok_join.exit_code == VERIFY_EXIT_OK
    assert ok_join.issues == ()

    # Omitting empty part 4/4 must still fail join!
    missing_empty = await run_verify_join(project, receipt_paths[:3], pins=pins)
    assert missing_empty.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("4/4" in issue for issue in missing_empty.issues)


@pytest.mark.anyio
async def test_mixed_platform_receipts_with_same_pin_set_join_cleanly(tmp_path: Path) -> None:
    """Parts run on Linux x86_64 and macOS arm64 with the same PinSet share `pin_set_hash`."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1 = tmp_path / "linux-part-1.json"
    p2 = tmp_path / "darwin-part-2.json"

    rt_linux, _, _, _ = _make_runtime(
        tmp_path / "linux",
        pins=pins,
        payloads=payloads,
        platform=Platform.LINUX_X86_64,
    )
    rt_darwin, _, _, _ = _make_runtime(
        tmp_path / "darwin",
        pins=pins,
        payloads=payloads,
        platform=Platform.DARWIN_ARM64,
    )
    await run_verify(project, rt_linux, part=VerifyPart(index=1, total=2), receipt_path=p1)
    await run_verify(project, rt_darwin, part=VerifyPart(index=2, total=2), receipt_path=p2)

    r1 = load_verify_receipt(p1)
    r2 = load_verify_receipt(p2)
    assert r1.platform is Platform.LINUX_X86_64
    assert r2.platform is Platform.DARWIN_ARM64
    assert r1.pin_set_hash == r2.pin_set_hash
    assert r1.config_hash == r2.config_hash

    joined = await run_verify_join(project, [p1, p2], pins=pins)
    assert joined.exit_code == VERIFY_EXIT_OK


def test_part_with_violation_still_writes_receipt_and_join_exits_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A violated check in one part still writes a receipt; join names it and exits 1."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()

    def violate_beta(request: ProcessRequest) -> ProcessResult:
        inv = (
            _extract_flag(request.argv, "--invariant=")
            if any(a.startswith("--invariant=") for a in request.argv)
            else ""
        )
        if inv == "non_negative" and "smolquint-mutant-" not in request.argv[-1]:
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

    p1 = tmp_path / "p1.json"
    p2 = tmp_path / "p2.json"
    rt1, _, _, _ = _make_runtime(
        tmp_path,
        pins=pins,
        payloads=payloads,
        runner=_SplitVerifyFakeRunner(violate_beta),
    )
    rt2, _, _, _ = _make_runtime(
        tmp_path,
        pins=pins,
        payloads=payloads,
        runner=_SplitVerifyFakeRunner(violate_beta),
    )

    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt1)
    rep1 = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/2", "--receipt", str(p1)],
        prog_name="smolquint",
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt2)
    rep2 = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "2/2", "--receipt", str(p2)],
        prog_name="smolquint",
    )
    assert rep1.exit_code == VERIFY_EXIT_OK
    assert rep2.exit_code == VERIFY_EXIT_VIOLATION
    assert p1.is_file()
    assert p2.is_file()

    join_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(p1), str(p2)],
        prog_name="smolquint",
    )
    assert join_res.exit_code == VERIFY_EXIT_VIOLATION
    assert "VIOLATED instance:beta" in join_res.stderr
    assert "found a counterexample" in join_res.stderr


def test_part_with_tool_error_still_writes_receipt_and_join_exits_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool error in one part writes a receipt; join names it and exits 3."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()

    def error_on_alpha(request: ProcessRequest) -> ProcessResult:
        inv = (
            _extract_flag(request.argv, "--invariant=")
            if any(a.startswith("--invariant=") for a in request.argv)
            else ""
        )
        if inv == "non_negative,bounded_ok":
            _write_json_out(
                request,
                {"stage": "verifying", "status": "failure", "message": "apalache crashed"},
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        return _default_passing_quint_handler(request)

    p1 = tmp_path / "p1.json"
    p2 = tmp_path / "p2.json"
    rt1, _, _, _ = _make_runtime(
        tmp_path,
        pins=pins,
        payloads=payloads,
        runner=_SplitVerifyFakeRunner(error_on_alpha),
    )
    rt2, _, _, _ = _make_runtime(tmp_path, pins=pins, payloads=payloads)

    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt1)
    rep1 = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/2", "--receipt", str(p1)],
        prog_name="smolquint",
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt2)
    rep2 = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "2/2", "--receipt", str(p2)],
        prog_name="smolquint",
    )
    assert rep1.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert rep2.exit_code == VERIFY_EXIT_OK
    assert p1.is_file()

    join_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(p1), str(p2)],
        prog_name="smolquint",
    )
    assert join_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "TOOL_ERROR instance:alpha" in join_res.stderr
    assert "apalache crashed" in join_res.stderr


def test_interrupted_part_does_not_write_partial_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM during a part exits 3 without leaving behind a partial receipt file."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    out_path = tmp_path / "cancelled.json"

    def send_sigterm(_request: ProcessRequest) -> ManagedProcess:
        async def _wait(_proc: FakeManagedProcess) -> ProcessResult:
            os.kill(os.getpid(), signal.SIGTERM)
            await anyio.sleep(60)
            return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

        return FakeManagedProcess(wait_handler=_wait)

    rt, _, _, _ = _make_runtime(
        tmp_path,
        pins=pins,
        payloads=payloads,
        runner=_SplitVerifyFakeRunner(send_sigterm),
    )
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt)

    res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/2", "--receipt", str(out_path)],
        prog_name="smolquint",
    )
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert not out_path.exists()


def test_cli_usage_errors_for_verify_part_and_join(tmp_path: Path) -> None:
    """CLI rejects invalid `--part`, `--part` without `--receipt`, mixed flags, and empty join."""
    cases = [
        ["verify", "--part", "1/4"],
        ["verify", "--part", "0/4", "--receipt", str(tmp_path / "r.json")],
        ["verify", "--part", "5/4", "--receipt", str(tmp_path / "r.json")],
        ["verify", "--part", "bad", "--receipt", str(tmp_path / "r.json")],
        ["verify", "--part", "1/2", "join", str(tmp_path / "r.json")],
        ["verify", "--receipt", str(tmp_path / "r.json"), "join", str(tmp_path / "r.json")],
        ["verify", "join"],
    ]
    for args in cases:
        res = _cli_runner().invoke(cli_module.app, args, prog_name="smolquint")
        assert res.exit_code == USAGE_ERROR, f"args={args!r} gave {res.exit_code}:\n{res.output}"


@pytest.mark.anyio
async def test_run_verify_programmatic_part_without_receipt_raises_receipt_error(
    tmp_path: Path,
) -> None:
    """Calling `run_verify(..., part=..., receipt_path=None)` raises ReceiptError."""
    project = _make_full_project(tmp_path / "proj")
    rt, _, _, _ = _make_runtime(tmp_path)
    with pytest.raises(ReceiptError, match="receipt"):
        await run_verify(project, rt, part=VerifyPart(index=1, total=2), receipt_path=None)


# ---------------------------------------------------------------------------
# 6. Join failure matrix
# ---------------------------------------------------------------------------


async def _generate_two_valid_receipts(
    tmp_path: Path,
    project: Path,
    pins: PinSet,
    payloads: dict[str, bytes],
) -> tuple[Path, Path]:
    p1 = tmp_path / "r1.json"
    p2 = tmp_path / "r2.json"
    rt1, _, _, _ = _make_runtime(tmp_path, pins=pins, payloads=payloads)
    rt2, _, _, _ = _make_runtime(tmp_path, pins=pins, payloads=payloads)
    assert (await run_verify(project, rt1, part=VerifyPart(1, 2), receipt_path=p1)).exit_code == 0
    assert (await run_verify(project, rt2, part=VerifyPart(2, 2), receipt_path=p2)).exit_code == 0
    return p1, p2


@pytest.mark.anyio
async def test_join_fails_on_missing_receipt_and_missing_check(tmp_path: Path) -> None:
    """Join fails on a missing part receipt or a check deleted from inside a receipt."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path, project, pins, payloads)

    missing_part = join_verify_receipts(project, [p1], pins=pins)
    assert missing_part.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Missing receipt(s) for part(s): 2/2" in msg for msg in missing_part.issues)
    assert any("Missing check:" in msg for msg in missing_part.issues)

    # Delete one check from p2 while keeping both parts present.
    data = json.loads(p2.read_text(encoding="utf-8"))
    dropped_id = data["checks"].pop()["check_id"]
    p2_trimmed = tmp_path / "r2_trimmed.json"
    p2_trimmed.write_text(json.dumps(data), encoding="utf-8")

    missing_check = join_verify_receipts(project, [p1, p2_trimmed], pins=pins)
    assert missing_check.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any(f"Missing check: {dropped_id}" in msg for msg in missing_check.issues)


@pytest.mark.anyio
async def test_join_fails_on_duplicate_receipt_and_duplicate_check(tmp_path: Path) -> None:
    """Join fails on duplicate parts, same file twice, or duplicate checks within/across files."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path, project, pins, payloads)

    dup_file = join_verify_receipts(project, [p1, p1, p2], pins=pins)
    assert dup_file.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Duplicate receipt for part 1/2" in msg for msg in dup_file.issues)
    assert any("Duplicate check:" in msg for msg in dup_file.issues)

    # Duplicate a check inside p1 itself.
    d1 = json.loads(p1.read_text(encoding="utf-8"))
    dup_id = d1["checks"][0]["check_id"]
    d1["checks"].append(dict(d1["checks"][0]))
    p1_dup = tmp_path / "r1_dup.json"
    p1_dup.write_text(json.dumps(d1), encoding="utf-8")

    in_file_dup = join_verify_receipts(project, [p1_dup, p2], pins=pins)
    assert in_file_dup.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any(f"Duplicate check: {dup_id}" in msg for msg in in_file_dup.issues)


@pytest.mark.anyio
async def test_join_fails_on_unexpected_check_wrong_part_and_forged_metadata(
    tmp_path: Path,
) -> None:
    """Join catches unexpected checks, checks placed in the wrong part, and forged metadata."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path, project, pins, payloads)

    # Unexpected check added to p1.
    d1 = json.loads(p1.read_text(encoding="utf-8"))
    extra = dict(d1["checks"][0])
    extra["check_id"] = "instance:ghost"
    extra["instance"] = "ghost"
    d1["checks"].append(extra)
    p1_extra = tmp_path / "r1_extra.json"
    p1_extra.write_text(json.dumps(d1), encoding="utf-8")

    unexp = join_verify_receipts(project, [p1_extra, p2], pins=pins)
    assert unexp.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Unexpected check" in msg and "instance:ghost" in msg for msg in unexp.issues)

    # Swap one check between part 1/2 and part 2/2 (all 8 checks present once, but wrong parts!).
    d1_swap = json.loads(p1.read_text(encoding="utf-8"))
    d2_swap = json.loads(p2.read_text(encoding="utf-8"))
    moved_from_1 = d1_swap["checks"].pop(0)
    moved_from_2 = d2_swap["checks"].pop(0)
    d1_swap["checks"].append(moved_from_2)
    d2_swap["checks"].append(moved_from_1)
    p1_swap = tmp_path / "r1_swap.json"
    p2_swap = tmp_path / "r2_swap.json"
    p1_swap.write_text(json.dumps(d1_swap), encoding="utf-8")
    p2_swap.write_text(json.dumps(d2_swap), encoding="utf-8")

    wrong_part = join_verify_receipts(project, [p1_swap, p2_swap], pins=pins)
    assert wrong_part.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("was not assigned to that part" in msg for msg in wrong_part.issues)

    # Forged metadata on a real check_id.
    d1_meta = json.loads(p1.read_text(encoding="utf-8"))
    d1_meta["checks"][0]["main"] = "tampered_module"
    p1_meta = tmp_path / "r1_meta.json"
    p1_meta.write_text(json.dumps(d1_meta), encoding="utf-8")

    bad_meta = join_verify_receipts(project, [p1_meta, p2], pins=pins)
    assert bad_meta.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("metadata" in msg.lower() for msg in bad_meta.issues)


@pytest.mark.anyio
async def test_join_fails_on_disagreeing_total_parts(tmp_path: Path) -> None:
    """Receipts from a 2-part split and a 3-part split cannot be mixed."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1_of_2 = tmp_path / "p1_of_2.json"
    p2_of_3 = tmp_path / "p2_of_3.json"
    rt1, _, _, _ = _make_runtime(tmp_path, pins=pins, payloads=payloads)
    rt2, _, _, _ = _make_runtime(tmp_path, pins=pins, payloads=payloads)
    await run_verify(project, rt1, part=VerifyPart(1, 2), receipt_path=p1_of_2)
    await run_verify(project, rt2, part=VerifyPart(2, 3), receipt_path=p2_of_3)

    joined = join_verify_receipts(project, [p1_of_2, p2_of_3], pins=pins)
    assert joined.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("disagree on total part count" in msg for msg in joined.issues)


@pytest.mark.anyio
async def test_join_fails_on_config_mismatch_between_receipts_or_current_config(
    tmp_path: Path,
) -> None:
    """Join refuses receipts generated from different effective configs or stale configs."""
    proj_a = _make_full_project(tmp_path / "proj_a")
    proj_b = _make_full_project(
        tmp_path / "proj_b",
        FULL_VERIFY_TOML.replace("max_steps = 5", "max_steps = 7"),
    )
    pins, payloads = _test_pin_set()
    p1_a = tmp_path / "p1_a.json"
    p2_a = tmp_path / "p2_a.json"
    p2_b = tmp_path / "p2_b.json"

    for proj, part, out in (
        (proj_a, VerifyPart(1, 2), p1_a),
        (proj_a, VerifyPart(2, 2), p2_a),
        (proj_b, VerifyPart(2, 2), p2_b),
    ):
        rt, _, _, _ = _make_runtime(tmp_path, pins=pins, payloads=payloads)
        await run_verify(proj, rt, part=part, receipt_path=out)

    mixed = join_verify_receipts(proj_a, [p1_a, p2_b], pins=pins)
    assert mixed.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("config" in msg.lower() for msg in mixed.issues)

    # All receipts match each other (proj_a), but current repo is proj_b!
    stale = join_verify_receipts(proj_b, [p1_a, p2_a], pins=pins)
    assert stale.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("config" in msg.lower() for msg in stale.issues)


@pytest.mark.anyio
async def test_join_fails_on_pin_set_mismatch_between_receipts_or_current_pins(
    tmp_path: Path,
) -> None:
    """Join refuses receipts generated from different pin sets or stale pin sets."""
    project = _make_full_project(tmp_path / "proj")
    pins_a, payloads_a = _test_pin_set(quint_version="0.35.0")
    pins_b, payloads_b = _test_pin_set(quint_version="0.36.0")

    p1_a = tmp_path / "p1_a.json"
    p2_a = tmp_path / "p2_a.json"
    p2_b = tmp_path / "p2_b.json"

    rt1, _, _, _ = _make_runtime(tmp_path / "a", pins=pins_a, payloads=payloads_a)
    rt2, _, _, _ = _make_runtime(tmp_path / "a", pins=pins_a, payloads=payloads_a)
    rt3, _, _, _ = _make_runtime(tmp_path / "b", pins=pins_b, payloads=payloads_b)
    await run_verify(project, rt1, part=VerifyPart(1, 2), receipt_path=p1_a)
    await run_verify(project, rt2, part=VerifyPart(2, 2), receipt_path=p2_a)
    await run_verify(project, rt3, part=VerifyPart(2, 2), receipt_path=p2_b)

    mixed = join_verify_receipts(project, [p1_a, p2_b], pins=pins_a)
    assert mixed.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("pin set" in msg.lower() for msg in mixed.issues)

    stale = join_verify_receipts(project, [p1_a, p2_a], pins=pins_b)
    assert stale.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("pin set" in msg.lower() for msg in stale.issues)

    # Also catch tampered `pin_set` summary versions even if `pin_set_hash` matches.
    d1 = json.loads(p1_a.read_text(encoding="utf-8"))
    d1["pin_set"]["quint_version"] = "9.9.9"
    p1_tampered = tmp_path / "p1_tampered.json"
    p1_tampered.write_text(json.dumps(d1), encoding="utf-8")
    tampered_summary = join_verify_receipts(project, [p1_tampered, p2_a], pins=pins_a)
    assert tampered_summary.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("pin set" in msg.lower() for msg in tampered_summary.issues)


def test_join_errors_on_empty_list_bad_config_or_missing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Join fails clearly on missing/empty verify config, empty receipt list, or bad file."""
    no_verify = tmp_path / "no_verify"
    no_verify.mkdir()
    (no_verify / CONFIG_FILENAME).write_text('schema_version = 1\nspecs = ["a.qnt"]\n')
    with pytest.raises(ConfigError, match="No verify instances"):
        join_verify_receipts(no_verify, [tmp_path / "r.json"])

    project = _make_full_project(tmp_path / "proj")
    with pytest.raises(ReceiptError, match="At least one"):
        join_verify_receipts(project, [])

    # CLI exits 3 on missing config or unreadable receipt file.
    monkeypatch.chdir(no_verify)
    cfg_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(tmp_path / "r.json")],
        prog_name="smolquint",
    )
    assert cfg_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "Error:" in cfg_res.stderr

    monkeypatch.chdir(project)
    bad_file_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(tmp_path / "nonexistent.json")],
        prog_name="smolquint",
    )
    assert bad_file_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "JOIN_ERROR" in bad_file_res.stderr


# ---------------------------------------------------------------------------
# 7. Docs, decision record 0023, and GitHub Actions example contracts
# ---------------------------------------------------------------------------


def test_decision_0023_and_split_verify_ci_docs_exist_without_touching_own_workflows() -> None:
    """ADR 0023 is indexed, split-verify CI docs are safe, and repo workflows stay untouched."""
    adr = REPO_ROOT / "docs" / "decisions" / "0023-split-verify-and-ci-receipts.md"
    assert adr.is_file(), f"missing {adr}"
    adr_text = adr.read_text(encoding="utf-8").lower()
    assert "authenticity" in adr_text
    assert "not signed" in adr_text
    assert "trust boundary" in adr_text
    assert "concurrent" in adr_text
    assert "for tests only" in adr_text

    index = (REPO_ROOT / "docs" / "decisions" / "README.md").read_text(encoding="utf-8")
    assert "0023-split-verify-and-ci-receipts.md" in index

    doc = REPO_ROOT / "docs" / "split-verify-ci.md"
    assert doc.is_file(), f"missing {doc}"
    doc_text = doc.read_text(encoding="utf-8")
    doc_lower = doc_text.lower()
    assert "smolquint verify --part" in doc_text
    assert "--receipt" in doc_text
    assert "smolquint verify join" in doc_text
    assert "actions/upload-artifact" in doc_text
    assert "actions/download-artifact" in doc_text
    assert "matrix" in doc_text
    assert "concurrent" in doc_lower
    assert "for tests only" in doc_lower
    # A part job that exits nonzero must never upload a receipt or allow verify-join to pass.
    assert "if: ${{ !cancelled() }}" not in doc_text
    assert "if-no-files-found: error" in doc_text
    assert "needs.verify.result != 'success'" in doc_text

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "https://github.com/BiscuitBin/smolquint/blob/main/docs/split-verify-ci.md" in readme

    # The GitHub Actions example belongs in docs/, never in this repository's own workflows.
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    for wf in workflows_dir.glob("*.yml"):
        wf_text = wf.read_text(encoding="utf-8")
        assert "verify --part" not in wf_text, f"unexpected split verify in own workflow {wf}"
        assert "verify join" not in wf_text, f"unexpected verify join in own workflow {wf}"


def test_receipt_null_optionals_non_string_enum_and_default_pin_set_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover null optional ints, non-string enums, and default `_build_pin_set` on CLI join."""
    project = _make_full_project(tmp_path / "proj")
    cfg = load_config(project)
    tool_err_check = VerifyCheckResult(
        check_id="mutant:alpha:mut_a",
        kind=VerifyCheckKind.MUTANT,
        instance="alpha",
        spec=Path("specs/counter.qnt"),
        main="counter",
        outcome=VerifyOutcome.TOOL_ERROR,
        raw_status=QuintVerifyStatus.TOOL_ERROR,
        target=None,
        invariants=(),
        detail="bad header",
        returncode=None,
        port=None,
        attempts=1,
        has_trace=False,
    )
    receipt = build_verify_receipt(
        identity=ReceiptIdentity.capture(cfg, pins=SHIPPED_PINS),
        platform=Platform.LINUX_X86_64,
        part=VerifyPart(index=1, total=1),
        report=VerifyReport(checks=(tool_err_check,)),
    )
    receipt_path = tmp_path / "shipped.json"
    write_verify_receipt(receipt_path, receipt)
    reloaded = load_verify_receipt(receipt_path)
    assert reloaded.checks[0].returncode is None
    assert reloaded.checks[0].port is None

    bad_enum_data = json.loads(receipt_path.read_text(encoding="utf-8"))
    bad_enum_data["platform"] = 42
    bad_enum_path = tmp_path / "bad_enum.json"
    bad_enum_path.write_text(json.dumps(bad_enum_data), encoding="utf-8")
    with pytest.raises(ReceiptError, match="expected a string"):
        load_verify_receipt(bad_enum_path)

    monkeypatch.chdir(project)
    join_default = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(receipt_path)],
        prog_name="smolquint",
    )
    assert join_default.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "TOOL_ERROR mutant:alpha:mut_a" in join_default.stderr


@pytest.mark.anyio
async def test_join_rejects_tampered_kind_metadata_across_all_check_kinds(tmp_path: Path) -> None:
    """Join catches tampered invariants/targets across instance, canary, witness, and mutant."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path / "meta", project, pins, payloads)
    d1 = json.loads(p1.read_text(encoding="utf-8"))
    for check_entry in d1["checks"]:
        if check_entry["kind"] == "instance":
            check_entry["invariants"] = ["wrong_inv"]
        elif check_entry["kind"] == "canary":
            check_entry["target"] = "wrong_canary"
        elif check_entry["kind"] == "witness":
            check_entry["target"] = "wrong_witness"
        elif check_entry["kind"] == "mutant":
            check_entry["target"] = "wrong_prop"
            check_entry["invariants"] = ["wrong_prop"]
    tampered_meta = tmp_path / "meta" / "tampered_meta.json"
    tampered_meta.write_text(json.dumps(d1), encoding="utf-8")
    meta_report = join_verify_receipts(project, [tampered_meta, p2], pins=pins)
    assert meta_report.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert sum("metadata" in msg for msg in meta_report.issues) == len(d1["checks"])


def test_receipt_io_error_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrap mkdir, NamedTemporaryFile, and fstat OSErrors in ReceiptError."""
    project = _make_full_project(tmp_path / "proj")
    pins, _ = _test_pin_set()
    receipt = _sample_receipt(project, pins)
    receipt_path = tmp_path / "ok.json"
    write_verify_receipt(receipt_path, receipt)

    def boom_mkdir(
        self: Path,
        mode: int = 0o777,
        *,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del self, mode, parents, exist_ok
        err = "no permission"
        raise OSError(err)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "mkdir", boom_mkdir)
        with pytest.raises(ReceiptError, match="no permission"):
            write_verify_receipt(tmp_path / "cant-mkdir" / "r.json", receipt)

    def boom_tmp(*_args: object, **_kwargs: object) -> object:
        err = "no tmp space"
        raise OSError(err)

    with monkeypatch.context() as mp:
        mp.setattr(tempfile, "NamedTemporaryFile", boom_tmp)
        with pytest.raises(ReceiptError, match="no tmp space"):
            write_verify_receipt(tmp_path / "no-tmp.json", receipt)

    def boom_fstat(_fd: int) -> object:
        err = "fstat failed"
        raise OSError(err)

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", boom_fstat)
        with pytest.raises(ReceiptError, match="fstat failed"):
            load_verify_receipt(receipt_path)


# ---------------------------------------------------------------------------
# 8. Review-hardening tests: content hashes, reclassification, mutant headers,
#    stale/cancelled receipt cleanup, join signals/JSON limits, output safety,
#    and smolquint_version matching
# ---------------------------------------------------------------------------


def _make_import_project(root: Path) -> Path:
    """Create a project with configured specs, transitive Quint imports, and a mutant patch."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "specs" / "lib").mkdir(parents=True, exist_ok=True)
    (root / "mutants").mkdir(parents=True, exist_ok=True)
    (root / "specs" / "lib" / "base.qnt").write_text(
        "module base {\n  pure val LIMIT = 3\n}\n",
        encoding="utf-8",
    )
    (root / "specs" / "lib" / "helper.qnt").write_text(
        'module helper {\n  import base.* from "./base"\n  pure val MAX_C = LIMIT\n}\n',
        encoding="utf-8",
    )
    (root / "specs" / "counter.qnt").write_text(
        'module counter {\n  import helper.* from "./lib/helper"\n'
        "  var count: int\n"
        "  action init = { count' = 0 }\n"
        "  action step = { if (count < MAX_C) { count' = count + 1 } else { count' = MAX_C } }\n"
        "  val non_negative = count >= 0\n"
        "  val bounded_ok = count >= 0 and count <= MAX_C\n"
        "  val canary_moves = count < 1\n"
        "  val reached_one = count == 1\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "specs" / "extra.qnt").write_text(
        "module extra {\n  pure val TAG = 1\n}\n",
        encoding="utf-8",
    )
    (root / "mutants" / "mut_a.patch").write_text(
        "# property: bounded_ok\n"
        "--- a/specs/counter.qnt\n"
        "+++ b/specs/counter.qnt\n"
        "@@ -4,2 +4,2 @@\n"
        "   action init = { count' = 0 }\n"
        "-  action step = { if (count < MAX_C) { count' = count + 1 } else { count' = MAX_C } }\n"
        "+  action step = { if (count < MAX_C) { count' = count + 2 } else { count' = MAX_C } }\n",
        encoding="utf-8",
    )
    (root / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt", "specs/extra.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "alpha"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        'invariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_moves"\n'
        'witnesses = ["reached_one"]\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_a"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_a.patch"\n',
        encoding="utf-8",
    )
    return root


@pytest.mark.anyio
async def test_config_hash_and_join_detect_spec_import_and_patch_content_changes(
    tmp_path: Path,
) -> None:
    """Editing a spec, transitive Quint import, extra spec, or patch invalidates config_hash."""
    proj_a = _make_import_project(tmp_path / "checkout-a")
    proj_b = _make_import_project(tmp_path / "nested" / "checkout-b")

    base_hash = compute_config_hash(load_config(proj_a))
    assert compute_config_hash(load_config(proj_b)) == base_hash

    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path / "r", proj_a, pins, payloads)
    assert join_verify_receipts(proj_a, [p1, p2], pins=pins).exit_code == VERIFY_EXIT_OK

    mutations: list[tuple[Path, str]] = [
        (proj_a / "specs" / "counter.qnt", "// edited entry spec\n"),
        (proj_a / "specs" / "lib" / "base.qnt", "// edited transitive import\n"),
        (proj_a / "specs" / "extra.qnt", "// edited configured spec\n"),
        (proj_a / "mutants" / "mut_a.patch", "# comment making patch content differ\n"),
    ]
    for target_file, suffix in mutations:
        original = target_file.read_text(encoding="utf-8")
        try:
            target_file.write_text(original + suffix, encoding="utf-8")
            assert compute_config_hash(load_config(proj_a)) != base_hash
            report = join_verify_receipts(proj_a, [p1, p2], pins=pins)
            assert report.exit_code == VERIFY_EXIT_TOOL_ERROR
            assert any("Config mismatch" in msg for msg in report.issues)
        finally:
            target_file.write_text(original, encoding="utf-8")

    # Deleting a configured spec fails config hashing cleanly with ConfigError.
    (proj_a / "specs" / "extra.qnt").unlink()
    with pytest.raises(ConfigError, match=r"extra\.qnt"):
        compute_config_hash(load_config(proj_a))


@pytest.mark.anyio
async def test_witness_records_reached_and_join_reclassifies_inconsistent_check_results(
    tmp_path: Path,
) -> None:
    """Witnesses record `witness_reached`; join rejects any check disagreeing with classifiers."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path / "r", project, pins, payloads)

    d1 = json.loads(p1.read_text(encoding="utf-8"))
    d2 = json.loads(p2.read_text(encoding="utf-8"))
    all_checks = {c["check_id"]: c for c in [*d1["checks"], *d2["checks"]]}
    assert all_checks["witness:alpha:reached_one"]["witness_reached"] is True
    assert all_checks["instance:alpha"]["witness_reached"] is None
    assert all_checks["canary:alpha:canary_moves"]["witness_reached"] is None
    assert all_checks["mutant:alpha:mut_a"]["witness_reached"] is None

    # A witness observed without its own name records witness_reached=False and outcome=tool_error.
    def witness_wrong_reached(request: ProcessRequest) -> ProcessResult:
        if any(a.startswith("--observation=") for a in request.argv):
            _write_json_out(
                request,
                {"stage": "verifying", "status": "observed", "reached": ["other_obs"]},
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        return _default_passing_quint_handler(request)

    rt_w, _, _, _ = _make_runtime(
        tmp_path / "wrong-reached",
        pins=pins,
        payloads=payloads,
        runner=_SplitVerifyFakeRunner(witness_wrong_reached),
    )
    w_receipt = tmp_path / "wrong-reached.json"
    w_rep = await run_verify(
        project, rt_w, part=VerifyPart(index=1, total=1), receipt_path=w_receipt
    )
    assert w_rep.exit_code == VERIFY_EXIT_TOOL_ERROR
    loaded_w = load_verify_receipt(w_receipt)
    witness_res = next(c for c in loaded_w.checks if c.check_id == "witness:alpha:reached_one")
    assert witness_res.raw_status is QuintVerifyStatus.OBSERVED
    assert witness_res.witness_reached is False
    assert witness_res.outcome is VerifyOutcome.TOOL_ERROR

    # Build a single-check template per kind from real passing results and tamper each one.
    inst_base = dict(all_checks["instance:alpha"])
    canary_base = dict(all_checks["canary:alpha:canary_moves"])
    witness_base = dict(all_checks["witness:alpha:reached_one"])
    mutant_base = dict(all_checks["mutant:alpha:mut_a"])

    inconsistent_cases: list[tuple[str, dict[str, object], str]] = [
        ("inst_held_nonzero_rc", {**inst_base, "returncode": 1}, "held"),
        ("inst_held_violation", {**inst_base, "raw_status": "violation", "returncode": 1}, "held"),
        (
            "inst_tool_error_labelled_violated",
            {**inst_base, "raw_status": "tool_error", "outcome": "violated", "returncode": 2},
            "violated",
        ),
        ("inst_ok_labelled_violated", {**inst_base, "outcome": "violated"}, "violated"),
        ("inst_witness_reached_set", {**inst_base, "witness_reached": True}, "held"),
        ("canary_held_zero_rc", {**canary_base, "returncode": 0}, "held"),
        ("canary_held_no_trace", {**canary_base, "has_trace": False}, "held"),
        (
            "canary_ok_labelled_tool_error",
            {**canary_base, "raw_status": "ok", "returncode": 0, "outcome": "tool_error"},
            "tool_error",
        ),
        (
            "witness_held_not_reached",
            {**witness_base, "witness_reached": False},
            "held",
        ),
        (
            "witness_held_nonzero_rc",
            {**witness_base, "returncode": 1},
            "held",
        ),
        (
            "witness_missing_reached_bool",
            {**witness_base, "witness_reached": None},
            "held",
        ),
        (
            "witness_reached_true_on_not_observed",
            {
                **witness_base,
                "raw_status": "not_observed",
                "returncode": 1,
                "outcome": "violated",
                "witness_reached": True,
            },
            "violated",
        ),
        (
            "witness_tool_error_labelled_violated",
            {
                **witness_base,
                "raw_status": "tool_error",
                "outcome": "violated",
                "witness_reached": False,
            },
            "violated",
        ),
        ("mutant_held_zero_rc", {**mutant_base, "returncode": 0}, "held"),
        (
            "mutant_tool_error_labelled_violated",
            {**mutant_base, "raw_status": "tool_error", "outcome": "violated"},
            "violated",
        ),
        (
            "mutant_ok_wrong_rc",
            {**mutant_base, "raw_status": "ok", "outcome": "violated", "returncode": 1},
            "violated",
        ),
    ]
    for name, bad_check, top_outcome in inconsistent_cases:
        tampered_doc = json.loads(json.dumps(d1))
        tampered_doc["outcome"] = top_outcome
        tampered_doc["checks"] = [bad_check]
        bad_path = tmp_path / f"inconsistent_{name}.json"
        bad_path.write_text(json.dumps(tampered_doc), encoding="utf-8")
        with pytest.raises(ReceiptError, match=r"Inconsistent|Invalid"):
            load_verify_receipt(bad_path)
        join_rep = join_verify_receipts(project, [bad_path, p2], pins=pins)
        assert join_rep.exit_code == VERIFY_EXIT_TOOL_ERROR, name


@pytest.mark.anyio
async def test_join_requires_mutant_target_to_match_patch_header(tmp_path: Path) -> None:
    """Join parses the current mutant patch header and rejects a different instance invariant."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path / "r", project, pins, payloads)

    # Find the receipt containing mutant:alpha:mut_a (header `# property: bounded_ok`,
    # while instance alpha has invariants = ["non_negative", "bounded_ok"]).
    chosen, other = p1, p2
    data = json.loads(chosen.read_text(encoding="utf-8"))
    if not any(c["check_id"] == "mutant:alpha:mut_a" for c in data["checks"]):
        chosen, other = p2, p1
        data = json.loads(chosen.read_text(encoding="utf-8"))

    for entry in data["checks"]:
        if entry["check_id"] == "mutant:alpha:mut_a":
            assert entry["target"] == "bounded_ok"
            # Switch target to a DIFFERENT valid invariant of alpha (`non_negative`).
            entry["target"] = "non_negative"
            entry["invariants"] = ["non_negative"]

    tampered = tmp_path / "wrong-mutant-target.json"
    tampered.write_text(json.dumps(data), encoding="utf-8")
    report = join_verify_receipts(project, [tampered, other], pins=pins)
    assert report.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("mutant:alpha:mut_a" in msg and "metadata" in msg for msg in report.issues)


@pytest.mark.anyio
async def test_receipt_is_removed_by_failed_preflight_and_always_matches_the_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preflight failure removes a stale receipt, and a receipt always matches its result."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    receipt_path = tmp_path / "part-1.json"

    # 1. Produce an initial passing receipt at receipt_path.
    rt_ok, _, _, _ = _make_runtime(tmp_path / "run1", pins=pins, payloads=payloads)
    rep_ok = await run_verify(
        project, rt_ok, part=VerifyPart(index=1, total=2), receipt_path=receipt_path
    )
    assert rep_ok.exit_code == VERIFY_EXIT_OK
    assert receipt_path.is_file()

    # 2. Break smolquint.toml and retry — stale passing receipt must be removed before preflight.
    original_toml = (project / CONFIG_FILENAME).read_text(encoding="utf-8")
    (project / CONFIG_FILENAME).write_text("not = [valid toml\n", encoding="utf-8")
    rt_bad, _, _, _ = _make_runtime(tmp_path / "run2", pins=pins, payloads=payloads)
    with pytest.raises(ConfigError):
        await run_verify(
            project, rt_bad, part=VerifyPart(index=1, total=2), receipt_path=receipt_path
        )
    assert not receipt_path.exists()
    (project / CONFIG_FILENAME).write_text(original_toml, encoding="utf-8")

    # 3. A signal during the final receipt write is too late: the receipt and result agree.
    real_replace = Path.replace
    cancel_path = tmp_path / "cancelled-write.json"
    signalled_receipt_replace = [False]

    def replace_then_sigterm(self: Path, target: Path) -> Path:
        moved = real_replace(self, target)
        if target == cancel_path:
            signalled_receipt_replace[0] = True
            os.kill(os.getpid(), signal.SIGTERM)
        return moved

    rt_cancel, _, _, _ = _make_runtime(tmp_path / "run3", pins=pins, payloads=payloads)
    with monkeypatch.context() as mp:
        mp.setattr(Path, "replace", replace_then_sigterm)
        report = await cli_module.run_command_async(
            lambda ctx: run_verify(
                project,
                rt_cancel,
                part=VerifyPart(index=1, total=2),
                receipt_path=cancel_path,
                command_ctx=ctx,
            ),
            command_label="Verification",
        )
    assert signalled_receipt_replace[0] is True
    assert load_verify_receipt(cancel_path).outcome is report.outcome


def test_cli_build_runtime_failure_removes_stale_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI failure in `_build_runtime()` (e.g. unsupported platform) removes stale receipt."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    receipt_path = tmp_path / "part-1.json"
    rt_ok, _, _, _ = _make_runtime(tmp_path / "run-ok", pins=pins, payloads=payloads)

    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt_ok)
    ok_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/2", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )
    assert ok_res.exit_code == VERIFY_EXIT_OK
    assert receipt_path.is_file()

    def boom_platform() -> Runtime:
        msg = "unsupported platform"
        raise UnsupportedPlatformError(msg)

    with monkeypatch.context() as mp:
        mp.setattr(cli_module, "_build_runtime", boom_platform)
        cli_res = _cli_runner().invoke(
            cli_module.app,
            ["verify", "--part", "1/2", "--receipt", str(receipt_path)],
            prog_name="smolquint",
        )
    assert cli_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert not receipt_path.exists()


def test_join_cancellation_scope_and_deeply_nested_or_oversized_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Join exits 3 on SIGTERM and on RecursionError/ValueError receipt JSON."""
    project = _make_full_project(tmp_path / "proj")
    pins, _ = _test_pin_set()

    # Deeply nested JSON (RecursionError), huge int (ValueError), and NaN constant -> exit 3.
    deep_json = tmp_path / "deep.json"
    deep_json.write_text("[" * 250_000 + "]" * 250_000, encoding="utf-8")
    huge_int_json = tmp_path / "huge-int.json"
    huge_int_json.write_text('{"a": ' + ("9" * 5000) + "}", encoding="utf-8")
    nan_json = tmp_path / "nan.json"
    nan_json.write_text('{"a": NaN}', encoding="utf-8")

    for bad_path in (deep_json, huge_int_json, nan_json):
        with pytest.raises(ReceiptError, match="not valid JSON"):
            load_verify_receipt(bad_path)
        rep = join_verify_receipts(project, [bad_path], pins=pins)
        assert rep.exit_code == VERIFY_EXIT_TOOL_ERROR

    # SIGTERM delivered during `smolquint verify join` must exit 3 (not 143).
    monkeypatch.chdir(project)
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)

    async def sigterm_during_join(*_args: object, **_kwargs: object) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        await anyio.sleep_forever()

    with monkeypatch.context() as mp:
        mp.setattr(cli_module, "run_verify_join", sigterm_during_join)
        res_term = _cli_runner().invoke(
            cli_module.app,
            ["verify", "join", str(deep_json)],
            prog_name="smolquint",
        )
    assert res_term.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "SIGTERM" in res_term.stderr


@pytest.mark.anyio
async def test_receipt_output_path_refuses_fifo_symlink_and_any_non_receipt_file(
    tmp_path: Path,
) -> None:
    """Output path removes only a parsed smolquint receipt; any other file is refused intact."""
    project = _make_import_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()

    fifo_path = tmp_path / "out.fifo"
    os.mkfifo(fifo_path)
    with pytest.raises(ReceiptError, match="non-regular"):
        validate_receipt_output_path(fifo_path)
    assert fifo_path.exists()

    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "does-not-exist.json")
    with pytest.raises(ReceiptError, match="symlink"):
        validate_receipt_output_path(dangling)
    assert dangling.is_symlink()

    # Case-variant spec path (aliases counter.qnt on case-insensitive macOS; distinct file on
    # case-sensitive Linux) and an arbitrary JSON file that is NOT a smolquint receipt.
    case_variant = project / "specs" / "Counter.qnt"
    if not case_variant.exists():
        case_variant.write_text("module CounterVariant {\n  val ok = true\n}\n", encoding="utf-8")
    other_json = tmp_path / "not-a-receipt.json"
    other_json.write_text(json.dumps({"schema_version": 1, "name": "other"}), encoding="utf-8")

    non_receipt_targets = [
        project / CONFIG_FILENAME,
        project / "specs" / "counter.qnt",
        case_variant,
        project / "specs" / "extra.qnt",
        project / "mutants" / "mut_a.patch",
        other_json,
    ]
    for target in non_receipt_targets:
        before = target.read_bytes()
        rt, _, _, _ = _make_runtime(tmp_path / "nr", pins=pins, payloads=payloads)
        with pytest.raises(ReceiptError, match="not a smolquint verify receipt"):
            await run_verify(project, rt, part=VerifyPart(index=1, total=2), receipt_path=target)
        assert target.read_bytes() == before

    # An existing valid smolquint receipt IS removed and replaced cleanly.
    old_receipt = tmp_path / "old-receipt.json"
    rt_old, _, _, _ = _make_runtime(tmp_path / "old", pins=pins, payloads=payloads)
    rep_old = await run_verify(
        project,
        rt_old,
        part=VerifyPart(index=1, total=2),
        receipt_path=old_receipt,
    )
    assert rep_old.exit_code == VERIFY_EXIT_OK
    old_doc = json.loads(old_receipt.read_text(encoding="utf-8"))
    assert old_doc["format"] == "smolquint.verify.receipt"

    # Retry with broken TOML removes the old smolquint receipt cleanly.
    (project / CONFIG_FILENAME).write_text("broken = [toml\n", encoding="utf-8")
    rt_retry, _, _, _ = _make_runtime(tmp_path / "retry", pins=pins, payloads=payloads)
    with pytest.raises(ConfigError):
        await run_verify(
            project, rt_retry, part=VerifyPart(index=1, total=2), receipt_path=old_receipt
        )
    assert not old_receipt.exists()


def test_cli_malformed_toml_with_spec_as_receipt_leaves_spec_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed smolquint.toml plus a spec as --receipt leaves the spec intact (exits 3)."""
    project = _make_import_project(tmp_path / "proj")
    case_variant = project / "specs" / "Counter.qnt"
    if not case_variant.exists():
        case_variant.write_text("module CounterVariant {\n  val ok = true\n}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text("broken = [toml\n", encoding="utf-8")
    spec_before = (project / "specs" / "counter.qnt").read_bytes()
    case_before = case_variant.read_bytes()

    monkeypatch.chdir(project)
    for target, expected_bytes in (
        (project / "specs" / "counter.qnt", spec_before),
        (case_variant, case_before),
    ):
        cli_res = _cli_runner().invoke(
            cli_module.app,
            ["verify", "--part", "1/2", "--receipt", str(target)],
            prog_name="smolquint",
        )
        assert cli_res.exit_code == VERIFY_EXIT_TOOL_ERROR
        assert target.read_bytes() == expected_bytes


@pytest.mark.anyio
async def test_join_fails_on_mixed_or_mismatched_smolquint_version(tmp_path: Path) -> None:
    """Join requires every receipt's `smolquint_version` to match each other and the runner."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    p1, p2 = await _generate_two_valid_receipts(tmp_path / "r", project, pins, payloads)

    # Case A: mixed smolquint_version across receipts with identical config & pin_set hashes.
    d2 = json.loads(p2.read_text(encoding="utf-8"))
    d2["smolquint_version"] = "0.99.0"
    p2_other = tmp_path / "r" / "p2_other_ver.json"
    p2_other.write_text(json.dumps(d2), encoding="utf-8")

    mixed_report = join_verify_receipts(project, [p1, p2_other], pins=pins)
    assert mixed_report.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("smolquint version mismatch" in msg for msg in mixed_report.issues)
    assert any("different smolquint versions" in msg for msg in mixed_report.issues)

    # Case B: both receipts share the same version, which differs from the running smolquint.
    d1 = json.loads(p1.read_text(encoding="utf-8"))
    d1["smolquint_version"] = "0.99.0"
    p1_other = tmp_path / "r" / "p1_other_ver.json"
    p1_other.write_text(json.dumps(d1), encoding="utf-8")

    stale_ver_report = join_verify_receipts(project, [p1_other, p2_other], pins=pins)
    assert stale_ver_report.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("smolquint version mismatch" in msg for msg in stale_ver_report.issues)


def _craft_mutant_tool_error_receipt(
    valid_doc: dict[str, object],
    *,
    project: Path,
    target: str | None,
    detail: str,
) -> dict[str, object]:
    """Return a copy of `valid_doc` with `mutant:alpha:mut_a` set to TOOL_ERROR."""
    doc: dict[str, object] = json.loads(json.dumps(valid_doc))
    doc["config_hash"] = compute_config_hash(load_config(project))
    checks = doc["checks"]
    assert isinstance(checks, list)
    for entry in checks:
        if isinstance(entry, dict) and entry["check_id"] == "mutant:alpha:mut_a":
            entry.update(
                outcome="tool_error",
                raw_status="tool_error",
                target=target,
                invariants=[] if target is None else [target],
                returncode=None,
                has_trace=False,
                detail=detail,
            )
    doc["outcome"] = "tool_error"
    return doc


@pytest.mark.anyio
async def test_mutant_invalid_header_unknown_property_and_raw_target_edge_cases(
    tmp_path: Path,
) -> None:
    """Cover invalid mutant headers, non-instance properties, non-bool reached, and null target."""
    pins, payloads = _test_pin_set()

    valid_proj = _make_full_project(tmp_path / "valid")
    rt_ok, _, _, _ = _make_runtime(tmp_path / "r-ok", pins=pins, payloads=payloads)
    valid_receipt_path = tmp_path / "valid.json"
    await run_verify(
        valid_proj,
        rt_ok,
        part=VerifyPart(index=1, total=1),
        receipt_path=valid_receipt_path,
    )
    valid_doc = json.loads(valid_receipt_path.read_text(encoding="utf-8"))

    # 1. Missing `# property:` header fails preflight with no receipt; join accepts TOOL_ERROR.
    bad_hdr_proj = _make_full_project(tmp_path / "bad-hdr")
    (bad_hdr_proj / "mutants" / "mut_a.patch").write_text(
        "--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n",
        encoding="utf-8",
    )
    rt1, _, _, _ = _make_runtime(tmp_path / "r1", pins=pins, payloads=payloads)
    r1 = tmp_path / "bad-hdr.json"
    with pytest.raises(MutantPreflightError):
        await run_verify(bad_hdr_proj, rt1, part=VerifyPart(index=1, total=1), receipt_path=r1)
    assert not r1.exists()
    r1.write_text(
        json.dumps(
            _craft_mutant_tool_error_receipt(
                valid_doc, project=bad_hdr_proj, target=None, detail="missing header"
            )
        ),
        encoding="utf-8",
    )
    j1 = join_verify_receipts(bad_hdr_proj, [r1], pins=pins)
    assert j1.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert j1.issues == ()

    # 2. Unknown property fails preflight with no receipt; join accepts TOOL_ERROR, rejects HELD.
    unk_prop_proj = _make_full_project(tmp_path / "unk-prop")
    (unk_prop_proj / "mutants" / "mut_a.patch").write_text(
        "# property: not_declared\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n",
        encoding="utf-8",
    )
    rt2, _, _, _ = _make_runtime(tmp_path / "r2", pins=pins, payloads=payloads)
    r2 = tmp_path / "unk-prop.json"
    with pytest.raises(MutantPreflightError):
        await run_verify(unk_prop_proj, rt2, part=VerifyPart(index=1, total=1), receipt_path=r2)
    assert not r2.exists()
    r2.write_text(
        json.dumps(
            _craft_mutant_tool_error_receipt(
                valid_doc,
                project=unk_prop_proj,
                target="not_declared",
                detail="not in instance",
            )
        ),
        encoding="utf-8",
    )
    j2 = join_verify_receipts(unk_prop_proj, [r2], pins=pins)
    assert j2.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert j2.issues == ()

    forged_data = json.loads(r2.read_text(encoding="utf-8"))
    for entry in forged_data["checks"]:
        if entry["check_id"] == "mutant:alpha:mut_a":
            entry.update(outcome="held", raw_status="violation", returncode=1, has_trace=True)
    forged_data["outcome"] = "held"
    forged_path = tmp_path / "forged-unk-prop.json"
    forged_path.write_text(json.dumps(forged_data), encoding="utf-8")
    j2_forged = join_verify_receipts(unk_prop_proj, [forged_path], pins=pins)
    assert j2_forged.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("metadata" in msg for msg in j2_forged.issues)
    _assert_invalid_raw_receipt_fields(tmp_path, valid_doc)


def _assert_invalid_raw_receipt_fields(tmp_path: Path, valid_doc: dict[str, object]) -> None:
    """Confirm non-bool `witness_reached` and null `target` on canary raise ReceiptError."""
    bad_reached = json.loads(json.dumps(valid_doc))
    bad_reached["checks"][0]["witness_reached"] = "yes"
    p_reached = tmp_path / "bad-reached-type.json"
    p_reached.write_text(json.dumps(bad_reached), encoding="utf-8")
    with pytest.raises(ReceiptError, match="witness_reached"):
        load_verify_receipt(p_reached)

    null_target = json.loads(json.dumps(valid_doc))
    canary_entry = next(c for c in null_target["checks"] if c["kind"] == "canary")
    canary_entry["target"] = None
    null_target["checks"] = [canary_entry]
    null_target["outcome"] = canary_entry["outcome"]
    p_null = tmp_path / "null-target.json"
    p_null.write_text(json.dumps(null_target), encoding="utf-8")
    with pytest.raises(ReceiptError, match="requires a target property"):
        load_verify_receipt(p_null)


def test_cli_stale_receipt_removed_before_import_scan_sigterm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM during CLI import scan never leaves a previous passing receipt."""
    project = _make_import_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    receipt_path = tmp_path / "part-1.json"

    monkeypatch.chdir(project)
    rt1, _, _, _ = _make_runtime(tmp_path / "init1", pins=pins, payloads=payloads)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt1)
    assert (
        _cli_runner()
        .invoke(
            cli_module.app,
            ["verify", "--part", "1/2", "--receipt", str(receipt_path)],
            prog_name="smolquint",
        )
        .exit_code
        == VERIFY_EXIT_OK
    )
    assert receipt_path.is_file()

    def sigterm_in_import_scan(*_args: object, **_kwargs: object) -> frozenset[Path]:
        os.kill(os.getpid(), signal.SIGTERM)
        return frozenset()

    rt_cli, _, _, _ = _make_runtime(tmp_path / "cli-scan", pins=pins, payloads=payloads)
    with monkeypatch.context() as mp:
        mp.setattr(cli_module, "_build_runtime", lambda: rt_cli)
        mp.setattr(split_module, "discover_spec_files", sigterm_in_import_scan)
        res = _cli_runner().invoke(
            cli_module.app,
            ["verify", "--part", "1/2", "--receipt", str(receipt_path)],
            prog_name="smolquint",
        )
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "SIGTERM" in res.stderr
    assert not receipt_path.exists()


@pytest.mark.anyio
async def test_stale_receipt_removed_before_config_loading_sigterm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM during `load_config` never leaves a previous passing receipt on both backends."""
    project = _make_import_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    receipt_path = tmp_path / "part-1.json"

    rt2, _, _, _ = _make_runtime(tmp_path / "init2", pins=pins, payloads=payloads)
    await run_verify(project, rt2, part=VerifyPart(index=1, total=2), receipt_path=receipt_path)
    assert receipt_path.is_file()

    def sigterm_in_load_config(path: Path) -> object:
        os.kill(os.getpid(), signal.SIGTERM)
        return load_config(path)

    rt3, _, _, _ = _make_runtime(tmp_path / "cfg-cancel", pins=pins, payloads=payloads)
    with monkeypatch.context() as mp:
        mp.setattr(workflows_module, "load_config", sigterm_in_load_config)
        with pytest.raises(CommandCancelledError, match="SIGTERM"):
            await cli_module.run_command_async(
                lambda ctx: run_verify(
                    project,
                    rt3,
                    part=VerifyPart(index=1, total=2),
                    receipt_path=receipt_path,
                    command_ctx=ctx,
                ),
                command_label="Verification",
            )
    assert not receipt_path.exists()


@pytest.mark.anyio
async def test_mid_run_spec_edit_binds_receipt_to_pre_run_hash_so_join_fails(
    tmp_path: Path,
) -> None:
    """Editing a spec while checks run cannot rebind the receipt to the edited bytes."""
    project = _make_full_project(tmp_path / "proj")
    pins, payloads = _test_pin_set()
    pre_run_hash = compute_config_hash(load_config(project))

    spec_file = project / "specs" / "counter.qnt"
    edited = False

    def edit_spec_mid_check(request: ProcessRequest) -> ProcessResult:
        nonlocal edited
        if not edited:
            edited = True
            spec_file.write_text(
                spec_file.read_text(encoding="utf-8") + "// edited mid-run\n",
                encoding="utf-8",
            )
        return _default_passing_quint_handler(request)

    p1 = tmp_path / "part-1.json"
    p2 = tmp_path / "part-2.json"
    rt1, _, _, _ = _make_runtime(
        tmp_path / "r1",
        pins=pins,
        payloads=payloads,
        runner=_SplitVerifyFakeRunner(edit_spec_mid_check),
    )
    rep1 = await run_verify(project, rt1, part=VerifyPart(index=1, total=2), receipt_path=p1)
    assert rep1.exit_code == VERIFY_EXIT_OK
    assert edited

    # Receipt 1 must record the pre-run hash, NOT the post-edit hash.
    r1 = load_verify_receipt(p1)
    post_edit_hash = compute_config_hash(load_config(project))
    assert post_edit_hash != pre_run_hash
    assert r1.config_hash == pre_run_hash

    # Joining against the edited checkout must fail with Config mismatch.
    rt2, _, _, _ = _make_runtime(tmp_path / "r2", pins=pins, payloads=payloads)
    await run_verify(project, rt2, part=VerifyPart(index=2, total=2), receipt_path=p2)
    joined = join_verify_receipts(project, [p1, p2], pins=pins)
    assert joined.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Config mismatch" in msg for msg in joined.issues)


@pytest.mark.anyio
async def test_swapping_configured_symlink_targets_changes_config_hash_and_fails_join(
    tmp_path: Path,
) -> None:
    """Source hashes are keyed by configured/discovered relative path, not only target sets."""
    project = tmp_path / "proj"
    (project / "specs" / "lib").mkdir(parents=True)
    (project / "mutants").mkdir(parents=True)

    (project / "specs" / "lib" / "target_x.qnt").write_text(
        "module target_x {\n  pure val X = 1\n}\n",
        encoding="utf-8",
    )
    (project / "specs" / "lib" / "target_y.qnt").write_text(
        "module target_y {\n  pure val Y = 2\n}\n",
        encoding="utf-8",
    )
    mod_x = project / "specs" / "lib" / "mod_x.qnt"
    mod_y = project / "specs" / "lib" / "mod_y.qnt"
    mod_x.symlink_to(Path("target_x.qnt"))
    mod_y.symlink_to(Path("target_y.qnt"))

    spec_body = COUNTER_SPEC.split("{", 1)[1]
    (project / "specs" / "real_a.qnt").write_text(
        'module real_a {\n  import target_x.* from "./lib/mod_x"\n' + spec_body,
        encoding="utf-8",
    )
    (project / "specs" / "real_b.qnt").write_text(
        'module real_b {\n  import target_y.* from "./lib/mod_y"\n' + spec_body,
        encoding="utf-8",
    )
    link_one = project / "specs" / "link_one.qnt"
    link_two = project / "specs" / "link_two.qnt"
    link_one.symlink_to(Path("real_a.qnt"))
    link_two.symlink_to(Path("real_b.qnt"))

    (project / "mutants" / "real_p1.patch").write_text(MUTANT_PATCH_A, encoding="utf-8")
    (project / "mutants" / "real_p2.patch").write_text(MUTANT_PATCH_B, encoding="utf-8")
    link_p1 = project / "mutants" / "link_p1.patch"
    link_p2 = project / "mutants" / "link_p2.patch"
    link_p1.symlink_to(Path("real_p1.patch"))
    link_p2.symlink_to(Path("real_p2.patch"))

    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/link_one.qnt", "specs/link_two.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "inst_one"\n'
        'spec = "specs/link_one.qnt"\n'
        'main = "real_a"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 4\n"
        'invariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_moves"\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "inst_two"\n'
        'spec = "specs/link_two.qnt"\n'
        'main = "real_b"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 4\n"
        'invariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_moves"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "m1"\n'
        'instance = "inst_one"\n'
        'patch = "mutants/link_p1.patch"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "m2"\n'
        'instance = "inst_two"\n'
        'patch = "mutants/link_p2.patch"\n',
        encoding="utf-8",
    )

    pins, payloads = _test_pin_set()
    base_hash = compute_config_hash(load_config(project))
    p1, p2 = await _generate_two_valid_receipts(tmp_path / "r", project, pins, payloads)
    assert join_verify_receipts(project, [p1, p2], pins=pins).exit_code == VERIFY_EXIT_OK

    def _swap_symlinks(a: Path, b: Path) -> None:
        t_a, t_b = a.readlink(), b.readlink()
        a.unlink()
        b.unlink()
        a.symlink_to(t_b)
        b.symlink_to(t_a)

    for first, second in ((link_one, link_two), (link_p1, link_p2), (mod_x, mod_y)):
        _swap_symlinks(first, second)
        try:
            assert compute_config_hash(load_config(project)) != base_hash
            rep = join_verify_receipts(project, [p1, p2], pins=pins)
            assert rep.exit_code == VERIFY_EXIT_TOOL_ERROR
            assert any("Config mismatch" in msg for msg in rep.issues)
        finally:
            _swap_symlinks(first, second)


@pytest.mark.anyio
async def test_quint_import_discovery_preserves_double_slash_in_quoted_paths(
    tmp_path: Path,
) -> None:
    """Comments are stripped only outside string literals so `./lib//base` is discovered."""
    project = tmp_path / "proj"
    (project / "specs" / "lib").mkdir(parents=True)
    (project / "mutants").mkdir(parents=True)

    (project / "specs" / "lib" / "base.qnt").write_text(
        "module base {\n  pure val LIMIT = 3\n}\n",
        encoding="utf-8",
    )
    (project / "specs" / "lib" / "extra_mod.qnt").write_text(
        "module extra_mod {\n  pure val EXTRA = 1\n}\n",
        encoding="utf-8",
    )
    (project / "specs" / "lib" / "ignored_line.qnt").write_text(
        "module ignored_line {}\n",
        encoding="utf-8",
    )
    (project / "specs" / "lib" / "ignored_block.qnt").write_text(
        "module ignored_block {}\n",
        encoding="utf-8",
    )
    (project / "specs" / "counter.qnt").write_text(
        "module counter {\n"
        '  // import ignored_line.* from "./lib/ignored_line"\n'
        '  /* import ignored_block.* from "./lib/ignored_block" */\n'
        '  import base.* from "./lib//base"\n'
        '  import /* inline */ extra_mod.* from "./lib//extra_mod" // trailing comment\n'
        "  var count: int\n"
        "  action init = { count' = 0 }\n"
        "  action step = { if (count < LIMIT) { count' = count + 1 } else { count' = LIMIT } }\n"
        "  val non_negative = count >= 0\n"
        "  val canary_moves = count < 1\n"
        "}\n",
        encoding="utf-8",
    )
    patch_file = project / "mutants" / "mut_base.patch"
    patch_file.write_text(
        "# property: non_negative\n"
        "--- a/specs/lib/base.qnt\n"
        "+++ b/specs/lib/base.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        " module base {\n"
        "-  pure val LIMIT = 3\n"
        "+  pure val LIMIT = -1\n"
        " }\n",
        encoding="utf-8",
    )
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "alpha"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 4\n"
        'invariants = ["non_negative"]\n'
        'canary = "canary_moves"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_base"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_base.patch"\n',
        encoding="utf-8",
    )

    discovered = discover_spec_files(project.resolve(), seed_specs=(Path("specs/counter.qnt"),))
    assert Path("specs/lib/base.qnt") in discovered
    assert Path("specs/lib/extra_mod.qnt") in discovered
    assert Path("specs/lib/ignored_line.qnt") not in discovered
    assert Path("specs/lib/ignored_block.qnt") not in discovered

    # Both config_hash and real UnifiedDiffPatchApplier mutant runs include specs/lib/base.qnt.
    base_hash = compute_config_hash(load_config(project))
    pins, payloads = _test_pin_set()
    rt, _, _, _ = _make_runtime(tmp_path / "run", pins=pins, payloads=payloads)
    rt = replace(rt, patch_applier=UnifiedDiffPatchApplier())
    receipt_path = tmp_path / "part-1.json"
    rep = await run_verify(
        project, rt, part=VerifyPart(index=1, total=1), receipt_path=receipt_path
    )
    assert rep.exit_code == VERIFY_EXIT_OK

    (project / "specs" / "lib" / "base.qnt").write_text(
        "module base {\n  pure val LIMIT = 5\n}\n",
        encoding="utf-8",
    )
    assert compute_config_hash(load_config(project)) != base_hash
    join_rep = join_verify_receipts(project, [receipt_path], pins=pins)
    assert join_rep.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Config mismatch" in msg for msg in join_rep.issues)


def _failing_canary_handler(canary_mode: str) -> Callable[[ProcessRequest], ProcessResult]:
    def handle(request: ProcessRequest) -> ProcessResult:
        if any(arg == "--invariant=canary_moves" for arg in request.argv):
            if canary_mode == "violated":
                _write_json_out(request, {"stage": "verifying", "status": "ok"})
                return ProcessResult(returncode=0, stdout="", stderr="")
            _write_json_out(request, {"stage": "typechecking", "message": "bad canary"})
            return ProcessResult(returncode=1, stdout="", stderr="")
        return _default_passing_quint_handler(request)

    return handle


@pytest.mark.parametrize(
    ("canary_mode", "expected_exit", "expected_outcome_label"),
    [
        ("violated", VERIFY_EXIT_VIOLATION, "violated"),
        ("tool_error", VERIFY_EXIT_TOOL_ERROR, "tool_error"),
    ],
)
def test_split_part_runs_canary_before_shard_skips_same_part_shard_and_joins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    canary_mode: str,
    expected_exit: int,
    expected_outcome_label: str,
) -> None:
    """Split part runs canaries first, skips same-part shards on failure, and round-trips join."""
    project = _make_full_project(
        tmp_path / "proj",
        verify_toml=(
            "[[verify.instances]]\n"
            'name = "alpha"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\n'
            'init = "init"\n'
            'step = "step"\n'
            "max_steps = 5\n"
            'invariants = ["bounded_ok", "non_negative"]\n'
            "pass_shards = 2\n"
            'canary = "canary_moves"\n'
            'witnesses = ["reached_one", "reached_three"]\n'
            "\n"
            "[[verify.mutants]]\n"
            'name = "mut_a"\n'
            'instance = "alpha"\n'
            'patch = "mutants/mut_a.patch"\n'
            "\n"
            "[[verify.mutants]]\n"
            'name = "mut_b"\n'
            'instance = "alpha"\n'
            'patch = "mutants/mut_b.patch"\n'
        ),
    )
    # plan_verify_checks and select_verify_part stay unchanged (no check moves between parts).
    planned = plan_verify_checks(load_config(project))
    assert [c.check_id for c in select_verify_part(planned, VerifyPart(index=1, total=2))] == [
        "instance:alpha:shard-1-of-2",
        "canary:alpha:canary_moves",
        "witness:alpha:reached_three",
        "mutant:alpha:mut_b",
    ]
    assert [c.check_id for c in select_verify_part(planned, VerifyPart(index=2, total=2))] == [
        "instance:alpha:shard-2-of-2",
        "witness:alpha:reached_one",
        "mutant:alpha:mut_a",
    ]

    pins, payloads = _test_pin_set()
    part1_receipt, part2_receipt = tmp_path / "part-1.json", tmp_path / "part-2.json"
    monkeypatch.chdir(project)

    runner1 = _SplitVerifyFakeRunner(_failing_canary_handler(canary_mode))
    rt1, _, _, _ = _make_runtime(tmp_path / "rt-1", pins=pins, payloads=payloads, runner=runner1)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt1)
    res1 = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "1/2", "--receipt", str(part1_receipt)],
        prog_name="smolquint",
    )

    assert res1.exit_code == expected_exit, res1.output
    assert [
        next(arg for arg in call.argv if arg.startswith(("--invariant=", "--observation=")))
        for call in runner1.quint_calls
    ] == ["--invariant=canary_moves", "--observation=reached_three", "--invariant=non_negative"]
    assert "SKIPPED instance:alpha:shard-1-of-2" in res1.stderr
    assert (
        f"  skipped: canary 'canary_moves' did not hold ({expected_outcome_label})" in res1.stderr
    )
    assert ", 1 skipped." in res1.stderr

    # Part 2/2 runs without alpha's canary, so shard-2-of-2 still executes and holds.
    runner2 = _SplitVerifyFakeRunner(_failing_canary_handler(canary_mode))
    rt2, _, _, _ = _make_runtime(tmp_path / "rt-2", pins=pins, payloads=payloads, runner=runner2)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: rt2)
    res2 = _cli_runner().invoke(
        cli_module.app,
        ["verify", "--part", "2/2", "--receipt", str(part2_receipt)],
        prog_name="smolquint",
    )
    assert res2.exit_code == VERIFY_EXIT_OK, res2.output
    assert "HELD instance:alpha:shard-2-of-2" in res2.stdout
    assert "skipped" not in res2.stdout

    # Receipt round-trip: schema_version 2, exact skipped fields, and clean offline join.
    loaded1 = load_verify_receipt(part1_receipt)
    assert loaded1.schema_version == RECEIPT_SCHEMA_VERSION == EXPECTED_TWO_PARTS
    skipped = next(c for c in loaded1.checks if c.check_id == "instance:alpha:shard-1-of-2")
    assert (
        skipped.outcome,
        skipped.raw_status,
        skipped.returncode,
        skipped.port,
        skipped.attempts,
        skipped.has_trace,
        skipped.witness_reached,
    ) == (VerifyOutcome.SKIPPED, None, None, None, 0, False, None)

    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)
    join_res = _cli_runner().invoke(
        cli_module.app,
        ["verify", "join", str(part1_receipt), str(part2_receipt)],
        prog_name="smolquint",
    )
    assert join_res.exit_code == expected_exit, join_res.output
    assert "JOIN_ERROR" not in join_res.stderr
    skipped_line = "SKIPPED instance:alpha:shard-1-of-2"
    canary_prefix = "VIOLATED" if canary_mode == "violated" else "TOOL_ERROR"
    canary_line = f"{canary_prefix} canary:alpha:canary_moves"
    assert join_res.stderr.index(skipped_line) < join_res.stderr.index(canary_line)
    assert ", 1 skipped, 0 join error(s)." in join_res.stderr


@pytest.mark.anyio
async def test_split_part_executes_selected_canaries_before_passes_when_canary_holds(
    tmp_path: Path,
) -> None:
    """When canaries hold in a split part, canaries run before passes; witnesses/mutants stay."""
    project = _make_full_project(tmp_path / "proj", FULL_VERIFY_TOML)
    pins, payloads = _test_pin_set()
    receipt_path = tmp_path / "part-1of2.json"
    # In FULL_VERIFY_TOML with total=2:
    # planned = [inst:alpha, inst:beta, canary:alpha, canary:beta,
    #            witness:alpha:reached_one, witness:alpha:reached_three,
    #            mutant:alpha:mut_a, mutant:beta:mut_b]
    # part 1/2 selects indices 0,2,4,6 -> [inst:alpha, canary:alpha, witness:reached_one, mut_a]
    rt, _, runner, _ = _make_runtime(tmp_path / "rt", pins=pins, payloads=payloads)
    rep = await run_verify(
        project,
        rt,
        part=VerifyPart(index=1, total=2),
        receipt_path=receipt_path,
    )
    assert rep.exit_code == VERIFY_EXIT_OK
    assert rep.skipped_count == 0
    assert [c.check_id for c in rep.checks] == [
        "canary:alpha:canary_moves",
        "instance:alpha",
        "witness:alpha:reached_one",
        "mutant:alpha:mut_a",
    ]
    assert [
        next(arg for arg in call.argv if arg.startswith(("--invariant=", "--observation=")))
        for call in runner.quint_calls
    ] == [
        "--invariant=canary_moves",
        "--invariant=non_negative,bounded_ok",
        "--observation=reached_one",
        "--invariant=bounded_ok",
    ]


@pytest.mark.anyio
async def test_receipt_load_and_join_validate_skipped_checks_strictly(tmp_path: Path) -> None:
    """Receipt load enforces skipped shape; join refuses skipped pass without failed canary."""
    project = _make_full_project(tmp_path / "proj", FULL_VERIFY_TOML)
    pins, payloads = _test_pin_set()

    # Create a passing 1/1 unsplit receipt to tamper with.
    passing_receipt = tmp_path / "passing-1of1.json"
    rt, _, _, _ = _make_runtime(tmp_path / "rt-pass", pins=pins, payloads=payloads)
    rep = await run_verify(project, rt, receipt_path=passing_receipt)
    assert rep.exit_code == VERIFY_EXIT_OK
    base_data = json.loads(passing_receipt.read_text(encoding="utf-8"))
    inst_entry = next(c for c in base_data["checks"] if c["check_id"] == "instance:alpha")

    valid_skipped_inst: dict[str, object] = {
        **inst_entry,
        "outcome": "skipped",
        "raw_status": None,
        "target": None,
        "detail": "skipped: canary 'canary_moves' did not hold (violated)",
        "returncode": None,
        "port": None,
        "attempts": 0,
        "has_trace": False,
        "witness_reached": None,
        "duration_seconds": None,
    }

    # 1. Receipt load rejects top-level skipped, null raw_status/zero attempts on non-skipped,
    #    and any invalid skipped check shape.
    bad_top_skipped = json.loads(json.dumps(base_data))
    bad_top_skipped["outcome"] = "skipped"
    top_path = tmp_path / "bad_top_skipped.json"
    top_path.write_text(json.dumps(bad_top_skipped), encoding="utf-8")
    with pytest.raises(ReceiptError, match="Inconsistent receipt outcome"):
        load_verify_receipt(top_path)

    bad_check_variants: list[tuple[str, dict[str, object]]] = [
        ("non_skipped_null_raw_status", {**inst_entry, "raw_status": None}),
        ("non_skipped_null_duration", {**inst_entry, "duration_seconds": None}),
        ("non_skipped_zero_attempts", {**inst_entry, "attempts": 0}),
        (
            "skipped_canary_kind",
            {
                **valid_skipped_inst,
                "check_id": "canary:alpha:canary_moves",
                "kind": "canary",
            },
        ),
        ("skipped_with_raw_status", {**valid_skipped_inst, "raw_status": "ok"}),
        ("skipped_with_target", {**valid_skipped_inst, "target": "canary_moves"}),
        ("skipped_with_returncode", {**valid_skipped_inst, "returncode": 0}),
        ("skipped_with_port", {**valid_skipped_inst, "port": 45_000}),
        ("skipped_with_attempts_1", {**valid_skipped_inst, "attempts": 1}),
        ("skipped_with_has_trace", {**valid_skipped_inst, "has_trace": True}),
        ("skipped_with_witness_reached", {**valid_skipped_inst, "witness_reached": False}),
        ("skipped_with_duration", {**valid_skipped_inst, "duration_seconds": 0.0}),
        ("skipped_with_null_detail", {**valid_skipped_inst, "detail": None}),
        ("skipped_with_blank_detail", {**valid_skipped_inst, "detail": "   "}),
    ]
    for label, mutated_check in bad_check_variants:
        doc = json.loads(json.dumps(base_data))
        doc["checks"] = [
            mutated_check if c["check_id"] == "instance:alpha" else c for c in doc["checks"]
        ]
        bad_path = tmp_path / f"bad_{label}.json"
        bad_path.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(ReceiptError, match=r".+"):
            load_verify_receipt(bad_path)

    # 2. Join refuses a valid-shaped skipped pass whose canary in the same receipt HELD.
    skipped_while_held = json.loads(json.dumps(base_data))
    skipped_while_held["checks"] = [
        valid_skipped_inst if c["check_id"] == "instance:alpha" else c
        for c in skipped_while_held["checks"]
    ]
    held_canary_path = tmp_path / "skipped_with_held_canary.json"
    held_canary_path.write_text(json.dumps(skipped_while_held), encoding="utf-8")
    load_verify_receipt(held_canary_path)  # Shape itself is valid.
    joined_held = join_verify_receipts(project, [held_canary_path], pins=pins)
    assert joined_held.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any(
        "canary:alpha:canary_moves" in issue and "held" in issue for issue in joined_held.issues
    )

    # 3. Join refuses a skipped pass whose canary lives in a DIFFERENT part's receipt.
    # In FULL_VERIFY_TOML with total=3: instance:alpha is in part 1/3, canary:alpha is in part 3/3.
    part_paths = [tmp_path / f"p3-{i}.json" for i in range(1, 4)]
    for idx, ppath in enumerate(part_paths, start=1):
        prt, _, _, _ = _make_runtime(tmp_path / f"rt-p3-{idx}", pins=pins, payloads=payloads)
        await run_verify(project, prt, part=VerifyPart(index=idx, total=3), receipt_path=ppath)

    p1_data = json.loads(part_paths[0].read_text(encoding="utf-8"))
    p1_data["checks"] = [
        valid_skipped_inst if c["check_id"] == "instance:alpha" else c for c in p1_data["checks"]
    ]
    p1_forged = tmp_path / "p3-1-forged-skip.json"
    p1_forged.write_text(json.dumps(p1_data), encoding="utf-8")
    joined_cross_part = join_verify_receipts(
        project, [p1_forged, part_paths[1], part_paths[2]], pins=pins
    )
    assert joined_cross_part.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("same receipt" in issue for issue in joined_cross_part.issues)


@pytest.mark.anyio
async def test_run_verify_and_join_refuse_stale_schema_1_receipt_leaving_it_untouched(
    tmp_path: Path,
) -> None:
    """Stale receipts lacking `duration_seconds` (schema 1) are refused and left untouched."""
    project = _make_full_project(tmp_path / "proj", FULL_VERIFY_TOML)
    pins, payloads = _test_pin_set()
    receipt_path = tmp_path / "part-1.json"

    # Write a genuine receipt, then downgrade it to a real schema-1 shape (no duration_seconds).
    rt_seed, _, _, _ = _make_runtime(tmp_path / "rt-seed", pins=pins, payloads=payloads)
    await run_verify(project, rt_seed, receipt_path=receipt_path)
    v1_doc = json.loads(receipt_path.read_text(encoding="utf-8"))
    v1_doc["schema_version"] = 1
    for entry in v1_doc["checks"]:
        del entry["duration_seconds"]
    stale_text = json.dumps(v1_doc, indent=2) + "\n"
    receipt_path.write_text(stale_text, encoding="utf-8")

    # Join and load_verify_receipt refuse schema_version 1.
    with pytest.raises(ReceiptError, match="Unsupported receipt schema_version 1"):
        load_verify_receipt(receipt_path)
    v1_join = join_verify_receipts(project, [receipt_path], pins=pins)
    assert v1_join.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert any("Unsupported receipt schema_version 1" in issue for issue in v1_join.issues)

    # Running verify with `--receipt` pointing at that stale receipt refuses and leaves it intact.
    rt_next, _, _, _ = _make_runtime(tmp_path / "rt-next", pins=pins, payloads=payloads)
    with pytest.raises(ReceiptError, match="Refusing to overwrite"):
        await run_verify(project, rt_next, receipt_path=receipt_path)
    assert receipt_path.read_text(encoding="utf-8") == stale_text
