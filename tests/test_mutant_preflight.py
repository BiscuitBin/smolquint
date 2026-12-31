# Copyright 2026 Steven Cutting
"""Offline tests for static mutant preflight and AST property integrity (decision 0030)."""

import gzip
import hashlib
import io
import json
import os
import re
import signal
import sys
import tarfile
from collections.abc import Callable, Mapping
from pathlib import Path

import anyio
import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.mutants as mutants_module
from smolquint.command import CommandCancelledError
from smolquint.config import CONFIG_FILENAME, load_config
from smolquint.errors import MutantPreflightError
from smolquint.fakes import (
    FakeDownloader,
    FakeManagedProcess,
    FakePatchApplier,
    FakePortAllocator,
    FakeProcessRunner,
)
from smolquint.mutants import (
    MutantPreflightResult,
    UnifiedDiffPatchApplier,
    mutant_check_id,
    preflight_mutants,
)
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ManagedProcess, ProcessRequest, ProcessResult
from smolquint.quint import TypecheckIrResult
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VerifyOutcome,
    VerifyToolchain,
)
from smolquint.workflows import Runtime, run_verify

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]

BASE_SPEC = (
    "module counter {\n"
    "  var n: int\n"
    "  val limit = 10\n"
    "  def withinLimit(x) = x <= limit\n"
    "  action init = { n' = 0 }\n"
    "  action step = { n' = n + 1 }\n"
    "  val NonNegative = n >= 0 and withinLimit(n)\n"
    "  val Canary = n < 1\n"
    "}\n"
)

GOOD_PATCH = (
    "# property: NonNegative\n"
    "--- a/specs/a.qnt\n"
    "+++ b/specs/a.qnt\n"
    "@@ -5,3 +5,3 @@\n"
    "   action init = { n' = 0 }\n"
    "-  action step = { n' = n + 1 }\n"
    "+  action step = { n' = n - 1 }\n"
    "   val NonNegative = n >= 0 and withinLimit(n)\n"
)

EDIT_PROP_PATCH = (
    "# property: NonNegative\n"
    "--- a/specs/a.qnt\n"
    "+++ b/specs/a.qnt\n"
    "@@ -6,3 +6,3 @@\n"
    "   action step = { n' = n + 1 }\n"
    "-  val NonNegative = n >= 0 and withinLimit(n)\n"
    "+  val NonNegative = false\n"
    "   val Canary = n < 1\n"
)

EDIT_HELPER_PATCH = (
    "# property: NonNegative\n"
    "--- a/specs/a.qnt\n"
    "+++ b/specs/a.qnt\n"
    "@@ -2,3 +2,3 @@\n"
    "   var n: int\n"
    "-  val limit = 10\n"
    "+  val limit = -1\n"
    "   def withinLimit(x) = x <= limit\n"
)

NOOP_PATCH = (
    "# property: NonNegative\n"
    "--- a/specs/a.qnt\n"
    "+++ b/specs/a.qnt\n"
    "@@ -5,3 +5,3 @@\n"
    "   action init = { n' = 0 }\n"
    "-  action step = { n' = n + 1 }\n"
    "+  action step = { n' = n + 1 }\n"
    "   val NonNegative = n >= 0 and withinLimit(n)\n"
)

BROKEN_PATCH = (
    "# property: NonNegative\n"
    "--- a/specs/a.qnt\n"
    "+++ b/specs/a.qnt\n"
    "@@ -1,3 +1,3 @@\n"
    "-  does not exist\n"
    "+  still wrong\n"
)

ILL_TYPED_PATCH = (
    "# property: NonNegative\n"
    "--- a/specs/a.qnt\n"
    "+++ b/specs/a.qnt\n"
    "@@ -5,3 +5,3 @@\n"
    "   action init = { n' = 0 }\n"
    "-  action step = { n' = n + 1 }\n"
    '+  action step = { n\' = "oops" }\n'
    "   val NonNegative = n >= 0 and withinLimit(n)\n"
)


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


class _FakeClock:
    """Deterministic monotonic clock controllable by tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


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
    evaluator_sha = hashlib.sha256(evaluator).hexdigest()
    quint_sha = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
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
            platform: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=platform,
                url=f"https://example.invalid/evaluator-{platform.value}.tar.gz",
                sha256=evaluator_sha,
                filename=f"evaluator-{platform.value}.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("quint_evaluator"),),
            )
            for platform in (Platform.LINUX_X86_64, Platform.DARWIN_ARM64)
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


def _write_out_json(request: ProcessRequest, payload: dict[str, object]) -> None:
    Path(_extract_flag(request.argv, "--out=")).write_text(json.dumps(payload), encoding="utf-8")


def _make_toolchain(tmp_path: Path) -> VerifyToolchain:
    return VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=tmp_path / "quint-home",
        java_bin_dir=tmp_path / "jre" / "bin",
        apalache_mc=tmp_path / "apalache" / "bin" / "apalache-mc",
        apalache_version="0.62.4",
    )


def _extract_probes(spec_text: str) -> list[tuple[str, str]]:
    """Return `(probe_name, property_name)` pairs injected into `spec_text`."""
    return re.findall(r"\bdef\s+(smolquint_probe_\d+)\s*=\s*([\w:]+)", spec_text)


def _spec_contains(request: ProcessRequest, needle: str) -> bool:
    """Read the spec path from `request` synchronously and check whether `needle` is present."""
    return needle in Path(request.argv[-1]).read_text(encoding="utf-8")


def _val_decl(decl_id: int, name: str, expr: dict[str, object]) -> dict[str, object]:
    return {"id": decl_id, "kind": "def", "name": name, "qualifier": "val", "expr": expr}


def _probe_decl(decl_id: int, expr_id: int, prop_name: str) -> dict[str, object]:
    return {
        "id": decl_id,
        "kind": "def",
        "name": "smolquint_probe_0",
        "qualifier": "def",
        "expr": {"id": expr_id, "kind": "name", "name": prop_name},
    }


def _ir_doc(modules: list[dict[str, object]], table: Mapping[str, object]) -> dict[str, object]:
    return {
        "stage": "typechecking",
        "warnings": [],
        "modules": modules,
        "table": table,
        "errors": [],
    }


async def _run_preflight(
    tmp_path: Path,
    project: Path,
    handler: Callable[[ProcessRequest], ProcessResult],
    *,
    patch_applier: UnifiedDiffPatchApplier | FakePatchApplier | None = None,
) -> tuple[MutantPreflightResult, ...]:
    cfg = load_config(project)
    return await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances={inst.name: inst for inst in cfg.verify.instances},
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(handler),
        patch_applier=UnifiedDiffPatchApplier() if patch_applier is None else patch_applier,
        configured_specs=cfg.specs,
    )


def _base_counter_ir(  # noqa: PLR0913  Configurable synthetic Quint 0.35 IR builder.
    *,
    id_offset: int = 0,
    reorder: bool = False,
    limit_value: int = 10,
    prop_is_false: bool = False,
    step_delta: int = 1,
    probes: list[tuple[str, str]] | None = None,
) -> dict[str, object]:
    """Build realistic Quint 0.35 `typecheck --out` JSON for `BASE_SPEC` with probes."""
    o = id_offset
    var_n: dict[str, object] = {
        "id": o + 1,
        "kind": "var",
        "name": "n",
        "typeAnnotation": {"id": o + 2, "kind": "int"},
    }
    def_limit: dict[str, object] = {
        "id": o + 3,
        "kind": "def",
        "name": "limit",
        "qualifier": "val",
        "expr": {"id": o + 4, "kind": "int", "value": limit_value},
    }
    param_x: dict[str, object] = {"id": o + 6, "kind": "param", "name": "x"}
    def_within: dict[str, object] = {
        "id": o + 5,
        "kind": "def",
        "name": "withinLimit",
        "qualifier": "def",
        "expr": {
            "id": o + 7,
            "kind": "lambda",
            "params": [param_x],
            "qualifier": "val",
            "expr": {
                "id": o + 8,
                "kind": "app",
                "opcode": "ilte",
                "args": [
                    {"id": o + 9, "kind": "name", "name": "x"},
                    {"id": o + 10, "kind": "name", "name": "limit"},
                ],
            },
        },
    }
    def_step: dict[str, object] = {
        "id": o + 11,
        "kind": "def",
        "name": "step",
        "qualifier": "action",
        "expr": {"id": o + 12, "kind": "int", "value": step_delta},
    }
    prop_expr: dict[str, object] = (
        {"id": o + 14, "kind": "bool", "value": False}
        if prop_is_false
        else {
            "id": o + 14,
            "kind": "app",
            "opcode": "and",
            "args": [
                {
                    "id": o + 15,
                    "kind": "app",
                    "opcode": "igte",
                    "args": [
                        {"id": o + 16, "kind": "name", "name": "n"},
                        {"id": o + 17, "kind": "int", "value": 0},
                    ],
                },
                {
                    "id": o + 18,
                    "kind": "app",
                    "opcode": "withinLimit",
                    "args": [{"id": o + 19, "kind": "name", "name": "n"}],
                },
            ],
        }
    )
    def_prop: dict[str, object] = {
        "id": o + 13,
        "kind": "def",
        "name": "NonNegative",
        "qualifier": "val",
        "expr": prop_expr,
    }
    def_bounded: dict[str, object] = {
        "id": o + 20,
        "kind": "def",
        "name": "Bounded",
        "qualifier": "val",
        "expr": {"id": o + 21, "kind": "bool", "value": True},
    }
    decls: list[dict[str, object]] = [
        var_n,
        def_limit,
        def_within,
        def_step,
        def_prop,
        def_bounded,
    ]
    table: dict[str, object] = {
        str(o + 9): {"id": o + 6, "kind": "param", "name": "x"},
        str(o + 10): {"id": o + 3, "kind": "def", "name": "limit", "depth": 0},
        str(o + 16): {"id": o + 1, "kind": "var", "name": "n"},
        str(o + 18): {"id": o + 5, "kind": "def", "name": "withinLimit", "depth": 0},
        str(o + 19): {"id": o + 1, "kind": "var", "name": "n"},
    }
    targets_by_name = {"NonNegative": (o + 13, "def"), "Bounded": (o + 20, "def")}
    next_probe_id = o + 30
    for probe_name, prop_name in probes or [("smolquint_probe_0", "NonNegative")]:
        expr_id = next_probe_id + 1
        decls.append(
            {
                "id": next_probe_id,
                "kind": "def",
                "name": probe_name,
                "qualifier": "def",
                "expr": {"id": expr_id, "kind": "name", "name": prop_name},
            }
        )
        if prop_name in targets_by_name:
            target_id, target_kind = targets_by_name[prop_name]
            table[str(expr_id)] = {
                "id": target_id,
                "kind": target_kind,
                "name": prop_name,
                "depth": 0,
            }
        next_probe_id += 2
    if reorder:
        decls.reverse()

    return {
        "stage": "typechecking",
        "warnings": [],
        "modules": [{"id": o + 100, "name": "counter", "declarations": decls}],
        "table": table,
        "types": {},
        "effects": {},
        "errors": [],
    }


def _counter_spec_typecheck_handler(request: ProcessRequest) -> ProcessResult:
    """Interpret synthetic `BASE_SPEC` edits into Quint 0.35 `--out` JSON."""
    spec_text = Path(request.argv[-1]).read_text(encoding="utf-8")
    if '"oops"' in spec_text:
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": [],
                "table": {},
                "types": {},
                "effects": {},
                "errors": [
                    {
                        "explanation": "Couldn't unify int and str",
                        "locs": [],
                    }
                ],
            },
        )
        return ProcessResult(returncode=1, stdout="", stderr="")
    limit_val = -1 if "val limit = -1" in spec_text else 10
    prop_false = "val NonNegative = false" in spec_text
    step_delta = -1 if "n - 1" in spec_text else 1
    is_mutated = limit_val != 10 or prop_false or step_delta != 1  # noqa: PLR2004  BASE_SPEC limit.
    payload = _base_counter_ir(
        id_offset=500 if is_mutated else 0,
        reorder=is_mutated,
        limit_value=limit_val,
        prop_is_false=prop_false,
        step_delta=step_delta,
        probes=_extract_probes(spec_text),
    )
    _write_out_json(request, payload)
    return ProcessResult(returncode=0, stdout="", stderr="")


class _PreflightVerifyFakeRunner(FakeProcessRunner):
    """Fake runner tracking exact ordering between typecheck preflight and Apalache calls."""

    def __init__(
        self,
        *,
        typecheck_handler: Callable[[ProcessRequest], ProcessResult] | None = None,
        clock: _FakeClock | None = None,
        typecheck_seconds: float = 0.0,
        verify_seconds: float = 0.0,
    ) -> None:
        self._tc_handler = typecheck_handler or _counter_spec_typecheck_handler
        self._clock = clock
        self._tc_seconds = typecheck_seconds
        self._verify_seconds = verify_seconds
        self.events: list[str] = []
        self.typecheck_calls: list[ProcessRequest] = []
        self.server_calls: list[ProcessRequest] = []
        self.verify_calls: list[ProcessRequest] = []
        super().__init__(handler=self._dispatch_run, start_handler=self._dispatch_start)

    def _dispatch_run(self, request: ProcessRequest) -> ProcessResult:
        self.typecheck_calls.append(request)
        self.events.append(f"typecheck:{Path(request.argv[-1]).name}")
        if self._clock is not None and self._tc_seconds > 0.0:
            self._clock.advance(self._tc_seconds)
        return self._tc_handler(request)

    def _dispatch_start(self, request: ProcessRequest) -> ManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            self.server_calls.append(request)
            self.events.append("server")
            port = int(_extract_flag(request.argv, "--port="))
            return FakeManagedProcess(owned_ports={port})
        self.verify_calls.append(request)
        if self._clock is not None and self._verify_seconds > 0.0:
            self._clock.advance(self._verify_seconds)
        inv = _extract_flag(request.argv, "--invariant=")
        is_mutant = "smolquint-mutant-" in request.argv[-1]
        self.events.append(f"verify:{'mutant:' if is_mutant else ''}{inv}")
        if inv == "Canary" or is_mutant:
            _write_out_json(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            return FakeManagedProcess(
                exit_result=ProcessResult(returncode=1, stdout="", stderr="")
            )
        _write_out_json(request, {"stage": "verifying", "status": "ok"})
        return FakeManagedProcess(exit_result=ProcessResult(returncode=0, stdout="", stderr=""))


def _make_project(
    root: Path,
    mutants: list[tuple[str, str]],
    *,
    spec_text: str = BASE_SPEC,
    main: str = "counter",
    invariants: str = '["NonNegative"]',
) -> Path:
    (root / "specs").mkdir(parents=True, exist_ok=True)
    (root / "mutants").mkdir(parents=True, exist_ok=True)
    (root / "specs" / "a.qnt").write_text(spec_text, encoding="utf-8")
    mutant_blocks: list[str] = []
    for name, patch_text in mutants:
        patch_rel = f"mutants/{name}.patch"
        (root / patch_rel).write_text(patch_text, encoding="utf-8")
        mutant_blocks.append(
            f'[[verify.mutants]]\nname = "{name}"\ninstance = "walk"\npatch = "{patch_rel}"\n'
        )
    (root / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/a.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "walk"\n'
        'spec = "specs/a.qnt"\n'
        f'main = "{main}"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        f"invariants = {invariants}\n"
        'canary = "Canary"\n'
        "\n" + "\n".join(mutant_blocks),
        encoding="utf-8",
    )
    return root


def _make_runtime(
    tmp_path: Path,
    *,
    runner: FakeProcessRunner,
    clock: _FakeClock | None = None,
    patch_applier: UnifiedDiffPatchApplier | FakePatchApplier | None = None,
) -> Runtime:
    pins, payloads = _test_pin_set()
    return Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=runner,
        pins=pins,
        port_allocator=FakePortAllocator(start=46_000),
        patch_applier=UnifiedDiffPatchApplier() if patch_applier is None else patch_applier,
        clock=clock or _FakeClock(),
    )


# ------------------------------------------------------------------ R1 AST ---


@pytest.mark.anyio
async def test_r1_refuses_direct_and_transitive_used_def_changes_with_exact_messages(
    tmp_path: Path,
) -> None:
    """R1 refuses changes to the named property or any used val/def with exact detail strings."""
    project = _make_project(
        tmp_path / "proj",
        [
            ("edit_prop", EDIT_PROP_PATCH),
            ("edit_helper", EDIT_HELPER_PATCH),
            ("good", GOOD_PATCH),
        ],
    )
    results = await _run_preflight(tmp_path, project, _counter_spec_typecheck_handler)

    assert [r.mutant.name for r in results] == ["edit_prop", "edit_helper", "good"]
    assert results[0].passed is False
    assert results[0].error is not None
    assert (
        results[0].error.detail
        == "mutant patch 'mutants/edit_prop.patch' changes the property it names: 'NonNegative'"
    )
    assert results[1].passed is False
    assert results[1].error is not None
    assert results[1].error.detail == (
        "mutant patch 'mutants/edit_helper.patch' changes 'limit', "
        "which property 'NonNegative' uses"
    )
    # Reordered declarations and shifted node IDs on `good` are ignored!
    assert results[2].passed is True
    assert results[2].error is None


@pytest.mark.anyio
async def test_r1_local_shadowing_const_override_var_and_typedef_are_allowed(
    tmp_path: Path,
) -> None:
    """Local shadowed vals, lambda params, const overrides, vars, and typedefs are not refused."""
    project = _make_project(tmp_path / "proj", [("good", GOOD_PATCH)])

    def build_ir(*, mutated: bool) -> dict[str, object]:
        o = 200 if mutated else 0
        # Top-level `val bump` changes in the mutant, while `NonNegative` defines a local
        # `val bump = 3` shadowing it (`depth = 1`) and uses `const MAX`, `var n`, and `type T`.
        top_bump: dict[str, object] = {
            "id": o + 1,
            "kind": "def",
            "name": "bump",
            "qualifier": "val",
            "expr": {"id": o + 2, "kind": "int", "value": 99 if mutated else 1},
        }
        const_max: dict[str, object] = {"id": o + 3, "kind": "const", "name": "MAX"}
        var_n: dict[str, object] = {
            "id": o + 4,
            "kind": "var",
            "name": "n",
            "typeAnnotation": {"id": o + 5, "kind": "int" if not mutated else "str"},
        }
        typedef_t: dict[str, object] = {
            "id": o + 6,
            "kind": "typedef",
            "name": "T",
            "type": {"id": o + 7, "kind": "int" if not mutated else "bool"},
        }
        local_bump_def: dict[str, object] = {
            "id": o + 10,
            "kind": "def",
            "name": "bump",
            "qualifier": "val",
            "expr": {"id": o + 11, "kind": "int", "value": 3},
        }
        prop_helper: dict[str, object] = {
            "id": o + 17,
            "kind": "def",
            "name": "helper_ok",
            "qualifier": "val",
            "doc": "updated helper doc" if mutated else "original helper doc",
            "expr": {"id": o + 18, "kind": "bool", "value": True},
        }
        prop_def: dict[str, object] = {
            "id": o + 8,
            "kind": "def",
            "name": "NonNegative",
            "qualifier": "val",
            "doc": "updated prop doc" if mutated else "original prop doc",
            "expr": {
                "id": o + 9,
                "kind": "let",
                "opdef": local_bump_def,
                "expr": {
                    "id": o + 12,
                    "kind": "app",
                    "opcode": "and",
                    "args": [
                        {
                            "id": o + 19,
                            "kind": "app",
                            "opcode": "ilt",
                            "args": [
                                {
                                    "id": o + 13,
                                    "kind": "app",
                                    "opcode": "iadd",
                                    "args": [
                                        {"id": o + 14, "kind": "name", "name": "n"},
                                        {"id": o + 15, "kind": "name", "name": "bump"},
                                    ],
                                },
                                {"id": o + 16, "kind": "name", "name": "MAX"},
                            ],
                        },
                        {"id": o + 23, "kind": "name", "name": "helper_ok"},
                    ],
                },
            },
        }
        # Pachinko-style instance override changes `MAX = 20` -> `MAX = 30` (exempt).
        override_param: dict[str, object] = {"id": o + 30, "kind": "param", "name": "MAX"}
        override_val: dict[str, object] = {
            "id": o + 31,
            "kind": "int",
            "value": 30 if mutated else 20,
        }
        walk_mod: dict[str, object] = {
            "id": o + 20,
            "kind": "module",
            "name": "counter",
            "declarations": [
                {
                    "id": o + 21,
                    "kind": "instance",
                    "protoName": "core",
                    "qualifiedName": None,
                    "overrides": [[override_param, override_val]],
                },
                {
                    "id": o + 32,
                    "kind": "def",
                    "name": "smolquint_probe_0",
                    "qualifier": "def",
                    "expr": {"id": o + 33, "kind": "name", "name": "NonNegative"},
                },
            ],
        }
        core_mod: dict[str, object] = {
            "id": o + 22,
            "name": "core",
            "declarations": [top_bump, const_max, var_n, typedef_t, prop_helper, prop_def],
        }
        table: dict[str, object] = {
            str(o + 14): {"id": o + 4, "kind": "var", "name": "n"},
            str(o + 15): {"id": o + 10, "kind": "def", "name": "bump", "depth": 1},
            str(o + 16): {"id": o + 3, "kind": "const", "name": "MAX"},
            str(o + 23): {"id": o + 17, "kind": "def", "name": "helper_ok", "depth": 0},
            str(o + 33): {"id": o + 8, "kind": "def", "name": "NonNegative", "depth": 0},
        }
        return {
            "stage": "typechecking",
            "warnings": [],
            "modules": [core_mod, walk_mod],
            "table": table,
            "types": {},
            "effects": {},
            "errors": [],
        }

    def handle(request: ProcessRequest) -> ProcessResult:
        spec_text = Path(request.argv[-1]).read_text(encoding="utf-8")
        _write_out_json(request, build_ir(mutated="n - 1" in spec_text))
        return ProcessResult(returncode=0, stdout="", stderr="")

    results = await _run_preflight(tmp_path, project, handle)
    assert len(results) == 1
    assert results[0].passed is True


@pytest.mark.anyio
async def test_probe_inserted_on_opening_brace_line_outside_comments_and_never_in_project(
    tmp_path: Path,
) -> None:
    """Probes land on `module <main> {` outside comments/strings in copies, never project files."""
    # 1. Comments and strings containing `module counter {` are masked; numbered probes land on the
    #    same line as the real `module counter {` (preserving line numbers) in disposable copies.
    commented_spec = (
        "// module counter {\n"
        "/* module counter {\n"
        " */\n"
        'module decoy { val s = "module counter {" }\n'
        "module counter {\n"
        "  var n: int\n"
        "  val limit = 10\n"
        "  def withinLimit(x) = x <= limit\n"
        "  action init = { n' = 0 }\n"
        "  action step = { n' = n + 1 }\n"
        "  val NonNegative = n >= 0 and withinLimit(n)\n"
        "  val Bounded = n <= 10\n"
        "  val Canary = n < 1\n"
        "}\n"
    )
    patch_first = (
        "# property: NonNegative\n"
        "--- a/specs/a.qnt\n"
        "+++ b/specs/a.qnt\n"
        "@@ -9,3 +9,3 @@\n"
        "   action init = { n' = 0 }\n"
        "-  action step = { n' = n + 1 }\n"
        "+  action step = { n' = n - 1 }\n"
        "   val NonNegative = n >= 0 and withinLimit(n)\n"
    )
    patch_bounded = patch_first.replace("# property: NonNegative", "# property: Bounded")
    project = _make_project(
        tmp_path / "probe_place",
        [("m1", patch_first), ("m2", patch_bounded)],
        spec_text=commented_spec,
        invariants='["NonNegative", "Bounded"]',
    )
    seen_calls: list[tuple[Path, str]] = []

    def inspect_handler(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        seen_calls.append((spec_path, spec_path.read_text(encoding="utf-8")))
        return _counter_spec_typecheck_handler(request)

    results = await _run_preflight(tmp_path, project, inspect_handler)
    assert [r.passed for r in results] == [True, True]
    expected_calls = 3  # 1 original (2 numbered probes) + 2 mutants (1 probe each)
    assert len(seen_calls) == expected_calls

    orig_path, orig_text = seen_calls[0]
    assert not orig_path.resolve().is_relative_to(project.resolve())
    assert orig_text.splitlines()[4] == (
        "module counter { def smolquint_probe_0 = NonNegative def smolquint_probe_1 = Bounded "
    )
    assert len(orig_text.splitlines()) == len(commented_spec.splitlines())
    for seen_path, seen_text in seen_calls[1:]:
        assert not seen_path.resolve().is_relative_to(project.resolve())
        assert len(_extract_probes(seen_text)) == 1
        assert len(seen_text.splitlines()) == len(commented_spec.splitlines())
    for seen_path, _ in seen_calls:
        assert not seen_path.exists()
    assert (project / "specs" / "a.qnt").read_text(encoding="utf-8") == commented_spec

    # 2. `main` living in an imported file is probed there; project files stay untouched.
    imp_proj = tmp_path / "imported_main"
    (imp_proj / "specs").mkdir(parents=True)
    (imp_proj / "mutants").mkdir()
    (imp_proj / "specs" / "base.qnt").write_text(BASE_SPEC, encoding="utf-8")
    (imp_proj / "specs" / "entry.qnt").write_text(
        'import counter.* from "./base"\nmodule wrapper {}\n',
        encoding="utf-8",
    )
    (imp_proj / "mutants" / "m.patch").write_text(
        GOOD_PATCH.replace("specs/a.qnt", "specs/base.qnt"),
        encoding="utf-8",
    )
    (imp_proj / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/entry.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "walk"\nspec = "specs/entry.qnt"\nmain = "counter"\n'
        'init = "init"\nstep = "step"\nmax_steps = 5\ninvariants = ["NonNegative"]\n'
        'canary = "Canary"\n'
        "[[verify.mutants]]\n"
        'name = "m"\ninstance = "walk"\npatch = "mutants/m.patch"\n',
        encoding="utf-8",
    )
    probed_base_lines: list[str] = []

    def imported_handler(request: ProcessRequest) -> ProcessResult:
        base_text = (Path(request.argv[-1]).parent / "base.qnt").read_text(encoding="utf-8")
        probed_base_lines.append(base_text.splitlines()[0])
        _write_out_json(
            request,
            _base_counter_ir(
                id_offset=500 if "n - 1" in base_text else 0,
                probes=_extract_probes(base_text),
            ),
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    imp_res = await _run_preflight(tmp_path, imp_proj, imported_handler)
    assert imp_res[0].passed is True
    assert all(
        line.startswith("module counter { def smolquint_probe_0 = NonNegative ")
        for line in probed_base_lines
    )
    assert (imp_proj / "specs" / "base.qnt").read_text(encoding="utf-8") == BASE_SPEC


@pytest.mark.anyio
async def test_probe_reports_missing_main_module_in_original_and_mutant_copies(
    tmp_path: Path,
) -> None:
    """Missing `module <main> {` in the original spec or after patching fails clearly."""
    miss_orig = _make_project(tmp_path / "miss_orig", [("m", GOOD_PATCH)], main="absent_mod")
    miss_cfg = load_config(miss_orig)
    miss_runner = FakeProcessRunner()
    miss_res = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=miss_cfg.root,
        instances={inst.name: inst for inst in miss_cfg.verify.instances},
        mutants=miss_cfg.verify.mutants,
        runner=miss_runner,
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=miss_cfg.specs,
    )
    assert miss_res[0].passed is False
    assert miss_res[0].error is not None
    assert miss_res[0].error.detail is not None
    assert "module 'absent_mod' was not found in original spec 'specs/a.qnt'" in (
        miss_res[0].error.detail
    )
    assert miss_runner.calls == []

    rename_mod_patch = (
        "# property: NonNegative\n"
        "--- a/specs/a.qnt\n"
        "+++ b/specs/a.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        "-module counter {\n"
        "+module renamed_counter {\n"
        "   var n: int\n"
        "   val limit = 10\n"
    )
    miss_mut = _make_project(tmp_path / "miss_mut", [("m", rename_mod_patch)])
    miss_mut_res = await _run_preflight(tmp_path, miss_mut, _counter_spec_typecheck_handler)
    assert miss_mut_res[0].passed is False
    assert miss_mut_res[0].error is not None
    assert miss_mut_res[0].error.detail is not None
    assert "module 'counter' was not found in patched copy for mutant patch" in (
        miss_mut_res[0].error.detail
    )


@pytest.mark.anyio
async def test_resolved_declaration_in_another_module_is_compared_and_rebind_refused(
    tmp_path: Path,
) -> None:
    """Resolved probe targets in other modules are compared; rebinds fail; var/const pass."""
    # 1. Probe in `pachinko_walk` resolves via `table` to `base.NonNegative` (using `base.bound`).
    p1 = _make_project(
        tmp_path / "cross_mod",
        [("m", GOOD_PATCH.replace("# property: NonNegative", "# property: P::NonNegative"))],
        spec_text=BASE_SPEC.replace("module counter {", "module pachinko_walk {"),
        main="pachinko_walk",
        invariants='["P::NonNegative"]',
    )

    def handle_cross(request: ProcessRequest) -> ProcessResult:
        mutated = _spec_contains(request, "n - 1")
        o = 100 if mutated else 0
        modules = [
            {
                "id": o + 10,
                "name": "base",
                "declarations": [
                    _val_decl(
                        o + 1, "bound", {"id": o + 2, "kind": "int", "value": 99 if mutated else 5}
                    ),
                    _val_decl(
                        o + 3, "NonNegative", {"id": o + 4, "kind": "name", "name": "bound"}
                    ),
                ],
            },
            {
                "id": o + 14,
                "name": "pachinko_walk",
                "declarations": [_probe_decl(o + 15, o + 16, "P::NonNegative")],
            },
        ]
        table = {
            str(o + 4): {"id": o + 1, "kind": "def", "name": "bound", "depth": 0},
            str(o + 16): {"id": o + 3, "kind": "def", "name": "NonNegative", "depth": 0},
        }
        _write_out_json(request, _ir_doc(modules, table))
        return ProcessResult(returncode=0, stdout="", stderr="")

    res1 = await _run_preflight(tmp_path, p1, handle_cross)
    assert res1[0].passed is False
    assert res1[0].error is not None
    assert (
        res1[0].error.detail
        == "mutant patch 'mutants/m.patch' changes 'bound', which property 'P::NonNegative' uses"
    )

    # 2. Rebinding a helper to a different module is refused.
    p2 = _make_project(tmp_path / "rebind", [("m", GOOD_PATCH)])

    def handle_rebind(request: ProcessRequest) -> ProcessResult:
        mutated = _spec_contains(request, "n - 1")
        o = 100 if mutated else 0
        modules = [
            {
                "id": o + 10,
                "name": "mod_a",
                "declarations": [
                    _val_decl(o + 1, "limit", {"id": o + 2, "kind": "int", "value": 10})
                ],
            },
            {
                "id": o + 11,
                "name": "mod_b",
                "declarations": [
                    _val_decl(o + 3, "limit", {"id": o + 4, "kind": "int", "value": 10})
                ],
            },
            {
                "id": o + 12,
                "name": "counter",
                "declarations": [
                    _val_decl(
                        o + 5, "NonNegative", {"id": o + 6, "kind": "name", "name": "limit"}
                    ),
                    _probe_decl(o + 7, o + 8, "NonNegative"),
                ],
            },
        ]
        table = {
            str(o + 6): {
                "id": o + 3 if mutated else o + 1,
                "kind": "def",
                "name": "limit",
                "depth": 0,
            },
            str(o + 8): {"id": o + 5, "kind": "def", "name": "NonNegative", "depth": 0},
        }
        _write_out_json(request, _ir_doc(modules, table))
        return ProcessResult(returncode=0, stdout="", stderr="")

    res2 = await _run_preflight(tmp_path, p2, handle_rebind)
    assert res2[0].passed is False
    assert res2[0].error is not None
    assert (
        res2[0].error.detail
        == "mutant patch 'mutants/m.patch' changes the property it names: 'NonNegative'"
    )

    # 3. `var` / `const` probes pass integrity; diamond deps pass; unresolved probe fails.
    for prop_kind in ("var", "const"):

        def _kind_handler(request: ProcessRequest, *, kind: str = prop_kind) -> ProcessResult:
            o = 100 if _spec_contains(request, "n - 1") else 0
            decls = [
                {"id": o + 2, "kind": kind, "name": "NonNegative"},
                _probe_decl(o + 3, o + 4, "NonNegative"),
            ]
            table = {str(o + 4): {"id": o + 2, "kind": kind, "name": "NonNegative"}}
            _write_out_json(
                request, _ir_doc([{"id": o + 1, "name": "counter", "declarations": decls}], table)
            )
            return ProcessResult(returncode=0, stdout="", stderr="")

        assert (await _run_preflight(tmp_path, p2, _kind_handler))[0].passed is True

    def handle_diamond(request: ProcessRequest) -> ProcessResult:
        o = 100 if _spec_contains(request, "n - 1") else 0
        decls = [
            _val_decl(o + 1, "shared", {"id": o + 2, "kind": "int", "value": 1}),
            _val_decl(o + 3, "a", {"id": o + 4, "kind": "name", "name": "shared"}),
            _val_decl(o + 5, "b", {"id": o + 6, "kind": "name", "name": "shared"}),
            _val_decl(
                o + 7,
                "NonNegative",
                {
                    "id": o + 8,
                    "kind": "app",
                    "opcode": "and",
                    "args": [
                        {"id": o + 9, "kind": "name", "name": "a"},
                        {"id": o + 10, "kind": "name", "name": "b"},
                    ],
                },
            ),
            _probe_decl(o + 11, o + 12, "NonNegative"),
        ]
        table = {
            str(o + 4): {"id": o + 1, "kind": "def", "name": "shared", "depth": 0},
            str(o + 6): {"id": o + 1, "kind": "def", "name": "shared", "depth": 0},
            str(o + 9): {"id": o + 3, "kind": "def", "name": "a", "depth": 0},
            str(o + 10): {"id": o + 5, "kind": "def", "name": "b", "depth": 0},
            str(o + 12): {"id": o + 7, "kind": "def", "name": "NonNegative", "depth": 0},
        }
        _write_out_json(
            request, _ir_doc([{"id": o + 20, "name": "counter", "declarations": decls}], table)
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    assert (await _run_preflight(tmp_path, p2, handle_diamond))[0].passed is True

    def handle_unresolved_probe(request: ProcessRequest) -> ProcessResult:
        probe = {
            "id": 2,
            "kind": "def",
            "name": "smolquint_probe_0",
            "qualifier": "def",
            "expr": {"id": 3, "kind": "bool", "value": True},
        }
        _write_out_json(
            request, _ir_doc([{"id": 1, "name": "counter", "declarations": [probe]}], {})
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    unresolved_res = await _run_preflight(tmp_path, p2, handle_unresolved_probe)
    assert unresolved_res[0].passed is False
    assert unresolved_res[0].error is not None
    assert unresolved_res[0].error.detail is not None
    assert "could not be resolved in module 'counter' of original spec 'specs/a.qnt'" in (
        unresolved_res[0].error.detail
    )


@pytest.mark.anyio
async def test_r1_tupled_lambda_param_id_shift_passes_and_body_change_refused(
    tmp_path: Path,
) -> None:
    """Shifted `quintTupledLambdaParam<id>` suffixes pass; editing the lambda body is refused."""
    project = _make_project(tmp_path / "tupled", [("m", GOOD_PATCH)])

    def _make_handler(*, mutate_body: bool) -> Callable[[ProcessRequest], ProcessResult]:
        def _handler(request: ProcessRequest) -> ProcessResult:
            mutated = _spec_contains(request, "n - 1")
            o = 500 if mutated else 0
            param_name = f"quintTupledLambdaParam{o + 17}"
            opcode = "ilt" if (mutated and mutate_body) else "igte"
            prop_expr: dict[str, object] = {
                "id": o + 10,
                "kind": "app",
                "opcode": "forall",
                "args": [
                    {"id": o + 11, "kind": "name", "name": "pairs"},
                    {
                        "id": o + 12,
                        "kind": "lambda",
                        "qualifier": "val",
                        "params": [{"id": o + 17, "kind": "param", "name": param_name}],
                        "expr": {
                            "id": o + 18,
                            "kind": "app",
                            "opcode": opcode,
                            "args": [
                                {"id": o + 19, "kind": "name", "name": param_name},
                                {"id": o + 20, "kind": "int", "value": 0},
                            ],
                        },
                    },
                ],
            }
            decls = [
                _val_decl(o + 5, "NonNegative", prop_expr),
                _probe_decl(o + 30, o + 31, "NonNegative"),
            ]
            table = {
                str(o + 19): {"id": o + 17, "kind": "param", "name": param_name},
                str(o + 31): {"id": o + 5, "kind": "def", "name": "NonNegative", "depth": 0},
            }
            _write_out_json(
                request,
                _ir_doc([{"id": o + 1, "name": "counter", "declarations": decls}], table),
            )
            return ProcessResult(returncode=0, stdout="", stderr="")

        return _handler

    ok_res = await _run_preflight(tmp_path, project, _make_handler(mutate_body=False))
    assert ok_res[0].passed is True

    bad_res = await _run_preflight(tmp_path, project, _make_handler(mutate_body=True))
    assert bad_res[0].passed is False
    assert bad_res[0].error is not None
    assert (
        bad_res[0].error.detail
        == "mutant patch 'mutants/m.patch' changes the property it names: 'NonNegative'"
    )


@pytest.mark.anyio
async def test_r1_user_helper_with_probe_prefix_is_still_checked(tmp_path: Path) -> None:
    """Only exact injected `(module, smolquint_probe_<k>)` probes are skipped, not user helpers."""
    project = _make_project(tmp_path / "probe_prefix", [("m", GOOD_PATCH)])

    def handle(request: ProcessRequest) -> ProcessResult:
        mutated = _spec_contains(request, "n - 1")
        o = 100 if mutated else 0
        decls = [
            _val_decl(
                o + 1,
                "smolquint_probe_helper",
                {"id": o + 2, "kind": "int", "value": 99 if mutated else 10},
            ),
            _val_decl(
                o + 3,
                "NonNegative",
                {"id": o + 4, "kind": "name", "name": "smolquint_probe_helper"},
            ),
            _probe_decl(o + 5, o + 6, "NonNegative"),
        ]
        table = {
            str(o + 4): {
                "id": o + 1,
                "kind": "def",
                "name": "smolquint_probe_helper",
                "depth": 0,
            },
            str(o + 6): {"id": o + 3, "kind": "def", "name": "NonNegative", "depth": 0},
        }
        _write_out_json(
            request,
            _ir_doc([{"id": o + 10, "name": "counter", "declarations": decls}], table),
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    res = await _run_preflight(tmp_path, project, handle)
    assert res[0].passed is False
    assert res[0].error is not None
    assert res[0].error.detail == (
        "mutant patch 'mutants/m.patch' changes 'smolquint_probe_helper', "
        "which property 'NonNegative' uses"
    )


@pytest.mark.anyio
async def test_r1_string_literal_spelled_like_generated_param_name_is_compared_in_full(
    tmp_path: Path,
) -> None:
    """Only names lose the generated `<id>` suffix; a changed string literal is refused."""
    project = _make_project(tmp_path / "literal", [("m", GOOD_PATCH)])

    def _make_handler(*, mutate_literal: bool) -> Callable[[ProcessRequest], ProcessResult]:
        def _handler(request: ProcessRequest) -> ProcessResult:
            changed = mutate_literal and _spec_contains(request, "n - 1")
            literal = f"quintTupledLambdaParam{2 if changed else 1}"
            decls = [
                _val_decl(1, "NonNegative", {"id": 2, "kind": "str", "value": literal}),
                _probe_decl(3, 4, "NonNegative"),
            ]
            table = {"4": {"id": 1, "kind": "def", "name": "NonNegative", "depth": 0}}
            _write_out_json(
                request, _ir_doc([{"id": 5, "name": "counter", "declarations": decls}], table)
            )
            return ProcessResult(returncode=0, stdout="", stderr="")

        return _handler

    ok_res = await _run_preflight(tmp_path, project, _make_handler(mutate_literal=False))
    assert ok_res[0].passed is True

    bad_res = await _run_preflight(tmp_path, project, _make_handler(mutate_literal=True))
    assert bad_res[0].error is not None
    assert (
        bad_res[0].error.detail
        == "mutant patch 'mutants/m.patch' changes the property it names: 'NonNegative'"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("deep_name", ["NonNegative", "helper"])
async def test_definition_nested_too_deeply_to_compare_is_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deep_name: str,
) -> None:
    """A property or helper past the recursion limit fails its mutant instead of crashing."""
    project = _make_project(tmp_path / "deep", [("m", GOOD_PATCH)])
    deep: dict[str, object] = {"id": 10, "kind": "bool", "value": True}
    for node_id in range(11, 11 + sys.getrecursionlimit()):
        deep = {"id": node_id, "kind": "app", "opcode": "not", "args": [deep]}
    reference: dict[str, object] = {"id": 5, "kind": "name", "name": "helper"}
    decls = [
        _val_decl(1, "helper", deep if deep_name == "helper" else {"id": 2, "kind": "bool"}),
        _val_decl(3, "NonNegative", reference if deep_name == "helper" else deep),
        _probe_decl(6, 7, "NonNegative"),
    ]
    table = {
        "5": {"id": 1, "kind": "def", "name": "helper", "depth": 0},
        "7": {"id": 3, "kind": "def", "name": "NonNegative", "depth": 0},
    }
    data = _ir_doc([{"id": 8, "name": "counter", "declarations": decls}], table)

    async def _deep_ir(*, spec_relpath: Path, **_kwargs: object) -> TypecheckIrResult:
        return TypecheckIrResult(spec_relpath, True, 0, "", "", data=data)  # noqa: FBT003

    monkeypatch.setattr(mutants_module, "typecheck_spec_ir", _deep_ir)
    res = await _run_preflight(tmp_path, project, _counter_spec_typecheck_handler)

    assert res[0].error is not None
    assert res[0].error.outcome is VerifyOutcome.TOOL_ERROR
    assert res[0].error.detail == (
        "tool error: property 'NonNegative', or a definition it uses, is nested too deeply "
        "to compare with mutant patch 'mutants/m.patch'"
    )


# ----------------------------------------------------------- R2 + R4 CLI ---


def test_r2_r4_passing_preflight_runs_before_apalache_is_silent_and_counts_in_total(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing preflight runs before Apalache, prints nothing, and counts in summary total."""
    project = _make_project(tmp_path / "proj", [("m1", GOOD_PATCH)])
    clock = _FakeClock(start=10.0)
    runner = _PreflightVerifyFakeRunner(clock=clock, typecheck_seconds=1.5, verify_seconds=2.0)
    runtime = _make_runtime(tmp_path, runner=runner, clock=clock)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    res = _cli_runner().invoke(cli_module.app, ["verify"])

    assert res.exit_code == VERIFY_EXIT_OK, res.output
    assert res.stderr == ""
    # All typecheck calls (1 original + 1 mutant) finished BEFORE any Apalache server/verify call.
    expected_tc_calls = 2
    assert len(runner.typecheck_calls) == expected_tc_calls
    first_non_tc_idx = next(
        idx for idx, ev in enumerate(runner.events) if not ev.startswith("typecheck:")
    )
    assert first_non_tc_idx == expected_tc_calls
    assert all(ev.startswith("typecheck:") for ev in runner.events[:first_non_tc_idx])
    # Passing preflight printed nothing; stdout begins with the first check (canary).
    stdout_lines = res.stdout.splitlines()
    assert stdout_lines[0].startswith("HELD canary:walk:Canary ")
    # Total wall time includes 2 * 1.5s preflight + 3 * 2.0s verify = 9.0s.
    assert "Verified 3 check(s) in 9.0s: 3 held, 0 violated, 0 tool error(s)." in stdout_lines[-1]
    assert (project / "specs" / "a.qnt").read_text(encoding="utf-8") == BASE_SPEC


def test_r2_failing_preflight_finishes_all_prints_config_order_stops_before_apalache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failing preflight runs all mutants, prints config-order errors, and skips Apalache."""
    bad_header_patch = GOOD_PATCH.replace("# property: NonNegative", "# property: UnknownInv")
    project = _make_project(
        tmp_path / "proj",
        [
            ("m_bad_header", bad_header_patch),
            ("m_bad_patch", BROKEN_PATCH),
            ("m_good", GOOD_PATCH),
            ("m_noop", NOOP_PATCH),
            ("m_ill_typed", ILL_TYPED_PATCH),
            ("m_edit_prop", EDIT_PROP_PATCH),
            ("m_edit_helper", EDIT_HELPER_PATCH),
        ],
    )
    receipt = tmp_path / "out" / "part-1.json"
    receipt.parent.mkdir(parents=True)
    # Seed a stale valid schema-2 receipt; it must be removed and not rewritten on preflight fail.
    receipt.write_text(
        json.dumps(
            {
                "format": "smolquint.verify.receipt",
                "schema_version": 2,
                "smolquint_version": "0.1.0",
                "part": {"index": 1, "total": 1},
                "platform": "linux-x86_64",
                "config_hash": "0" * 64,
                "pin_set_hash": "0" * 64,
                "pin_set": {
                    "quint_version": "0.35.0",
                    "evaluator_version": "v0.8.0",
                    "jre_version": "jdk-21.0.13.1+2",
                    "apalache_version": "0.62.4",
                },
                "outcome": "held",
                "checks": [],
            }
        ),
        encoding="utf-8",
    )

    runner = _PreflightVerifyFakeRunner()
    runtime = _make_runtime(tmp_path, runner=runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    res = _cli_runner().invoke(cli_module.app, ["verify", "--receipt", str(receipt)])

    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert res.stdout == ""
    assert runner.server_calls == []
    assert runner.verify_calls == []
    assert not receipt.exists()
    assert "Wrote receipt" not in res.output
    assert "Verified " not in res.output

    stderr_lines = res.stderr.splitlines()
    tool_error_lines = [line for line in stderr_lines if line.startswith("TOOL_ERROR ")]
    expected_ids = [
        "mutant:walk:m_bad_header",
        "mutant:walk:m_bad_patch",
        "mutant:walk:m_noop",
        "mutant:walk:m_ill_typed",
        "mutant:walk:m_edit_prop",
        "mutant:walk:m_edit_helper",
    ]
    assert len(tool_error_lines) == len(expected_ids)
    for line, expected_id in zip(tool_error_lines, expected_ids, strict=True):
        assert line.startswith(f"TOOL_ERROR {expected_id} (specs/a.qnt :: counter) in ")

    assert "not in instance 'walk' invariants" in res.stderr
    assert "Couldn't unify int and str" in res.stderr
    assert (
        "mutant patch 'mutants/m_edit_prop.patch' changes the property it names: 'NonNegative'"
        in res.stderr
    )
    expected_helper_msg = (
        "mutant patch 'mutants/m_edit_helper.patch' changes 'limit', "
        "which property 'NonNegative' uses"
    )
    assert expected_helper_msg in res.stderr
    assert stderr_lines[-1] == "Error: 6 of 7 mutant(s) failed preflight; no checks were run."
    assert (project / "specs" / "a.qnt").read_text(encoding="utf-8") == BASE_SPEC


@pytest.mark.parametrize(
    ("explanation", "expected_prefix"),
    [
        ("Unbound identifier brokenVar", "original spec 'specs/a.qnt' failed quint typecheck:"),
        (
            "Name 'NonNegative' not found",
            "property lookup in original spec 'specs/a.qnt' failed quint typecheck:",
        ),
        (
            "Failed to resolve in smolquint_probe_0",
            "property lookup in original spec 'specs/a.qnt' failed quint typecheck:",
        ),
    ],
)
def test_r2_original_spec_typecheck_failure_names_original_spec_not_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explanation: str,
    expected_prefix: str,
) -> None:
    """Original spec or property-lookup failures name the original spec and never blame patches."""
    project = _make_project(tmp_path / "proj", [("m1", GOOD_PATCH), ("m2", GOOD_PATCH)])

    def failing_orig_handler(request: ProcessRequest) -> ProcessResult:
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": [],
                "table": {},
                "errors": [{"explanation": explanation}],
            },
        )
        return ProcessResult(returncode=1, stdout="", stderr="")

    runner = _PreflightVerifyFakeRunner(typecheck_handler=failing_orig_handler)
    runtime = _make_runtime(tmp_path, runner=runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    res = _cli_runner().invoke(cli_module.app, ["verify"])

    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert len(runner.typecheck_calls) == 1
    assert runner.server_calls == []
    assert runner.verify_calls == []
    assert "TOOL_ERROR mutant:walk:m1 (specs/a.qnt :: counter) in " in res.stderr
    assert "TOOL_ERROR mutant:walk:m2 (specs/a.qnt :: counter) in " in res.stderr
    assert expected_prefix in res.stderr
    assert explanation in res.stderr
    assert "mutant patch" not in res.stderr
    assert "Error: 2 of 2 mutant(s) failed preflight; no checks were run." in res.stderr


# ----------------------------------------------------------- R2 Split scope ---


def test_r2_nonempty_part_without_mutants_still_preflights_all_mutants_and_empty_part_skips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-empty `--part` preflights ALL mutants; empty `--part` skips preflight and downloads."""
    project = _make_project(tmp_path / "proj", [("m_broken", NOOP_PATCH)])
    # Plan has 3 checks: instance:walk (part 1/3), canary:walk:Canary (part 2/3),
    # mutant:walk:m_broken (part 3/3). Part 1/3 has NO mutants assigned, yet MUST preflight all!
    receipt_p1 = tmp_path / "r1.json"
    runner_p1 = _PreflightVerifyFakeRunner()
    runtime_p1 = _make_runtime(tmp_path / "rt1", runner=runner_p1)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime_p1)
    monkeypatch.chdir(project)

    res_p1 = _cli_runner().invoke(
        cli_module.app, ["verify", "--part", "1/3", "--receipt", str(receipt_p1)]
    )
    assert res_p1.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert runner_p1.server_calls == []
    assert runner_p1.verify_calls == []
    assert not receipt_p1.exists()
    assert "TOOL_ERROR mutant:walk:m_broken" in res_p1.stderr
    assert "Error: 1 of 1 mutant(s) failed preflight; no checks were run." in res_p1.stderr

    # Empty part 4/4 skips both tool downloads and preflight, writing empty receipt (exit 0).
    receipt_empty = tmp_path / "r4.json"
    runner_empty = _PreflightVerifyFakeRunner()
    pins, payloads = _test_pin_set()
    dl_empty = FakeDownloader(payloads=payloads)
    runtime_empty = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "rt2" / "cache",
        downloader=dl_empty,
        process_runner=runner_empty,
        pins=pins,
        port_allocator=FakePortAllocator(start=46_200),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime_empty)

    res_empty = _cli_runner().invoke(
        cli_module.app, ["verify", "--part", "4/4", "--receipt", str(receipt_empty)]
    )
    assert res_empty.exit_code == VERIFY_EXIT_OK, res_empty.output
    assert dl_empty.calls == []
    assert runner_empty.typecheck_calls == []
    assert runner_empty.server_calls == []
    assert receipt_empty.is_file()


# ------------------------------------------- R3 Concurrency & Cancellation ---


@pytest.mark.anyio
async def test_r3_preflight_deduplicates_original_specs_and_caps_concurrency_at_four(
    tmp_path: Path,
) -> None:
    """Original spec runs once before mutants and at most 4 Quint runs execute concurrently."""
    mutant_count = 6
    expected_cap = 4
    project = _make_project(
        tmp_path / "proj",
        [(f"m{i}", GOOD_PATCH) for i in range(1, mutant_count + 1)],
    )
    cfg = load_config(project)
    instances = {inst.name: inst for inst in cfg.verify.instances}

    active = 0
    peak = 0
    original_calls = 0
    mutant_calls = 0
    gate = anyio.Event()

    async def concurrent_handler(request: ProcessRequest) -> ProcessResult:
        nonlocal active, peak, original_calls, mutant_calls
        if not _spec_contains(request, "n - 1"):
            assert mutant_calls == 0
            original_calls += 1
            return _counter_spec_typecheck_handler(request)
        mutant_calls += 1
        active += 1
        peak = max(peak, active)
        if peak >= expected_cap:
            gate.set()
        else:
            await gate.wait()
        try:
            return _counter_spec_typecheck_handler(request)
        finally:
            active -= 1

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(concurrent_handler),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )

    assert len(results) == mutant_count
    assert all(r.passed for r in results)
    assert original_calls == 1
    assert mutant_calls == mutant_count
    assert peak == expected_cap

    # Empty mutants list returns () immediately without invoking Quint.
    empty_runner = FakeProcessRunner()
    assert (
        await preflight_mutants(
            toolchain=_make_toolchain(tmp_path),
            project_root=tmp_path,
            instances={},
            mutants=(),
            runner=empty_runner,
            patch_applier=UnifiedDiffPatchApplier(),
        )
        == ()
    )
    assert empty_runner.calls == []


@pytest.mark.anyio
async def test_r3_reported_duration_measures_only_mutants_own_work_not_slot_or_original_wait(
    tmp_path: Path,
) -> None:
    """Failed mutant `duration_seconds` excludes original-spec time and limiter queue wait."""
    project = _make_project(
        tmp_path / "proj",
        [("m1", ILL_TYPED_PATCH), ("m2", ILL_TYPED_PATCH)],
    )
    cfg = load_config(project)
    instances = {inst.name: inst for inst in cfg.verify.instances}

    clock = _FakeClock(start=100.0)
    mutant_work_seconds = iter([2.0, 0.5])

    def timed_handler(request: ProcessRequest) -> ProcessResult:
        if not _spec_contains(request, '"oops"'):
            clock.advance(3.0)
        else:
            clock.advance(next(mutant_work_seconds))
        return _counter_spec_typecheck_handler(request)

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(timed_handler),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
        clock=clock,
        max_concurrency=1,
    )

    durations = sorted(
        res.error.duration_seconds
        for res in results
        if res.error is not None and res.error.duration_seconds is not None
    )
    assert durations == [0.5, 2.0]


@pytest.mark.anyio
async def test_r3_sigint_during_concurrent_preflight_stops_quint_removes_copies_and_omits_check_id(
    tmp_path: Path,
) -> None:
    """SIGINT during preflight prints no `during`, cancels tasks, and removes all copies."""
    expected_copies = 3
    project = _make_project(
        tmp_path / "proj",
        [("m1", GOOD_PATCH), ("m2", GOOD_PATCH), ("m3", GOOD_PATCH)],
    )
    copy_roots: list[Path] = []
    cancelled_count = 0
    sent_signal = False
    started_copies = 0

    async def blocking_typecheck(request: ProcessRequest) -> ProcessResult:
        nonlocal cancelled_count, sent_signal, started_copies
        spec_path = Path(request.argv[-1])
        if not _spec_contains(request, "n - 1"):
            return _counter_spec_typecheck_handler(request)
        copy_roots.append(spec_path.parent.parent)
        started_copies += 1
        if started_copies == expected_copies and not sent_signal:
            sent_signal = True
            os.kill(os.getpid(), signal.SIGINT)
        try:
            await anyio.sleep(60)
        except anyio.get_cancelled_exc_class():
            cancelled_count += 1
            raise
        return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

    runner = FakeProcessRunner(blocking_typecheck)
    runtime = _make_runtime(tmp_path, runner=runner)

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda ctx: run_verify(project, runtime, command_ctx=ctx),
            command_label="Verification",
        )

    assert exc_info.value.sig is signal.SIGINT
    assert exc_info.value.check_id is None
    assert str(exc_info.value) == "Verification interrupted by SIGINT."
    assert len(copy_roots) == expected_copies
    assert cancelled_count == expected_copies
    for root in copy_roots:
        assert not root.exists()


@pytest.mark.anyio
async def test_run_verify_raises_mutant_preflight_error_carrying_config_order_failures(
    tmp_path: Path,
) -> None:
    """`run_verify` raises `MutantPreflightError` with failed checks in config order."""
    project = _make_project(
        tmp_path / "proj",
        [("first_bad", NOOP_PATCH), ("second_ok", GOOD_PATCH), ("third_bad", EDIT_PROP_PATCH)],
    )
    emitted: list[str] = []
    runner = _PreflightVerifyFakeRunner()
    runtime = _make_runtime(tmp_path, runner=runner)

    with pytest.raises(MutantPreflightError) as exc_info:
        await run_verify(
            project,
            runtime,
            on_check_complete=lambda res: emitted.append(res.check_id),
        )

    assert str(exc_info.value) == "2 of 3 mutant(s) failed preflight; no checks were run."
    assert [f.check_id for f in exc_info.value.failures] == [
        mutant_check_id("walk", "first_bad"),
        mutant_check_id("walk", "third_bad"),
    ]
    assert emitted == [
        mutant_check_id("walk", "first_bad"),
        mutant_check_id("walk", "third_bad"),
    ]
    assert runner.server_calls == []
    assert runner.verify_calls == []


@pytest.mark.anyio
async def test_preflight_crlf_noop_rejected_and_copy_errors_are_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CRLF no-op patch is refused; TMPDIR/copy/snapshot OSErrors return TOOL_ERROR cleanly."""
    import tempfile as _tempfile  # noqa: PLC0415  Inject TMPDIR inside project cleanly.

    # 1. CRLF spec with a no-op patch (applier rewrites CRLF -> LF) is still rejected as no-op.
    crlf_proj = _make_project(
        tmp_path / "crlf",
        [("noop", NOOP_PATCH)],
        spec_text=BASE_SPEC.replace("\n", "\r\n"),
    )
    crlf_res = await _run_preflight(tmp_path, crlf_proj, _counter_spec_typecheck_handler)
    assert crlf_res[0].passed is False
    assert crlf_res[0].error is not None
    assert crlf_res[0].error.detail is not None
    assert "no-op patch" in crlf_res[0].error.detail

    # 2. OSError reading a copy in `_snapshot_changed` becomes TOOL_ERROR (no ExceptionGroup).
    missing_proj = _make_project(tmp_path / "rm_copy", [("m", GOOD_PATCH)])

    def remove_copied_spec(*, patch_text: str, target_root: Path, patch_path: Path) -> None:
        del patch_text, patch_path
        (target_root / "specs" / "a.qnt").unlink()

    oserr_res = await _run_preflight(
        tmp_path,
        missing_proj,
        _counter_spec_typecheck_handler,
        patch_applier=FakePatchApplier(handler=remove_copied_spec),
    )
    assert oserr_res[0].passed is False
    assert oserr_res[0].error is not None
    assert oserr_res[0].error.detail is not None
    assert "temporary spec copy setup failed" in oserr_res[0].error.detail

    # 3. Copy setup failure (TMPDIR inside project) reports TOOL_ERROR cleanly.
    inner_tmp = missing_proj / "inner-tmp"
    inner_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(inner_tmp))
    monkeypatch.setattr(_tempfile, "tempdir", None)
    setup_res = await _run_preflight(tmp_path, missing_proj, _counter_spec_typecheck_handler)
    assert setup_res[0].passed is False
    assert setup_res[0].error is not None
    assert setup_res[0].error.detail is not None
    assert "temporary spec copy setup failed" in setup_res[0].error.detail
