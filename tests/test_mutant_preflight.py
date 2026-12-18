# Copyright 2026 Steven Cutting
"""Offline tests for static mutant preflight and AST property integrity (decision 0030)."""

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
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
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
    UnifiedDiffPatchApplier,
    mutant_check_id,
    preflight_mutants,
)
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ManagedProcess, ProcessRequest, ProcessResult
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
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


def _base_counter_ir(
    *,
    id_offset: int = 0,
    reorder: bool = False,
    limit_value: int = 10,
    prop_is_false: bool = False,
    step_delta: int = 1,
) -> dict[str, object]:
    """Build realistic Quint 0.35 `typecheck --out` JSON for `BASE_SPEC`."""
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
    decls: list[dict[str, object]] = [var_n, def_limit, def_within, def_step, def_prop]
    if reorder:
        decls.reverse()

    table: dict[str, object] = {
        str(o + 9): {"id": o + 6, "kind": "param", "name": "x"},
        str(o + 10): {"id": o + 3, "kind": "def", "name": "limit", "depth": 0},
        str(o + 16): {"id": o + 1, "kind": "var", "name": "n"},
        str(o + 18): {"id": o + 5, "kind": "def", "name": "withinLimit", "depth": 0},
        str(o + 19): {"id": o + 1, "kind": "var", "name": "n"},
    }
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
    is_copy = "smolquint-mutant-" in request.argv[-1]
    limit_val = -1 if "val limit = -1" in spec_text else 10
    prop_false = "val NonNegative = false" in spec_text
    step_delta = -1 if "n - 1" in spec_text else 1
    payload = _base_counter_ir(
        id_offset=500 if is_copy else 0,
        reorder=is_copy,
        limit_value=limit_val,
        prop_is_false=prop_false,
        step_delta=step_delta,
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
    cfg = load_config(project)
    instances = {inst.name: inst for inst in cfg.verify.instances}

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(_counter_spec_typecheck_handler),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )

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
    cfg = load_config(project)
    instances = {inst.name: inst for inst in cfg.verify.instances}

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
                }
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
        is_copy = "smolquint-mutant-" in request.argv[-1]
        _write_out_json(request, build_ir(mutated=is_copy))
        return ProcessResult(returncode=0, stdout="", stderr="")

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(handle),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert len(results) == 1
    assert results[0].passed is True


@pytest.mark.anyio
async def test_r1_resolves_imported_instantiated_and_qualified_properties_and_catches_rebind(
    tmp_path: Path,
) -> None:
    """Property lookup checks main first, then imports/instances/exports, and catches rebinds."""
    # Case 1: Pachinko layout (`pachinko_walk` instantiating `pachinko(...)`) + edited helper.
    p1 = _make_project(
        tmp_path / "pachinko_like",
        [("m", GOOD_PATCH)],
        main="pachinko_walk",
        invariants='["P::NonNegative"]',
    )
    (p1 / "mutants" / "m.patch").write_text(
        GOOD_PATCH.replace("# property: NonNegative", "# property: P::NonNegative"),
        encoding="utf-8",
    )
    cfg1 = load_config(p1)

    def make_qualified_ir(*, mutated: bool) -> dict[str, object]:
        o = 100 if mutated else 0
        helper_def: dict[str, object] = {
            "id": o + 1,
            "kind": "def",
            "name": "bound",
            "qualifier": "val",
            "expr": {"id": o + 2, "kind": "int", "value": 99 if mutated else 5},
        }
        prop_def: dict[str, object] = {
            "id": o + 3,
            "kind": "def",
            "name": "NonNegative",
            "qualifier": "val",
            "expr": {"id": o + 4, "kind": "name", "name": "bound"},
        }
        return {
            "stage": "typechecking",
            "warnings": [],
            "modules": [
                {"id": o + 10, "name": "base", "declarations": [helper_def, prop_def]},
                {
                    "id": o + 11,
                    "name": "wrapper",
                    "declarations": [
                        {
                            "id": o + 12,
                            "kind": "import",
                            "protoName": "base",
                            "qualifiedName": "B",
                        },
                        {"id": o + 13, "kind": "export", "protoName": "B", "defName": "*"},
                    ],
                },
                {
                    "id": o + 14,
                    "name": "pachinko_walk",
                    "declarations": [
                        {
                            "id": o + 15,
                            "kind": "instance",
                            "protoName": "wrapper",
                            "qualifiedName": "P",
                            "overrides": [],
                        }
                    ],
                },
            ],
            "table": {
                str(o + 4): {"id": o + 1, "kind": "def", "name": "bound", "depth": 0},
            },
            "errors": [],
        }

    def handle_q(request: ProcessRequest) -> ProcessResult:
        is_copy = "smolquint-mutant-" in request.argv[-1]
        _write_out_json(request, make_qualified_ir(mutated=is_copy))
        return ProcessResult(returncode=0, stdout="", stderr="")

    res1 = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg1.root,
        instances={inst.name: inst for inst in cfg1.verify.instances},
        mutants=cfg1.verify.mutants,
        runner=FakeProcessRunner(handle_q),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg1.specs,
    )
    assert res1[0].passed is False
    assert res1[0].error is not None
    assert (
        res1[0].error.detail
        == "mutant patch 'mutants/m.patch' changes 'bound', which property 'P::NonNegative' uses"
    )

    # Case 2: Rebinding `NonNegative` from imported module to a shadowing def in `main` is refused.
    p2 = _make_project(tmp_path / "rebind", [("m", GOOD_PATCH)])
    cfg2 = load_config(p2)

    def handle_rebind(request: ProcessRequest) -> ProcessResult:
        is_copy = "smolquint-mutant-" in request.argv[-1]
        same_prop_expr: dict[str, object] = {
            "id": 50 if is_copy else 5,
            "kind": "bool",
            "value": True,
        }
        prop_in_core: dict[str, object] = {
            "id": 51 if is_copy else 6,
            "kind": "def",
            "name": "NonNegative",
            "qualifier": "val",
            "expr": same_prop_expr,
        }
        main_decls: list[dict[str, object]] = [
            {"id": 52 if is_copy else 7, "kind": "import", "protoName": "core", "defName": "*"},
        ]
        if is_copy:
            main_decls.append(
                {
                    "id": 53,
                    "kind": "def",
                    "name": "NonNegative",
                    "qualifier": "val",
                    "expr": {"id": 54, "kind": "bool", "value": True},
                }
            )
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": [
                    {"id": 60, "name": "core", "declarations": [prop_in_core]},
                    {"id": 61, "name": "counter", "declarations": main_decls},
                ],
                "table": {},
                "errors": [],
            },
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    res2 = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg2.root,
        instances={inst.name: inst for inst in cfg2.verify.instances},
        mutants=cfg2.verify.mutants,
        runner=FakeProcessRunner(handle_rebind),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg2.specs,
    )
    assert res2[0].passed is False
    assert res2[0].error is not None
    assert (
        res2[0].error.detail
        == "mutant patch 'mutants/m.patch' changes the property it names: 'NonNegative'"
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


def test_r2_original_spec_typecheck_failure_names_original_spec_not_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the original spec fails typecheck, mutants fail naming original spec, not patch."""
    project = _make_project(tmp_path / "proj", [("m1", GOOD_PATCH), ("m2", GOOD_PATCH)])

    def failing_orig_handler(request: ProcessRequest) -> ProcessResult:
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": [],
                "table": {},
                "errors": [{"explanation": "Unbound identifier brokenVar"}],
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
    assert "specs/a.qnt" in res.stderr
    assert "Unbound identifier brokenVar" in res.stderr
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
        is_copy = "smolquint-mutant-" in request.argv[-1]
        if not is_copy:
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
        if "smolquint-mutant-" not in request.argv[-1]:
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
        if "smolquint-mutant-" not in str(spec_path):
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
async def test_r1_single_import_diamond_missing_prop_and_helper_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover single-name import, diamond dep, missing orig prop, helper rebind, and copy setup."""
    import tempfile as _tempfile  # noqa: PLC0415  Inject TMPDIR inside project cleanly.

    project = _make_project(tmp_path / "diamond", [("m", GOOD_PATCH)])
    cfg = load_config(project)
    instances = {inst.name: inst for inst in cfg.verify.instances}

    def _ir_handler(
        builder: Callable[[bool], dict[str, object]],
    ) -> Callable[[ProcessRequest], ProcessResult]:
        def _handle(req: ProcessRequest) -> ProcessResult:
            _write_out_json(req, builder("smolquint-mutant-" in req.argv[-1]))
            return ProcessResult(returncode=0, stdout="", stderr="")

        return _handle

    # Single-name import (`import lib.NonNegative`) and diamond dep (`a`, `b` -> `shared`).
    def diamond_ir(*, mutated: bool) -> dict[str, object]:
        o = 100 if mutated else 0
        shared_def: dict[str, object] = {
            "id": o + 1,
            "kind": "def",
            "name": "shared",
            "qualifier": "val",
            "expr": {"id": o + 2, "kind": "int", "value": 1},
        }
        a_def: dict[str, object] = {
            "id": o + 3,
            "kind": "def",
            "name": "a",
            "qualifier": "val",
            "expr": {"id": o + 4, "kind": "name", "name": "shared"},
        }
        b_def: dict[str, object] = {
            "id": o + 5,
            "kind": "def",
            "name": "b",
            "qualifier": "val",
            "expr": {"id": o + 6, "kind": "name", "name": "shared"},
        }
        prop_def: dict[str, object] = {
            "id": o + 7,
            "kind": "def",
            "name": "NonNegative",
            "qualifier": "val",
            "expr": {
                "id": o + 8,
                "kind": "app",
                "opcode": "and",
                "args": [
                    {"id": o + 9, "kind": "name", "name": "a"},
                    {"id": o + 10, "kind": "name", "name": "b"},
                ],
            },
        }
        return {
            "stage": "typechecking",
            "warnings": [],
            "modules": [
                {"id": o + 24, "name": "helpers", "declarations": []},
                {
                    "id": o + 25,
                    "name": "lib",
                    "declarations": [shared_def, a_def, b_def, prop_def],
                },
                {
                    "id": o + 26,
                    "name": "counter",
                    "declarations": [
                        {"id": o + 27, "kind": "import", "protoName": "helpers", "defName": "*"},
                        {"id": o + 28, "kind": "import", "protoName": "helpers"},
                        {
                            "id": o + 29,
                            "kind": "import",
                            "protoName": "lib",
                            "defName": "Other",
                        },
                        {
                            "id": o + 30,
                            "kind": "import",
                            "protoName": "lib",
                            "defName": "NonNegative",
                        },
                    ],
                },
            ],
            "table": {
                str(o + 4): {"id": o + 1, "kind": "def", "name": "shared", "depth": 0},
                str(o + 6): {"id": o + 1, "kind": "def", "name": "shared", "depth": 0},
                str(o + 9): {"id": o + 3, "kind": "def", "name": "a", "depth": 0},
                str(o + 10): {"id": o + 5, "kind": "def", "name": "b", "depth": 0},
            },
            "errors": [],
        }

    res_diamond = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(_ir_handler(lambda mutated: diamond_ir(mutated=mutated))),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert res_diamond[0].passed is True

    # Missing module/property in original spec names the original spec, not the patch.
    empty_spec_ir: dict[str, object] = {
        "stage": "typechecking",
        "warnings": [],
        "modules": [],
        "table": {},
        "errors": [],
    }
    res_missing = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(_ir_handler(lambda _mutated: empty_spec_ir)),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert res_missing[0].passed is False
    assert res_missing[0].error is not None
    assert res_missing[0].error.detail is not None
    assert "was not found in module 'counter' of original spec 'specs/a.qnt'" in (
        res_missing[0].error.detail
    )
    assert "mutant patch" not in res_missing[0].error.detail

    # Helper rebinding (same syntax `limit`, resolves to a different module in the mutant) refused.
    def rebind_helper_ir(*, mutated: bool) -> dict[str, object]:
        o = 100 if mutated else 0
        lim_a: dict[str, object] = {
            "id": o + 1,
            "kind": "def",
            "name": "limit",
            "qualifier": "val",
            "expr": {"id": o + 2, "kind": "int", "value": 10},
        }
        lim_b: dict[str, object] = {
            "id": o + 3,
            "kind": "def",
            "name": "limit",
            "qualifier": "val",
            "expr": {"id": o + 4, "kind": "int", "value": 10},
        }
        prop: dict[str, object] = {
            "id": o + 5,
            "kind": "def",
            "name": "NonNegative",
            "qualifier": "val",
            "expr": {"id": o + 6, "kind": "name", "name": "limit"},
        }
        target_id = o + 3 if mutated else o + 1
        return {
            "stage": "typechecking",
            "warnings": [],
            "modules": [
                {"id": o + 10, "name": "mod_a", "declarations": [lim_a]},
                {"id": o + 11, "name": "mod_b", "declarations": [lim_b]},
                {"id": o + 12, "name": "counter", "declarations": [prop]},
            ],
            "table": {str(o + 6): {"id": target_id, "kind": "def", "name": "limit", "depth": 0}},
            "errors": [],
        }

    res_rebind = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(_ir_handler(lambda mutated: rebind_helper_ir(mutated=mutated))),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert res_rebind[0].passed is False
    assert res_rebind[0].error is not None
    assert (
        res_rebind[0].error.detail
        == "mutant patch 'mutants/m.patch' changes the property it names: 'NonNegative'"
    )

    # Copy setup failure (TMPDIR inside project) reports TOOL_ERROR cleanly.
    inner_tmp = project / "inner-tmp"
    inner_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(inner_tmp))
    monkeypatch.setattr(_tempfile, "tempdir", None)
    setup_res = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances=instances,
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(_counter_spec_typecheck_handler),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert setup_res[0].passed is False
    assert setup_res[0].error is not None
    assert setup_res[0].error.detail is not None
    assert "temporary spec copy setup failed" in setup_res[0].error.detail


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("shape", "expect_refused"),
    [
        ("export_alias", True),
        ("instance_alias_then_import", True),
        ("import_then_instance_alias", False),
    ],
)
async def test_r1_local_alias_takes_precedence_over_global_module_with_same_name(
    tmp_path: Path,
    shape: str,
    *,
    expect_refused: bool,
) -> None:
    """Earlier local aliases override global modules in declaration order, never retroactively."""
    project = _make_project(tmp_path / shape, [("m", GOOD_PATCH)], invariants='["Inv"]')
    (project / "mutants" / "m.patch").write_text(
        GOOD_PATCH.replace("# property: NonNegative", "# property: Inv"),
        encoding="utf-8",
    )
    cfg = load_config(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        mutated = "smolquint-mutant-" in request.argv[-1]
        o = 100 if mutated else 0
        modules: list[dict[str, object]] = [
            {
                "id": o + 1,
                "name": "base",
                "declarations": [
                    {
                        "id": o + 2,
                        "kind": "def",
                        "name": "Inv",
                        "qualifier": "pureval",
                        "expr": {"id": o + 3, "kind": "bool", "value": not mutated},
                    }
                ],
            },
            {
                "id": o + 4,
                "name": "B",
                "declarations": [
                    {
                        "id": o + 5,
                        "kind": "def",
                        "name": "Inv",
                        "qualifier": "pureval",
                        "expr": {"id": o + 6, "kind": "bool", "value": False},
                    }
                ],
            },
        ]
        inst_alias: dict[str, object] = {
            "id": o + 8,
            "kind": "instance",
            "protoName": "base",
            "qualifiedName": "B",
            "overrides": [],
        }
        import_b_star: dict[str, object] = {
            "id": o + 9,
            "kind": "import",
            "protoName": "B",
            "defName": "*",
        }
        if shape == "export_alias":
            modules.extend(
                [
                    {
                        "id": o + 7,
                        "name": "wrapper",
                        "declarations": [
                            {
                                "id": o + 8,
                                "kind": "import",
                                "protoName": "base",
                                "qualifiedName": "B",
                            },
                            {"id": o + 9, "kind": "export", "protoName": "B", "defName": "*"},
                        ],
                    },
                    {
                        "id": o + 10,
                        "name": "counter",
                        "declarations": [
                            {
                                "id": o + 11,
                                "kind": "import",
                                "protoName": "wrapper",
                                "defName": "*",
                            }
                        ],
                    },
                ]
            )
        elif shape == "instance_alias_then_import":
            modules.append(
                {"id": o + 10, "name": "counter", "declarations": [inst_alias, import_b_star]}
            )
        else:
            modules.append(
                {"id": o + 10, "name": "counter", "declarations": [import_b_star, inst_alias]}
            )
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": modules,
                "table": {},
                "errors": [],
            },
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances={inst.name: inst for inst in cfg.verify.instances},
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(handle),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    if expect_refused:
        assert results[0].passed is False
        assert results[0].error is not None
        assert (
            results[0].error.detail
            == "mutant patch 'mutants/m.patch' changes the property it names: 'Inv'"
        )
    else:
        assert results[0].passed is True


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["multipart_qualifier", "local_qualified_def"])
async def test_r1_resolves_multipart_qualifiers_and_local_qualified_defs(
    tmp_path: Path,
    case: str,
) -> None:
    """`import base as A::B` (`A::B::Inv`) and local `pure val A::Inv` resolve cleanly."""
    prop_name = "A::B::Inv" if case == "multipart_qualifier" else "A::Inv"
    project = _make_project(
        tmp_path / case,
        [("m", GOOD_PATCH)],
        invariants=json.dumps([prop_name]),
    )
    (project / "mutants" / "m.patch").write_text(
        GOOD_PATCH.replace("# property: NonNegative", f"# property: {prop_name}"),
        encoding="utf-8",
    )
    cfg = load_config(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        o = 100 if "smolquint-mutant-" in request.argv[-1] else 0
        modules: list[dict[str, object]]
        if case == "multipart_qualifier":
            modules = [
                {
                    "id": o + 1,
                    "name": "base",
                    "declarations": [
                        {
                            "id": o + 2,
                            "kind": "def",
                            "name": "Inv",
                            "qualifier": "pureval",
                            "expr": {"id": o + 3, "kind": "bool", "value": True},
                        }
                    ],
                },
                {
                    "id": o + 4,
                    "name": "counter",
                    "declarations": [
                        {
                            "id": o + 5,
                            "kind": "import",
                            "protoName": "base",
                            "qualifiedName": "A::B",
                        }
                    ],
                },
            ]
        else:
            modules = [
                {
                    "id": o + 1,
                    "name": "counter",
                    "declarations": [
                        {
                            "id": o + 2,
                            "kind": "def",
                            "name": "A::Inv",
                            "qualifier": "pureval",
                            "expr": {"id": o + 3, "kind": "bool", "value": True},
                        }
                    ],
                }
            ]
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": modules,
                "table": {},
                "errors": [],
            },
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances={inst.name: inst for inst in cfg.verify.instances},
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(handle),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert results[0].passed is True


@pytest.mark.anyio
@pytest.mark.parametrize("prop_kind", ["var", "const"])
async def test_r1_var_and_const_properties_pass_integrity_unless_replaced(
    tmp_path: Path,
    prop_kind: str,
) -> None:
    """A `# property:` naming a `var` or `const` resolves and passes unless its binding changes."""
    project = _make_project(tmp_path / prop_kind, [("m", GOOD_PATCH)], invariants='["ok"]')
    (project / "mutants" / "m.patch").write_text(
        GOOD_PATCH.replace("# property: NonNegative", "# property: ok"),
        encoding="utf-8",
    )
    cfg = load_config(project)

    def handle_ok(request: ProcessRequest) -> ProcessResult:
        o = 100 if "smolquint-mutant-" in request.argv[-1] else 0
        _write_out_json(
            request,
            {
                "stage": "typechecking",
                "warnings": [],
                "modules": [
                    {
                        "id": o + 1,
                        "name": "counter",
                        "declarations": [{"id": o + 2, "kind": prop_kind, "name": "ok"}],
                    }
                ],
                "table": {},
                "errors": [],
            },
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    results = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instances={inst.name: inst for inst in cfg.verify.instances},
        mutants=cfg.verify.mutants,
        runner=FakeProcessRunner(handle_ok),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert results[0].passed is True


@pytest.mark.anyio
async def test_preflight_crlf_noop_rejected_and_snapshot_read_oserror_is_tool_error(
    tmp_path: Path,
) -> None:
    """No-op patch on a CRLF spec is refused, and snapshot read OSError returns TOOL_ERROR."""
    # 1. CRLF spec with a no-op patch (applier rewrites CRLF -> LF) is still rejected as no-op.
    crlf_proj = _make_project(
        tmp_path / "crlf",
        [("noop", NOOP_PATCH)],
        spec_text=BASE_SPEC.replace("\n", "\r\n"),
    )
    crlf_cfg = load_config(crlf_proj)
    crlf_res = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=crlf_cfg.root,
        instances={inst.name: inst for inst in crlf_cfg.verify.instances},
        mutants=crlf_cfg.verify.mutants,
        runner=FakeProcessRunner(_counter_spec_typecheck_handler),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=crlf_cfg.specs,
    )
    assert crlf_res[0].passed is False
    assert crlf_res[0].error is not None
    assert crlf_res[0].error.detail is not None
    assert "no-op patch" in crlf_res[0].error.detail

    # 2. OSError reading a copy in `_snapshot_changed` becomes TOOL_ERROR (no ExceptionGroup).
    missing_proj = _make_project(tmp_path / "rm_copy", [("m", GOOD_PATCH)])
    missing_cfg = load_config(missing_proj)

    def remove_copied_spec(*, patch_text: str, target_root: Path, patch_path: Path) -> None:
        del patch_text, patch_path
        (target_root / "specs" / "a.qnt").unlink()

    oserr_res = await preflight_mutants(
        toolchain=_make_toolchain(tmp_path),
        project_root=missing_cfg.root,
        instances={inst.name: inst for inst in missing_cfg.verify.instances},
        mutants=missing_cfg.verify.mutants,
        runner=FakeProcessRunner(_counter_spec_typecheck_handler),
        patch_applier=FakePatchApplier(handler=remove_copied_spec),
        configured_specs=missing_cfg.specs,
    )
    assert oserr_res[0].passed is False
    assert oserr_res[0].error is not None
    assert oserr_res[0].error.detail is not None
    assert "temporary spec copy setup failed" in oserr_res[0].error.detail
