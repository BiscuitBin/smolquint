# Copyright 2026 Steven Cutting
"""Offline tests for mutant checks, patch header parsing, patch seam, and cleanup."""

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
from smolquint.config import (
    CONFIG_FILENAME,
    VerifyMutantConfig,
    load_config,
)
from smolquint.errors import (
    ConfigError,
    MissingMutantPatchesError,
    MutantHeaderError,
    PatchApplyError,
)
from smolquint.fakes import (
    FakeDownloader,
    FakeManagedProcess,
    FakePatchApplier,
    FakePortAllocator,
    FakeProcessRunner,
)
from smolquint.mutants import (
    UnifiedDiffPatchApplier,
    classify_mutant_outcome,
    mutant_check_id,
    parse_mutant_header,
    verify_mutant,
)
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ManagedProcess, ProcessRequest, ProcessResult
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VERIFY_EXIT_VIOLATION,
    QuintVerifyStatus,
    VerifyCheckKind,
    VerifyOutcome,
    VerifyToolchain,
)
from smolquint.workflows import Runtime, run_verify

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]

COUNTER_SPEC = (
    "module counter {\n"
    "  var count: int\n"
    "\n"
    "  action init = {\n"
    "    count' = 0\n"
    "  }\n"
    "\n"
    "  action step = {\n"
    "    if (count < 3) {\n"
    "      count' = count + 1\n"
    "    } else {\n"
    "      count' = 3\n"
    "    }\n"
    "  }\n"
    "\n"
    "  val bounded_ok = count >= 0 and count <= 3\n"
    "  val non_negative = count >= 0\n"
    "  val canary_reaches_one = count < 1\n"
    "}\n"
)

EXCEED_BOUND_PATCH = (
    "# property: bounded_ok\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -8,6 +8,6 @@\n"
    "   action step = {\n"
    "     if (count < 3) {\n"
    "-      count' = count + 1\n"
    "+      count' = count + 2\n"
    "     } else {\n"
    "       count' = 3\n"
    "     }\n"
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


def _write_json_out(request: ProcessRequest, payload: dict[str, object]) -> None:
    out_path = Path(_extract_flag(request.argv, "--out="))
    out_path.write_text(json.dumps(payload), encoding="utf-8")


_CANARY = "canary_reaches_one"


def _default_counter_typecheck_ir() -> dict[str, object]:
    """Minimal valid Quint 0.35 `typecheck --out` IR declaring counter properties."""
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
                        "name": "bounded_ok",
                        "qualifier": "val",
                        "expr": {"id": 3, "kind": "bool", "value": True},
                    },
                    {
                        "id": 4,
                        "kind": "def",
                        "name": "non_negative",
                        "qualifier": "val",
                        "expr": {"id": 5, "kind": "bool", "value": True},
                    },
                    {
                        "id": 6,
                        "kind": "def",
                        "name": "canary_reaches_one",
                        "qualifier": "val",
                        "expr": {"id": 7, "kind": "bool", "value": False},
                    },
                ],
            }
        ],
        "table": {},
        "types": {},
        "effects": {},
        "errors": [],
    }


class _VerifyFakeRunner(FakeProcessRunner):
    """Fake async runner dispatching `start()` calls for Apalache server vs. supervised `quint`."""

    def __init__(
        self,
        quint_handler: Callable[[ProcessRequest], ProcessResult | ManagedProcess] | None = None,
    ) -> None:
        self._quint_handler = quint_handler
        self.server_calls: list[ProcessRequest] = []
        self.quint_calls: list[ProcessRequest] = []
        self.canary_calls: list[ProcessRequest] = []
        super().__init__(handler=self._dispatch_run, start_handler=self._dispatch_start)

    def _dispatch_run(self, request: ProcessRequest) -> ProcessResult:
        if len(request.argv) > 1 and request.argv[1] == "typecheck":
            _write_json_out(request, _default_counter_typecheck_ir())
        return ProcessResult(returncode=0, stdout="", stderr="")

    def _dispatch_start(self, request: ProcessRequest) -> ManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            self.server_calls.append(request)
            port = int(_extract_flag(request.argv, "--port="))
            return FakeManagedProcess(owned_ports={port})
        if f"--invariant={_CANARY}" in request.argv:
            # Instance canaries (ticket 08) always catch the vacuity probe here, so
            # these tests observe only instance and mutant invocations.
            self.canary_calls.append(request)
            _write_json_out(
                request,
                {
                    "stage": "verifying",
                    "status": "violation",
                    "message": "found a counterexample",
                    "trace": NON_EMPTY_TRACE,
                },
            )
            canary_result = ProcessResult(returncode=1, stdout="", stderr="")
            return FakeManagedProcess(exit_result=canary_result)
        self.quint_calls.append(request)
        if self._quint_handler is None:
            return FakeManagedProcess(
                exit_result=ProcessResult(returncode=0, stdout="", stderr="")
            )
        handled = self._quint_handler(request)
        if isinstance(handled, ProcessResult):
            return FakeManagedProcess(exit_result=handled)
        return handled


def _make_runtime(
    tmp_path: Path,
    *,
    process_runner: _VerifyFakeRunner,
    patch_applier: UnifiedDiffPatchApplier | FakePatchApplier | None = None,
) -> Runtime:
    pins, payloads = _test_pin_set()
    return Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "user-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=process_runner,
        pins=pins,
        port_allocator=FakePortAllocator(start=43_000),
        patch_applier=UnifiedDiffPatchApplier() if patch_applier is None else patch_applier,
    )


def _make_toolchain(tmp_path: Path) -> VerifyToolchain:
    return VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=tmp_path / "quint-home",
        java_bin_dir=tmp_path / "jre" / "bin",
        apalache_mc=tmp_path / "apalache" / "bin" / "apalache-mc",
        apalache_version="0.62.4",
    )


def _make_mutant_project(
    tmp_path: Path,
    *,
    patch_text: str = EXCEED_BOUND_PATCH,
    invariants: str = '["bounded_ok"]',
    mutant_toml: str | None = None,
) -> Path:
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "mutants").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text(COUNTER_SPEC, encoding="utf-8")
    (project / "mutants" / "exceed_bound.patch").write_text(patch_text, encoding="utf-8")
    mutants_block = (
        mutant_toml
        if mutant_toml is not None
        else (
            "[[verify.mutants]]\n"
            'name = "exceed_bound"\n'
            'instance = "counter_holds"\n'
            'patch = "mutants/exceed_bound.patch"\n'
        )
    )
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        f"invariants = {invariants}\n"
        'canary = "canary_reaches_one"\n'
        "\n"
        f"{mutants_block}",
        encoding="utf-8",
    )
    return project


# ------------------------------------------------------------------ config ---


def test_load_config_parses_verify_mutants_with_defaults_and_overrides(tmp_path: Path) -> None:
    """`[[verify.mutants]]` parses cleanly with default name/timeout and explicit overrides."""
    (tmp_path / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        'invariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "timeout_seconds = 90\n"
        "\n"
        "[[verify.mutants]]\n"
        'instance = "counter_holds"\n'
        'patch = "mutants/a.patch"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "custom_b"\n'
        'instance = "counter_holds"\n'
        'patch = "mutants/b.patch"\n'
        "timeout_seconds = 45.5\n",
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)
    assert cfg.verify.mutants == (
        VerifyMutantConfig(
            name="mutants/a.patch",
            instance="counter_holds",
            patch=Path("mutants/a.patch"),
            timeout_seconds=90.0,
        ),
        VerifyMutantConfig(
            name="custom_b",
            instance="counter_holds",
            patch=Path("mutants/b.patch"),
            timeout_seconds=45.5,
        ),
    )


def test_load_config_allows_empty_verify_mutants_list(tmp_path: Path) -> None:
    """An explicit empty `verify.mutants = []` loads as an empty tuple."""
    (tmp_path / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[verify]\n"
        "mutants = []\n"
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n',
        encoding="utf-8",
    )
    assert load_config(tmp_path).verify.mutants == ()


_BASE_INSTANCE = (
    "[[verify.instances]]\n"
    'name = "counter_holds"\n'
    'spec = "specs/counter.qnt"\n'
    'main = "counter"\ninit = "init"\nstep = "step"\n'
    'max_steps = 5\ninvariants = ["bounded_ok"]\n'
    'canary = "canary_reaches_one"\n'
)


@pytest.mark.parametrize(
    ("verify_toml", "match"),
    [
        (f"{_BASE_INSTANCE}[verify]\nmutants = 'nope'\n", "list"),
        (f"{_BASE_INSTANCE}[verify]\nmutants = ['a.patch']\n", "table"),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "m.patch"\nextra = 1\n'
            ),
            "Unknown",
        ),
        (f'{_BASE_INSTANCE}[[verify.mutants]]\npatch = "m.patch"\n', "instance"),
        (
            f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "no_such"\npatch = "m.patch"\n',
            "unknown verify instance",
        ),
        (
            '[[verify.mutants]]\ninstance = "counter_holds"\npatch = "m.patch"\n',
            "unknown verify instance",
        ),
        (f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n', "patch"),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "../escape.patch"\n'
            ),
            "escapes",
        ),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "/abs.patch"\n'
            ),
            "relative",
        ),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "bad\\u0000.patch"\n'
            ),
            "NUL",
        ),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\nname = "-bad"\n'
                'instance = "counter_holds"\npatch = "m.patch"\n'
            ),
            "name",
        ),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "m.patch"\ntimeout_seconds = 0\n'
            ),
            "timeout_seconds",
        ),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "mutants/a.patch"\n'
                '[[verify.mutants]]\ninstance = "counter_holds"\n'
                'patch = "./mutants/a.patch"\n'
            ),
            "Duplicate mutant patch",
        ),
        (
            (
                f'{_BASE_INSTANCE}[[verify.mutants]]\nname = "dup"\n'
                'instance = "counter_holds"\npatch = "mutants/a.patch"\n'
                '[[verify.mutants]]\nname = "dup"\n'
                'instance = "counter_holds"\npatch = "mutants/b.patch"\n'
            ),
            "Duplicate mutant name",
        ),
    ],
)
def test_load_config_rejects_invalid_verify_mutants(
    tmp_path: Path,
    verify_toml: str,
    match: str,
) -> None:
    """Invalid `[[verify.mutants]]` entries fail config loading with clear ConfigError."""
    (tmp_path / CONFIG_FILENAME).write_text(
        f'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n{verify_toml}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


# ----------------------------------------------------------- header parsing ---


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("# property: bounded_ok\n--- a/x.qnt\n+++ b/x.qnt\n", "bounded_ok"),
        ("Property: bounded_ok\n--- a/x.qnt\n+++ b/x.qnt\n", "bounded_ok"),
        ("#   PROPERTY :  M::bounded_ok  \ndiff --git a/x.qnt b/x.qnt\n", "M::bounded_ok"),
        ("# comment line\n\n# property: inv_1\n--- x.qnt\n+++ x.qnt\n", "inv_1"),
    ],
)
def test_parse_mutant_header_accepts_single_valid_property(header: str, expected: str) -> None:
    """Header parser extracts one valid Quint property before the diff body."""
    assert parse_mutant_header(header, patch_path=Path("mutants/m.patch")) == expected


@pytest.mark.parametrize(
    ("patch_text", "match"),
    [
        ("--- a/x.qnt\n+++ b/x.qnt\n@@ -1 +1 @@\n-a\n+b\n", "must name one property"),
        ("# just a comment\n--- a/x.qnt\n+++ b/x.qnt\n", "must name one property"),
        (
            "--- a/x.qnt\n+++ b/x.qnt\n@@ -1 +1 @@\n+# property: bounded_ok\n",
            "must name one property",
        ),
        ("# property:\n--- a/x.qnt\n+++ b/x.qnt\n", "empty property"),
        ("# property:   \n--- a/x.qnt\n+++ b/x.qnt\n", "empty property"),
        (
            "# property: inv_a\n# property: inv_b\n--- a/x.qnt\n+++ b/x.qnt\n",
            "multiple",
        ),
        (
            "# property: inv_a\nProperty: inv_a\n--- a/x.qnt\n+++ b/x.qnt\n",
            "multiple",
        ),
        ("# property: inv_a, inv_b\n--- a/x.qnt\n+++ b/x.qnt\n", "valid Quint identifier"),
        ("# property: inv_a inv_b\n--- a/x.qnt\n+++ b/x.qnt\n", "valid Quint identifier"),
        ("# property: true\n--- a/x.qnt\n+++ b/x.qnt\n", "valid Quint identifier"),
        ("# property: --invariant=foo\n--- a/x.qnt\n+++ b/x.qnt\n", "valid Quint identifier"),
        ("# property: bounded_ok\x00\n--- a/x.qnt\n", "NUL"),
    ],
)
def test_parse_mutant_header_rejects_missing_or_invalid_headers(
    patch_text: str,
    match: str,
) -> None:
    """Missing, empty, duplicate, in-hunk, or non-identifier headers raise MutantHeaderError."""
    with pytest.raises(MutantHeaderError, match=match):
        parse_mutant_header(patch_text, patch_path=Path("mutants/bad.patch"))


# ----------------------------------------------------------- patch applier ---


def test_unified_diff_applier_applies_git_and_plain_diffs_and_multi_hunk(tmp_path: Path) -> None:
    """UnifiedDiffPatchApplier handles git -p1, diff -u -p0, multi-hunk, and multi-file patches."""
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "counter.qnt").write_text(COUNTER_SPEC, encoding="utf-8")
    (tmp_path / "specs" / "helper.qnt").write_text("line1\n\nline3\nline4\n", encoding="utf-8")

    applier = UnifiedDiffPatchApplier()
    applier.apply(
        patch_text=EXCEED_BOUND_PATCH,
        target_root=tmp_path,
        patch_path=Path("mutants/exceed_bound.patch"),
    )
    assert "count' = count + 2" in (tmp_path / "specs" / "counter.qnt").read_text(encoding="utf-8")

    # Plain diff -u (-p0) with timestamps, blank stripped context line, multi-hunk insertion+edit.
    plain_patch = (
        "# property: bounded_ok\n"
        "--- specs/helper.qnt\t2026-01-01 00:00:00\n"
        "+++ specs/helper.qnt\t2026-01-01 00:00:01\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        "\n"
        "+inserted\n"
        " line3\n"
        "@@ -4 +5 @@\n"
        "-line4\n"
        "+line4_mutated\n"
    )
    applier.apply(
        patch_text=plain_patch,
        target_root=tmp_path,
        patch_path=Path("mutants/plain.patch"),
    )
    assert (tmp_path / "specs" / "helper.qnt").read_text(encoding="utf-8") == (
        "line1\n\ninserted\nline3\nline4_mutated\n"
    )


def test_unified_diff_applier_handles_no_trailing_newline_markers(tmp_path: Path) -> None:
    r"""`\\ No newline at end of file` markers preserve trailing-newline semantics accurately."""
    target = tmp_path / "a.qnt"
    target.write_text("first\nlast", encoding="utf-8")

    patch_add_nl = (
        "# property: p\n"
        "--- a/a.qnt\n"
        "+++ b/a.qnt\n"
        "@@ -1,2 +1,2 @@\n"
        " first\n"
        "-last\n"
        "\\ No newline at end of file\n"
        "+last_changed\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_add_nl,
        target_root=tmp_path,
        patch_path=Path("m.patch"),
    )
    assert target.read_text(encoding="utf-8") == "first\nlast_changed\n"

    patch_drop_nl = (
        "# property: p\n"
        "--- a/a.qnt\n"
        "+++ b/a.qnt\n"
        "@@ -1,2 +1,2 @@\n"
        " first\n"
        "-last_changed\n"
        "+last_no_nl\n"
        "\\ No newline at end of file\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_drop_nl,
        target_root=tmp_path,
        patch_path=Path("m2.patch"),
    )
    assert target.read_text(encoding="utf-8") == "first\nlast_no_nl"


@pytest.mark.parametrize(
    ("patch_text", "match"),
    [
        ("# property: bounded_ok\n", "no unified diff"),
        ("# property: bounded_ok\n--- a/specs/counter.qnt\n", "missing '\\+\\+\\+'"),
        (
            "# property: bounded_ok\n--- /dev/null\n+++ b/specs/new.qnt\n@@ -0,0 +1 @@\n+x\n",
            "existing spec files",
        ),
        (
            "# property: bounded_ok\n--- a/specs/a.qnt\n+++ b/specs/b.qnt\n@@ -1 +1 @@\n-x\n+y\n",
            "must match",
        ),
        (
            "# property: bounded_ok\n--- /etc/passwd\n+++ /etc/passwd\n@@ -1 +1 @@\n-x\n+y\n",
            "relative",
        ),
        (
            (
                "# property: bounded_ok\n--- a/../outside.qnt\n+++ b/../outside.qnt\n"
                "@@ -1 +1 @@\n-x\n+y\n"
            ),
            "escapes",
        ),
        (
            (
                "# property: bounded_ok\n--- a/specs/missing.qnt\n+++ b/specs/missing.qnt\n"
                "@@ -1 +1 @@\n-x\n+y\n"
            ),
            "does not exist",
        ),
        (
            "# property: bounded_ok\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n",
            "no hunks",
        ),
        (
            (
                "# property: bounded_ok\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n"
                "@@ bad header @@\n-x\n+y\n"
            ),
            "Malformed hunk header",
        ),
        (
            (
                "# property: bounded_ok\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n"
                "@@ -1,3 +1,3 @@\n-module counter {\n+module other {\n"
            ),
            "truncated",
        ),
        (
            (
                "# property: bounded_ok\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n"
                "@@ -1,1 +1,1 @@\n?unexpected\n"
            ),
            "Unexpected diff line",
        ),
        (
            (
                "# property: bounded_ok\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n"
                "@@ -1,1 +1,1 @@\n-wrong line\n+mutated\n"
            ),
            "does not match",
        ),
        (
            (
                "# property: bounded_ok\n--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n"
                "@@ -99,1 +99,1 @@\n-wrong\n+mutated\n"
            ),
            "out of range",
        ),
    ],
)
def test_unified_diff_applier_rejects_invalid_or_mismatched_patches(
    tmp_path: Path,
    patch_text: str,
    match: str,
) -> None:
    """Malformed, escaping, missing-target, or non-matching diffs raise PatchApplyError."""
    (tmp_path / "specs").mkdir()
    spec_file = tmp_path / "specs" / "counter.qnt"
    spec_file.write_text(COUNTER_SPEC, encoding="utf-8")

    with pytest.raises(PatchApplyError, match=match):
        UnifiedDiffPatchApplier().apply(
            patch_text=patch_text,
            target_root=tmp_path,
            patch_path=Path("mutants/bad.patch"),
        )
    assert spec_file.read_text(encoding="utf-8") == COUNTER_SPEC


def test_unified_diff_applier_rejects_symlink_target_in_copy(tmp_path: Path) -> None:
    """A symlink inside the target directory cannot be patched through."""
    outside = tmp_path / "outside.qnt"
    outside.write_text("module outside {}\n", encoding="utf-8")
    copy_root = tmp_path / "copy"
    copy_root.mkdir()
    (copy_root / "link.qnt").symlink_to(outside)

    patch_text = (
        "# property: p\n--- a/link.qnt\n+++ b/link.qnt\n@@ -1 +1 @@\n-module outside {}\n+x\n"
    )
    with pytest.raises(PatchApplyError, match=r"regular file|escapes"):
        UnifiedDiffPatchApplier().apply(
            patch_text=patch_text,
            target_root=copy_root,
            patch_path=Path("mutants/sym.patch"),
        )
    assert outside.read_text(encoding="utf-8") == "module outside {}\n"


def test_unified_diff_applier_applies_positive_and_negative_line_offsets(tmp_path: Path) -> None:
    """Exact-context hunks shifted forward (positive) or backward (negative) apply cleanly."""
    # Positive offset: 4 lines inserted above the hunk (declared at line 2, actual at line 6).
    pos_file = tmp_path / "pos.qnt"
    pos_file.write_text(
        "extra1\nextra2\nextra3\nextra4\nheader\nbefore\nold_val\nafter\nfooter\n",
        encoding="utf-8",
    )
    pos_patch = (
        "# property: p\n"
        "--- a/pos.qnt\n"
        "+++ b/pos.qnt\n"
        "@@ -2,3 +2,3 @@\n"
        " before\n"
        "-old_val\n"
        "+new_val\n"
        " after\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=pos_patch,
        target_root=tmp_path,
        patch_path=Path("mutants/pos.patch"),
    )
    assert pos_file.read_text(encoding="utf-8") == (
        "extra1\nextra2\nextra3\nextra4\nheader\nbefore\nnew_val\nafter\nfooter\n"
    )

    # Negative offset: 4 lines removed above the hunk (declared at line 6, actual at line 2).
    neg_file = tmp_path / "neg.qnt"
    neg_file.write_text("header\nbefore\nold_val\nafter\nfooter\n", encoding="utf-8")
    neg_patch = (
        "# property: p\n"
        "--- a/neg.qnt\n"
        "+++ b/neg.qnt\n"
        "@@ -6,3 +6,3 @@\n"
        " before\n"
        "-old_val\n"
        "+new_val\n"
        " after\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=neg_patch,
        target_root=tmp_path,
        patch_path=Path("mutants/neg.patch"),
    )
    assert neg_file.read_text(encoding="utf-8") == "header\nbefore\nnew_val\nafter\nfooter\n"


def test_unified_diff_applier_allows_past_eof_old_start_and_validates_eof_newline(
    tmp_path: Path,
) -> None:
    """A hunk whose declared old_start is past EOF applies when unique and checks EOF newline."""
    target = tmp_path / "tail.qnt"
    target.write_text("line1\nline2\nctx_a\nold_tail\nctx_end\n", encoding="utf-8")

    # Declared at line 30 (past 5-line EOF); lands at lines 3..5 flush with EOF.
    patch_text = (
        "# property: p\n"
        "--- a/tail.qnt\n"
        "+++ b/tail.qnt\n"
        "@@ -30,3 +30,3 @@\n"
        " ctx_a\n"
        "-old_tail\n"
        "+new_tail\n"
        " ctx_end\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_text,
        target_root=tmp_path,
        patch_path=Path("mutants/tail.patch"),
    )
    assert target.read_text(encoding="utf-8") == "line1\nline2\nctx_a\nnew_tail\nctx_end\n"

    # Landing flush with EOF still enforces EOF-newline validation at the found position.
    no_nl = tmp_path / "tail_no_nl.qnt"
    no_nl.write_text("line1\nline2\nctx_a\nold_tail\nctx_end", encoding="utf-8")
    no_nl_patch = patch_text.replace("tail.qnt", "tail_no_nl.qnt")
    with pytest.raises(PatchApplyError, match="trailing newline"):
        UnifiedDiffPatchApplier().apply(
            patch_text=no_nl_patch,
            target_root=tmp_path,
            patch_path=Path("mutants/tail_no_nl.patch"),
        )
    assert no_nl.read_text(encoding="utf-8") == "line1\nline2\nctx_a\nold_tail\nctx_end"


def test_unified_diff_applier_applies_multi_hunk_independent_shifts_with_line_delta(
    tmp_path: Path,
) -> None:
    """Multi-hunk patches with independent per-hunk shifts and line deltas apply cleanly."""
    # Hunk 1 declared at line 10 (+1 net line) lands at line 2 (-8 shift).
    # Hunk 2 declared at line 30 (+31 new_start after +1 delta) lands at line 7 (-23 shift).
    target = tmp_path / "multi.qnt"
    target.write_text(
        "top\na_pre\na_old\na_post\nmid1\nmid2\nb_pre\nb_old\nb_post\n",
        encoding="utf-8",
    )
    patch_text = (
        "# property: p\n"
        "--- a/multi.qnt\n"
        "+++ b/multi.qnt\n"
        "@@ -10,3 +10,4 @@\n"
        " a_pre\n"
        "-a_old\n"
        "+a_new_1\n"
        "+a_new_2\n"
        " a_post\n"
        "@@ -30,3 +31,3 @@\n"
        " b_pre\n"
        "-b_old\n"
        "+b_new\n"
        " b_post\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_text,
        target_root=tmp_path,
        patch_path=Path("mutants/multi.patch"),
    )
    assert target.read_text(encoding="utf-8") == (
        "top\na_pre\na_new_1\na_new_2\na_post\nmid1\nmid2\nb_pre\nb_new\nb_post\n"
    )


def test_unified_diff_applier_multi_hunk_positive_shift_past_next_declared_line(
    tmp_path: Path,
) -> None:
    """When hunk 1 shifts forward past hunk 2's declared line, hunk 2 still finds its match."""
    target = tmp_path / "shifted_fwd.qnt"
    target.write_text(
        "pad1\npad2\npad3\npad4\npad5\npad6\npad7\npad8\n"
        "h1_a\nh1_old\nh1_b\n"
        "gap\n"
        "h2_a\nh2_old\nh2_b\n",
        encoding="utf-8",
    )
    patch_text = (
        "# property: p\n"
        "--- a/shifted_fwd.qnt\n"
        "+++ b/shifted_fwd.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        " h1_a\n"
        "-h1_old\n"
        "+h1_new\n"
        " h1_b\n"
        "@@ -5,3 +5,3 @@\n"
        " h2_a\n"
        "-h2_old\n"
        "+h2_new\n"
        " h2_b\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_text,
        target_root=tmp_path,
        patch_path=Path("mutants/shifted_fwd.patch"),
    )
    assert target.read_text(encoding="utf-8") == (
        "pad1\npad2\npad3\npad4\npad5\npad6\npad7\npad8\n"
        "h1_a\nh1_new\nh1_b\n"
        "gap\n"
        "h2_a\nh2_new\nh2_b\n"
    )


def test_unified_diff_applier_refuses_ambiguous_later_hunk_at_stale_declared_line_after_move(
    tmp_path: Path,
) -> None:
    """After hunk 1 moves, hunk 2 skips the declared-line shortcut and refuses ambiguous copies."""
    # Original file had identical blocks at lines 8 and 11; 3 lines were deleted above hunk 1.
    # Hunk 1 (declared at 4) lands at 1 (-3). The second copy now sits at hunk 2's stale declared
    # line 8 while the intended copy sits at line 5: must refuse as ambiguous, not mutate line 8.
    source = (
        "h1_pre\nh1_old\nh1_post\nsep\n"
        "dup_pre\ndup_target\ndup_post\ndup_pre\ndup_target\ndup_post\n"
    )
    target = tmp_path / "wrong_copy.qnt"
    target.write_text(source, encoding="utf-8")
    patch_text = (
        "# property: p\n"
        "--- a/wrong_copy.qnt\n"
        "+++ b/wrong_copy.qnt\n"
        "@@ -4,3 +4,3 @@\n"
        " h1_pre\n"
        "-h1_old\n"
        "+h1_new\n"
        " h1_post\n"
        "@@ -8,3 +8,3 @@\n"
        " dup_pre\n"
        "-dup_target\n"
        "+dup_mutated\n"
        " dup_post\n"
    )
    with pytest.raises(PatchApplyError, match=r"Hunk #2.*ambiguous"):
        UnifiedDiffPatchApplier().apply(
            patch_text=patch_text,
            target_root=tmp_path,
            patch_path=Path("mutants/wrong_copy.patch"),
        )
    assert target.read_text(encoding="utf-8") == source


def test_unified_diff_applier_refuses_zero_context_insertion_after_earlier_hunk_moved(
    tmp_path: Path,
) -> None:
    """A -U0 pure insertion hunk (old_count == 0) is refused after an earlier hunk moved."""
    source = "pad1\npad2\npad3\nh1_pre\nh1_old\nh1_post\nmid1\nmid2\nmid3\nend\n"
    target = tmp_path / "u0_after_move.qnt"
    target.write_text(source, encoding="utf-8")
    patch_text = (
        "# property: p\n"
        "--- a/u0_after_move.qnt\n"
        "+++ b/u0_after_move.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        " h1_pre\n"
        "-h1_old\n"
        "+h1_new\n"
        " h1_post\n"
        "@@ -8,0 +9,1 @@\n"
        "+inserted\n"
    )
    with pytest.raises(PatchApplyError, match=r"Hunk #2.*no context"):
        UnifiedDiffPatchApplier().apply(
            patch_text=patch_text,
            target_root=tmp_path,
            patch_path=Path("mutants/u0_after_move.patch"),
        )
    assert target.read_text(encoding="utf-8") == source


def test_unified_diff_applier_declared_position_wins_when_context_duplicates_elsewhere(
    tmp_path: Path,
) -> None:
    """When a hunk matches at its declared old_start, apply there even if context repeats."""
    target = tmp_path / "dup_declared.qnt"
    target.write_text(
        "ctx_a\nval x = 1\nctx_b\nsep\nctx_a\nval x = 1\nctx_b\nsep2\nctx_a\nval x = 1\nctx_b\n",
        encoding="utf-8",
    )
    patch_text = (
        "# property: p\n"
        "--- a/dup_declared.qnt\n"
        "+++ b/dup_declared.qnt\n"
        "@@ -5,3 +5,3 @@\n"
        " ctx_a\n"
        "-val x = 1\n"
        "+val x = 2\n"
        " ctx_b\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_text,
        target_root=tmp_path,
        patch_path=Path("mutants/dup_declared.patch"),
    )
    assert target.read_text(encoding="utf-8") == (
        "ctx_a\nval x = 1\nctx_b\nsep\nctx_a\nval x = 2\nctx_b\nsep2\nctx_a\nval x = 1\nctx_b\n"
    )


def test_unified_diff_applier_uniqueness_scope_ignores_copies_before_previous_hunk(
    tmp_path: Path,
) -> None:
    """A duplicate copy before where hunk 1 landed does not make hunk 2 ambiguous."""
    target = tmp_path / "scope.qnt"
    target.write_text(
        "same_a\nsame_target\nsame_b\nh1_a\nh1_old\nh1_b\nsep\nsame_a\nsame_target\nsame_b\n",
        encoding="utf-8",
    )
    patch_text = (
        "# property: p\n"
        "--- a/scope.qnt\n"
        "+++ b/scope.qnt\n"
        "@@ -2,3 +2,3 @@\n"
        " h1_a\n"
        "-h1_old\n"
        "+h1_new\n"
        " h1_b\n"
        "@@ -20,3 +20,3 @@\n"
        " same_a\n"
        "-same_target\n"
        "+same_mutated\n"
        " same_b\n"
    )
    UnifiedDiffPatchApplier().apply(
        patch_text=patch_text,
        target_root=tmp_path,
        patch_path=Path("mutants/scope.patch"),
    )
    assert target.read_text(encoding="utf-8") == (
        "same_a\nsame_target\nsame_b\nh1_a\nh1_new\nh1_b\nsep\nsame_a\nsame_mutated\nsame_b\n"
    )


@pytest.mark.parametrize(
    ("source_text", "patch_text", "match"),
    [
        # Ambiguous shifted hunk: two identical matches and declared line does not match.
        (
            "pad\nctx_a\nval x = 1\nctx_b\nsep\nctx_a\nval x = 1\nctx_b\n",
            (
                "# property: p\n"
                "--- a/s.qnt\n"
                "+++ b/s.qnt\n"
                "@@ -1,3 +1,3 @@\n"
                " ctx_a\n"
                "-val x = 1\n"
                "+val x = 2\n"
                " ctx_b\n"
            ),
            "ambiguous",
        ),
        # Zero fuzz: modified context line is refused even at a shifted position.
        (
            "pad1\npad2\nctx_changed\nval x = 1\nctx_b\n",
            (
                "# property: p\n"
                "--- a/s.qnt\n"
                "+++ b/s.qnt\n"
                "@@ -1,3 +1,3 @@\n"
                " ctx_a\n"
                "-val x = 1\n"
                "+val x = 2\n"
                " ctx_b\n"
            ),
            "does not match",
        ),
        # Zero fuzz: missing context line is refused.
        (
            "pad1\npad2\nval x = 1\nctx_b\n",
            (
                "# property: p\n"
                "--- a/s.qnt\n"
                "+++ b/s.qnt\n"
                "@@ -1,3 +1,3 @@\n"
                " ctx_a\n"
                "-val x = 1\n"
                "+val x = 2\n"
                " ctx_b\n"
            ),
            "does not match",
        ),
        # Shifted out-of-order hunks: hunk 2's only copy lies before where hunk 1 landed.
        (
            "b_pre\nb_old\nb_post\nsep\na_pre\na_old\na_post\n",
            (
                "# property: p\n"
                "--- a/s.qnt\n"
                "+++ b/s.qnt\n"
                "@@ -1,3 +1,3 @@\n"
                " a_pre\n"
                "-a_old\n"
                "+a_new\n"
                " a_post\n"
                "@@ -5,3 +5,3 @@\n"
                " b_pre\n"
                "-b_old\n"
                "+b_new\n"
                " b_post\n"
            ),
            r"Hunk #2.*does not match",
        ),
        # Shifted overlapping hunks: hunk 2 shares context lines already consumed by hunk 1.
        (
            "pad\nl1\nl2\nl3\nl4\n",
            (
                "# property: p\n"
                "--- a/s.qnt\n"
                "+++ b/s.qnt\n"
                "@@ -1,3 +1,3 @@\n"
                " l1\n"
                "-l2\n"
                "+l2_new\n"
                " l3\n"
                "@@ -4,2 +4,2 @@\n"
                " l3\n"
                "-l4\n"
                "+l4_new\n"
            ),
            r"Hunk #2.*does not match",
        ),
    ],
)
def test_unified_diff_applier_rejects_ambiguous_fuzzy_and_non_monotonic_shifted_hunks(
    tmp_path: Path,
    source_text: str,
    patch_text: str,
    match: str,
) -> None:
    """Ambiguous, modified/missing context (zero fuzz), and non-monotonic hunks fail cleanly."""
    target = tmp_path / "s.qnt"
    target.write_text(source_text, encoding="utf-8")

    with pytest.raises(PatchApplyError, match=match):
        UnifiedDiffPatchApplier().apply(
            patch_text=patch_text,
            target_root=tmp_path,
            patch_path=Path("mutants/bad_shift.patch"),
        )
    assert target.read_text(encoding="utf-8") == source_text


# --------------------------------------------------------- classification ---


def test_classify_mutant_outcome_enforces_strict_verified_violation_only() -> None:
    """Only VIOLATION with non-empty trace counts as HELD; OK and DEADLOCK fail; others error."""
    assert (
        classify_mutant_outcome(
            QuintVerifyStatus.VIOLATION,
            has_trace=True,
            property_name="bounded_ok",
            raw_detail="found a counterexample",
        )[0]
        is VerifyOutcome.HELD
    )

    assert (
        classify_mutant_outcome(
            QuintVerifyStatus.VIOLATION,
            has_trace=False,
            property_name="bounded_ok",
            raw_detail="found a counterexample",
        )[0]
        is VerifyOutcome.TOOL_ERROR
    )

    ok_outcome, ok_detail = classify_mutant_outcome(
        QuintVerifyStatus.OK,
        has_trace=False,
        property_name="bounded_ok",
        raw_detail=None,
    )
    assert ok_outcome is VerifyOutcome.VIOLATED
    assert ok_detail is not None
    assert "survived" in ok_detail

    dl_outcome, dl_detail = classify_mutant_outcome(
        QuintVerifyStatus.DEADLOCK,
        has_trace=True,
        property_name="bounded_ok",
        raw_detail="reached a deadlock",
    )
    assert dl_outcome is VerifyOutcome.VIOLATED
    assert dl_detail is not None
    assert "deadlock" in dl_detail

    for unexpected in (QuintVerifyStatus.OBSERVED, QuintVerifyStatus.NOT_OBSERVED):
        outcome, detail = classify_mutant_outcome(
            unexpected,
            has_trace=True,
            property_name="bounded_ok",
            raw_detail=None,
        )
        assert outcome is VerifyOutcome.TOOL_ERROR
        assert detail is not None

    err_outcome, err_detail = classify_mutant_outcome(
        QuintVerifyStatus.TOOL_ERROR,
        has_trace=False,
        property_name="bounded_ok",
        raw_detail="backend failed",
    )
    assert err_outcome is VerifyOutcome.TOOL_ERROR
    assert err_detail == "backend failed"


# ------------------------------------------------------- end-to-end mutant ---


@pytest.mark.anyio
async def test_verify_mutant_caught_uses_temp_copy_only_named_invariant_and_cleans_up(
    tmp_path: Path,
) -> None:
    """Caught mutant patches a temp copy outside project, runs one --invariant, and cleans up."""
    project = _make_mutant_project(tmp_path, invariants='["bounded_ok", "non_negative"]')
    seen_spec_paths: list[Path] = []
    seen_spec_contents: list[str] = []
    seen_invariants: list[str] = []

    def quint_handler(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        seen_spec_paths.append(spec_path)
        seen_spec_contents.append(spec_path.read_text(encoding="utf-8"))
        seen_invariants.append(_extract_flag(request.argv, "--invariant="))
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

    runner = _VerifyFakeRunner(quint_handler)
    cfg = load_config(project)
    result = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=runner,
        port_allocator=FakePortAllocator(start=43_100),
        patch_applier=UnifiedDiffPatchApplier(),
    )

    assert result.check_id == mutant_check_id("counter_holds", "exceed_bound")
    assert result.kind is VerifyCheckKind.MUTANT
    assert result.instance == "counter_holds"
    assert result.target == "bounded_ok"
    assert result.invariants == ("bounded_ok",)
    assert result.outcome is VerifyOutcome.HELD
    assert result.raw_status is QuintVerifyStatus.VIOLATION
    assert result.has_trace is True
    assert result.to_dict()["kind"] == "mutant"
    assert result.to_dict()["target"] == "bounded_ok"

    # Only the header-named property was passed as --invariant (not non_negative).
    assert seen_invariants == ["bounded_ok"]

    # Patched spec lived outside the project, contained the mutation, and was removed afterwards.
    assert len(seen_spec_paths) == 1
    temp_spec = seen_spec_paths[0]
    assert not temp_spec.resolve().is_relative_to(project.resolve())
    assert "count' = count + 2" in seen_spec_contents[0]
    assert not temp_spec.exists()
    assert not temp_spec.parent.parent.exists()

    # Project's own spec file was never modified.
    assert (project / "specs" / "counter.qnt").read_text(encoding="utf-8") == COUNTER_SPEC


@pytest.mark.anyio
async def test_verify_mutant_surviving_or_wrong_property_fails_verify_and_cleans_up(
    tmp_path: Path,
) -> None:
    """When the named property is not violated (status ok), mutant fails verify (exit 1)."""
    project = _make_mutant_project(tmp_path, invariants='["bounded_ok", "non_negative"]')
    seen_temp_specs: list[Path] = []
    seen_invariants: list[str] = []

    def quint_handler(request: ProcessRequest) -> ProcessResult:
        seen_invariants.append(_extract_flag(request.argv, "--invariant="))
        spec_path = Path(request.argv[-1])
        if not spec_path.resolve().is_relative_to(project.resolve()):
            seen_temp_specs.append(spec_path)
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runner = _VerifyFakeRunner(quint_handler)
    runtime = _make_runtime(tmp_path, process_runner=runner)

    report = await run_verify(project, runtime)
    assert [check.kind for check in report.checks] == [
        VerifyCheckKind.CANARY,
        VerifyCheckKind.INSTANCE,
        VerifyCheckKind.MUTANT,
    ]
    assert report.checks[0].outcome is VerifyOutcome.HELD
    assert report.checks[1].outcome is VerifyOutcome.HELD
    mutant = report.checks[2]
    assert mutant.outcome is VerifyOutcome.VIOLATED
    assert mutant.raw_status is QuintVerifyStatus.OK
    assert mutant.target == "bounded_ok"
    assert report.exit_code == VERIFY_EXIT_VIOLATION
    # Instance passed both invariants; mutant passed ONLY its named property and
    # ran no canary of its own (the single canary call belongs to the instance).
    assert seen_invariants == ["bounded_ok,non_negative", "bounded_ok"]
    assert len(runner.canary_calls) == 1
    assert len(seen_temp_specs) == 1
    assert not seen_temp_specs[0].exists()
    assert (project / "specs" / "counter.qnt").read_text(encoding="utf-8") == COUNTER_SPEC


@pytest.mark.anyio
async def test_verify_mutant_deadlock_and_missing_trace_never_count_as_caught(
    tmp_path: Path,
) -> None:
    """Deadlock fails as VIOLATED (exit 1) and missing-trace violation fails as TOOL_ERROR (3)."""
    project = _make_mutant_project(tmp_path)
    cfg = load_config(project)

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

    dl_res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(deadlock_handler),
        port_allocator=FakePortAllocator(start=43_200),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert dl_res.outcome is VerifyOutcome.VIOLATED
    assert dl_res.raw_status is QuintVerifyStatus.DEADLOCK

    def empty_trace_handler(request: ProcessRequest) -> ProcessResult:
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

    no_trace_res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(empty_trace_handler),
        port_allocator=FakePortAllocator(start=43_300),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert no_trace_res.outcome is VerifyOutcome.TOOL_ERROR
    assert no_trace_res.raw_status is QuintVerifyStatus.TOOL_ERROR


@pytest.mark.anyio
async def test_verify_mutant_reports_header_property_and_apply_errors_clearly(
    tmp_path: Path,
) -> None:
    """Missing header, unknown property, and failing patch produce TOOL_ERROR without Apalache."""
    # 1. Header with no property
    no_header_proj = _make_mutant_project(
        tmp_path / "no_header",
        patch_text="--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n@@ -1 +1 @@\n-a\n+b\n",
    )
    runner1 = _VerifyFakeRunner()
    cfg1 = load_config(no_header_proj)
    res1 = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg1.root,
        instance=cfg1.verify.instances[0],
        mutant=cfg1.verify.mutants[0],
        runner=runner1,
        port_allocator=FakePortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res1.outcome is VerifyOutcome.TOOL_ERROR
    assert res1.detail is not None
    assert "must name one property" in res1.detail
    assert runner1.server_calls == []

    # 2. Header names a property not in instance.invariants
    wrong_prop_proj = _make_mutant_project(
        tmp_path / "wrong_prop",
        patch_text=EXCEED_BOUND_PATCH.replace("bounded_ok", "other_inv"),
    )
    runner2 = _VerifyFakeRunner()
    cfg2 = load_config(wrong_prop_proj)
    res2 = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg2.root,
        instance=cfg2.verify.instances[0],
        mutant=cfg2.verify.mutants[0],
        runner=runner2,
        port_allocator=FakePortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res2.outcome is VerifyOutcome.TOOL_ERROR
    assert res2.detail is not None
    assert "not in instance" in res2.detail
    assert runner2.server_calls == []

    # 3. Patch fails to apply (using FakePatchApplier seam)
    apply_fail_proj = _make_mutant_project(tmp_path / "apply_fail")
    seen_roots: list[Path] = []

    def fail_apply(*, patch_text: str, target_root: Path, patch_path: Path) -> None:
        del patch_text, patch_path
        seen_roots.append(target_root)
        msg = "hunk #1 failed at line 8"
        raise PatchApplyError(msg)

    fake_applier = FakePatchApplier(handler=fail_apply)
    runner3 = _VerifyFakeRunner()
    cfg3 = load_config(apply_fail_proj)
    res3 = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg3.root,
        instance=cfg3.verify.instances[0],
        mutant=cfg3.verify.mutants[0],
        runner=runner3,
        port_allocator=FakePortAllocator(),
        patch_applier=fake_applier,
    )
    assert res3.outcome is VerifyOutcome.TOOL_ERROR
    assert res3.target == "bounded_ok"
    assert res3.detail is not None
    assert "failed to apply" in res3.detail
    assert runner3.server_calls == []
    assert len(seen_roots) == 1
    assert not seen_roots[0].exists()


@pytest.mark.anyio
async def test_run_verify_fails_preflight_on_missing_mutant_patch_before_downloads(
    tmp_path: Path,
) -> None:
    """Missing mutant patch on disk raises MissingMutantPatchesError before any download."""
    project = _make_mutant_project(tmp_path)
    (project / "mutants" / "exceed_bound.patch").unlink()

    runner = _VerifyFakeRunner()
    runtime = _make_runtime(tmp_path, process_runner=runner)
    with pytest.raises(MissingMutantPatchesError, match=r"mutants/exceed_bound\.patch"):
        await run_verify(project, runtime)
    assert isinstance(runtime.downloader, FakeDownloader)
    assert runtime.downloader.calls == []


@pytest.mark.anyio
async def test_verify_mutant_cleans_up_temp_copy_on_sigterm_cancellation(tmp_path: Path) -> None:
    """A SIGTERM during mutant verification removes the temporary spec copy completely."""
    project = _make_mutant_project(tmp_path)
    cfg = load_config(project)
    captured_copy_roots: list[Path] = []

    def sigterm_quint(request: ProcessRequest) -> ManagedProcess:
        spec_path = Path(request.argv[-1])
        captured_copy_roots.append(spec_path.parent.parent)

        async def _wait(_proc: FakeManagedProcess) -> ProcessResult:
            os.kill(os.getpid(), signal.SIGTERM)
            await anyio.sleep(60)
            return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

        return FakeManagedProcess(wait_handler=_wait)

    runner = _VerifyFakeRunner(sigterm_quint)
    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda ctx: verify_mutant(
                toolchain=_make_toolchain(tmp_path),
                project_root=cfg.root,
                instance=cfg.verify.instances[0],
                mutant=cfg.verify.mutants[0],
                runner=runner,
                port_allocator=FakePortAllocator(start=43_400),
                patch_applier=UnifiedDiffPatchApplier(),
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    # The interruption names the active mutant check, not its baseline instance.
    assert exc_info.value.signal_name == "SIGTERM"
    assert exc_info.value.check_id == "mutant:counter_holds:exceed_bound"
    assert len(captured_copy_roots) == 1
    assert not captured_copy_roots[0].exists()
    assert (project / "specs" / "counter.qnt").read_text(encoding="utf-8") == COUNTER_SPEC


@pytest.mark.anyio
async def test_verify_mutant_refuses_tmpdir_inside_project_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If TMPDIR points inside the project root, mutant copy setup fails cleanly as TOOL_ERROR."""
    import tempfile as _tempfile  # noqa: PLC0415  Clear stdlib tempdir cache for TMPDIR override.

    project = _make_mutant_project(tmp_path)
    inner_tmp = project / "inner-tmp"
    inner_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(inner_tmp))
    monkeypatch.setattr(_tempfile, "tempdir", None)

    cfg = load_config(project)
    res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(),
        port_allocator=FakePortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "outside the project" in res.detail
    assert list(inner_tmp.iterdir()) == []


@pytest.mark.anyio
async def test_verify_mutant_copies_sibling_qnt_files_and_skips_git_and_escaping_symlinks(
    tmp_path: Path,
) -> None:
    """Temp spec copy includes imported `.qnt` files while skipping unconfigured/escaping files."""
    project = _make_mutant_project(
        tmp_path,
        patch_text=(
            "# property: bounded_ok\n"
            "--- a/specs/counter.qnt\n"
            "+++ b/specs/counter.qnt\n"
            "@@ -9,6 +9,6 @@\n"
            "   action step = {\n"
            "     if (count < 3) {\n"
            "-      count' = count + 1\n"
            "+      count' = count + 2\n"
            "     } else {\n"
            "       count' = 3\n"
            "     }\n"
        ),
    )
    (project / "specs" / "counter.qnt").write_text(
        'import helper.* from "./helper"\n' + COUNTER_SPEC,
        encoding="utf-8",
    )
    (project / "specs" / "helper.qnt").write_text("module helper {}\n", encoding="utf-8")
    (project / ".git").mkdir()
    (project / ".git" / "ignored.qnt").write_text("ignored\n", encoding="utf-8")
    outside = tmp_path / "outside.qnt"
    outside.write_text("secret\n", encoding="utf-8")
    (project / "specs" / "escape.qnt").symlink_to(outside)

    observed_files: list[set[str]] = []

    def inspect_copy(request: ProcessRequest) -> ProcessResult:
        copy_root = Path(request.argv[-1]).parent.parent
        rel_files = {
            p.relative_to(copy_root).as_posix() for p in copy_root.rglob("*") if p.is_file()
        }
        observed_files.append(rel_files)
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

    cfg = load_config(project)
    res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(inspect_copy),
        port_allocator=FakePortAllocator(start=43_500),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res.outcome is VerifyOutcome.HELD
    assert observed_files == [{"specs/counter.qnt", "specs/helper.qnt"}]


def test_cli_verify_reports_caught_and_surviving_mutants_with_expected_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint verify` exits 0 when instance holds + mutant caught, 1 on surviving, 3 on err."""
    project = _make_mutant_project(tmp_path)

    def caught_handler(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        if spec_path.resolve().is_relative_to(project.resolve()):
            _write_json_out(request, {"stage": "verifying", "status": "ok"})
            return ProcessResult(returncode=0, stdout="", stderr="")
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

    runtime = _make_runtime(tmp_path, process_runner=_VerifyFakeRunner(caught_handler))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    res = _cli_runner().invoke(cli_module.app, ["verify"])
    assert res.exit_code == VERIFY_EXIT_OK
    assert "HELD instance:counter_holds" in res.stdout
    assert "HELD mutant:counter_holds:exceed_bound" in res.stdout

    # Missing patch file -> CLI exits 3 cleanly.
    (project / "mutants" / "exceed_bound.patch").unlink()
    err_res = _cli_runner().invoke(cli_module.app, ["verify"])
    assert err_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "mutants/exceed_bound.patch" in err_res.stderr


@pytest.mark.anyio
async def test_patch_applier_and_mutant_error_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover directory target, hunk count mismatch, empty file, unreadable files, and FakePatch."""
    import tempfile as _tempfile  # noqa: PLC0415  Inject TemporaryDirectory failure cleanly.

    # Empty patch text
    with pytest.raises(MutantHeaderError, match="must name one property"):
        parse_mutant_header("", patch_path=Path("empty.patch"))

    # Empty target path & NUL target path
    applier = UnifiedDiffPatchApplier()
    with pytest.raises(PatchApplyError, match="invalid target path"):
        applier.apply(
            patch_text="# property: p\n--- \n+++ \n@@ -1 +1 @@\n-a\n+b\n",
            target_root=tmp_path,
            patch_path=Path("m.patch"),
        )

    # Target is a directory, not a regular file
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "adir").mkdir()
    with pytest.raises(PatchApplyError, match="must be a regular file"):
        applier.apply(
            patch_text="# property: p\n--- a/specs/adir\n+++ b/specs/adir\n@@ -1 +1 @@\n-a\n+b\n",
            target_root=tmp_path,
            patch_path=Path("m.patch"),
        )

    # Hunk line count mismatch (extra `+` line pushing new_lines past new_count)
    spec_file = tmp_path / "specs" / "one.qnt"
    spec_file.write_text("only\n", encoding="utf-8")
    with pytest.raises(PatchApplyError, match="line count mismatch"):
        applier.apply(
            patch_text=(
                "# property: p\n--- a/specs/one.qnt\n+++ b/specs/one.qnt\n"
                "@@ -1,1 +1,1 @@\n+extra1\n+extra2\n-only\n"
            ),
            target_root=tmp_path,
            patch_path=Path("m.patch"),
        )

    # Deleting all lines leaves empty string
    applier.apply(
        patch_text=(
            "# property: p\n--- a/specs/one.qnt\n+++ b/specs/one.qnt\n@@ -1,1 +0,0 @@\n-only\n"
        ),
        target_root=tmp_path,
        patch_path=Path("m.patch"),
    )
    assert spec_file.read_text(encoding="utf-8") == ""

    # Non-UTF-8 target file fails cleanly
    spec_file.write_bytes(b"\xff\xfe")
    with pytest.raises(PatchApplyError, match="Unable to read"):
        applier.apply(
            patch_text=(
                "# property: p\n--- a/specs/one.qnt\n+++ b/specs/one.qnt\n@@ -1 +1 @@\n-a\n+b\n"
            ),
            target_root=tmp_path,
            patch_path=Path("m.patch"),
        )

    # FakePatchApplier supports direct error= and default no-op
    fake_err = FakePatchApplier(error=PatchApplyError("boom"))
    with pytest.raises(PatchApplyError, match="boom"):
        fake_err.apply(patch_text="", target_root=tmp_path, patch_path=Path("p.patch"))
    fake_ok = FakePatchApplier()
    fake_ok.apply(patch_text="diff", target_root=tmp_path, patch_path=Path("p.patch"))
    assert len(fake_ok.calls) == 1

    # Non-UTF-8 patch file in verify_mutant returns TOOL_ERROR
    project = _make_mutant_project(tmp_path / "bad_utf8")
    (project / "mutants" / "exceed_bound.patch").write_bytes(b"\xff\xfe")
    cfg = load_config(project)
    bad_utf8_res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(),
        port_allocator=FakePortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert bad_utf8_res.outcome is VerifyOutcome.TOOL_ERROR
    assert bad_utf8_res.detail is not None
    assert "mutant patch error" in bad_utf8_res.detail

    # TemporaryDirectory OSError during mutant spec copy setup returns TOOL_ERROR
    project2 = _make_mutant_project(tmp_path / "tmpdir_err")
    cfg2 = load_config(project2)

    def _boom_tempdir(*args: object, **kwargs: object) -> object:
        del args, kwargs
        msg = "no space left"
        raise OSError(msg)

    monkeypatch.setattr(_tempfile, "TemporaryDirectory", _boom_tempdir)
    tmpdir_err_res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg2.root,
        instance=cfg2.verify.instances[0],
        mutant=cfg2.verify.mutants[0],
        runner=_VerifyFakeRunner(),
        port_allocator=FakePortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert tmpdir_err_res.outcome is VerifyOutcome.TOOL_ERROR
    assert tmpdir_err_res.detail is not None
    assert "temporary spec copy setup failed" in tmpdir_err_res.detail


def test_mutant_live_fixtures_and_decision_0022_contract(tmp_path: Path) -> None:
    """Committed mutant fixture patches parse and apply cleanly; ADR 0022 is indexed."""
    repo_root = Path(__file__).resolve().parent.parent
    verify_fixture = repo_root / "fixtures" / "verify"
    mutants_dir = verify_fixture / "mutants"

    caught_patch = mutants_dir / "exceed_bound.patch"
    surviving_patch = mutants_dir / "surviving_wrong_property.patch"
    assert caught_patch.is_file()
    assert surviving_patch.is_file()

    expected_props = {
        caught_patch: "bounded_ok",
        surviving_patch: "non_negative",
    }
    for patch_file, expected_prop in expected_props.items():
        text = patch_file.read_text(encoding="utf-8")
        prop = parse_mutant_header(text, patch_path=patch_file.relative_to(verify_fixture))
        assert prop == expected_prop

        copy_dir = tmp_path / patch_file.stem
        (copy_dir / "specs").mkdir(parents=True)
        (copy_dir / "specs" / "counter.qnt").write_text(
            (verify_fixture / "specs" / "counter.qnt").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        UnifiedDiffPatchApplier().apply(
            patch_text=text,
            target_root=copy_dir,
            patch_path=patch_file.relative_to(verify_fixture),
        )

    decisions_dir = repo_root / "docs" / "decisions"
    adr = "0022-mutant-checks-and-patch-seam.md"
    assert (decisions_dir / adr).is_file()
    assert adr in (decisions_dir / "README.md").read_text(encoding="utf-8")


# ------------------------------------------- coordinator review regressions ---


@pytest.mark.anyio
async def test_finding_1_symlinked_dir_with_dotdot_stays_canonical_inside_temp_copy(
    tmp_path: Path,
) -> None:
    """In-project symlink + `..` copies to canonical path inside temp root without escaping."""
    project = tmp_path / "project"
    real_dir = project / "d1" / "d2" / "d3"
    real_dir.mkdir(parents=True)
    (real_dir / "counter.qnt").write_text(COUNTER_SPEC, encoding="utf-8")
    (project / "shortcut").symlink_to(Path("d1/d2/d3"))
    (project / "mutants").mkdir()
    patch_text = (
        "# property: bounded_ok\n"
        "--- a/d1/d2/d3/counter.qnt\n"
        "+++ b/d1/d2/d3/counter.qnt\n"
        "@@ -8,6 +8,6 @@\n"
        "   action step = {\n"
        "     if (count < 3) {\n"
        "-      count' = count + 1\n"
        "+      count' = count + 2\n"
        "     } else {\n"
        "       count' = 3\n"
        "     }\n"
    )
    (project / "mutants" / "m.patch").write_text(patch_text, encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["shortcut/../../d2/d3/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "shortcut/../../d2/d3/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "[[verify.mutants]]\n"
        'name = "m"\ninstance = "counter_holds"\npatch = "mutants/m.patch"\n',
        encoding="utf-8",
    )

    seen_specs: list[Path] = []

    def quint_handler(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        seen_specs.append(spec_path)
        assert spec_path.as_posix().endswith("/d1/d2/d3/counter.qnt")
        assert "count' = count + 2" in spec_path.read_text(encoding="utf-8")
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

    cfg = load_config(project)
    res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(quint_handler),
        port_allocator=FakePortAllocator(start=43_600),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert res.outcome is VerifyOutcome.HELD
    assert len(seen_specs) == 1
    copy_root = seen_specs[0].parents[3]
    assert not copy_root.exists()
    assert not (copy_root.parent / "d2").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
async def test_finding_2_signal_during_tempdir_allocation_still_removes_temp_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """SIGTERM/SIGHUP arriving during TemporaryDirectory creation still cleans up the copy."""
    import tempfile as _tempfile  # noqa: PLC0415  Wrap TemporaryDirectory to inject signal.

    project = _make_mutant_project(tmp_path)
    cfg = load_config(project)
    real_tempdir = _tempfile.TemporaryDirectory
    created_paths: list[Path] = []

    def signaling_tempdir(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,  # noqa: A002  Matches tempfile.TemporaryDirectory signature.
    ) -> _tempfile.TemporaryDirectory[str]:
        td = real_tempdir(suffix=suffix, prefix=prefix, dir=dir)
        created_paths.append(Path(td.name))
        os.kill(os.getpid(), sig)
        return td

    monkeypatch.setattr(_tempfile, "TemporaryDirectory", signaling_tempdir)

    runner = _VerifyFakeRunner()
    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda ctx: verify_mutant(
                toolchain=_make_toolchain(tmp_path),
                project_root=cfg.root,
                instance=cfg.verify.instances[0],
                mutant=cfg.verify.mutants[0],
                runner=runner,
                port_allocator=FakePortAllocator(start=43_650),
                patch_applier=UnifiedDiffPatchApplier(),
                configured_specs=cfg.specs,
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    assert exc_info.value.sig is sig
    assert exc_info.value.check_id == "mutant:counter_holds:exceed_bound"
    assert created_paths
    assert not any(path.exists() for path in created_paths)


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
async def test_finding_2_signal_during_verification_removes_temp_copy(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    """Both SIGTERM and SIGHUP during mutant verification remove the temporary spec copy."""
    project = _make_mutant_project(tmp_path)
    cfg = load_config(project)
    captured_roots: list[Path] = []

    def signal_during_quint(request: ProcessRequest) -> ManagedProcess:
        captured_roots.append(Path(request.argv[-1]).parent.parent)

        async def _wait(_proc: FakeManagedProcess) -> ProcessResult:
            os.kill(os.getpid(), sig)
            await anyio.sleep(60)
            return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

        return FakeManagedProcess(wait_handler=_wait)

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda ctx: verify_mutant(
                toolchain=_make_toolchain(tmp_path),
                project_root=cfg.root,
                instance=cfg.verify.instances[0],
                mutant=cfg.verify.mutants[0],
                runner=_VerifyFakeRunner(signal_during_quint),
                port_allocator=FakePortAllocator(start=43_680),
                patch_applier=UnifiedDiffPatchApplier(),
                configured_specs=cfg.specs,
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    assert exc_info.value.sig is sig
    assert exc_info.value.check_id == "mutant:counter_holds:exceed_bound"
    assert len(captured_roots) == 1
    assert not captured_roots[0].exists()


def test_finding_2_persistent_cleanup_oserror_fails_with_tool_error_exit_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If temp-copy removal fails and leaves the copy behind, verify fails with exit 3."""
    import tempfile as _tempfile  # noqa: PLC0415  Wrap TemporaryDirectory.cleanup.

    project = _make_mutant_project(tmp_path)
    real_tempdir = _tempfile.TemporaryDirectory
    leaked_inners: list[_tempfile.TemporaryDirectory[str]] = []

    class _FailingCleanupTempDir:
        def __init__(
            self,
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | Path | None = None,  # noqa: A002  Matches TemporaryDirectory signature.
        ) -> None:
            self._inner = real_tempdir(suffix=suffix, prefix=prefix, dir=dir)
            self.name = self._inner.name
            self._fail = prefix == "smolquint-mutant-"
            if self._fail:
                leaked_inners.append(self._inner)

        def __enter__(self) -> str:
            return self.name

        def __exit__(self, *args: object) -> None:
            del args
            self.cleanup()

        def cleanup(self) -> None:
            if self._fail:
                msg = "device or resource busy"
                raise OSError(msg)
            self._inner.cleanup()

    monkeypatch.setattr(_tempfile, "TemporaryDirectory", _FailingCleanupTempDir)

    def caught_handler(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        if spec_path.resolve().is_relative_to(project.resolve()):
            _write_json_out(request, {"stage": "verifying", "status": "ok"})
            return ProcessResult(returncode=0, stdout="", stderr="")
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

    runtime = _make_runtime(tmp_path, process_runner=_VerifyFakeRunner(caught_handler))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    try:
        cli_res = _cli_runner().invoke(cli_module.app, ["verify"])
        assert cli_res.exit_code == VERIFY_EXIT_TOOL_ERROR
        assert "TOOL_ERROR mutant:counter_holds:exceed_bound" in cli_res.stderr
        assert "Failed to remove temporary mutant directory" in cli_res.stderr
    finally:
        for inner in leaked_inners:
            inner.cleanup()


@pytest.mark.parametrize(
    ("source_text", "patch_text", "match"),
    [
        # Surplus hunk lines after declared counts
        (
            "a\nb\nc\n",
            ("# property: p\n--- a/s.qnt\n+++ b/s.qnt\n@@ -1,1 +1,1 @@\n-a\n+x\n+surplus_line\n"),
            "Unexpected|surplus",
        ),
        (
            "a\nb\nc\n",
            ("# property: p\n--- a/s.qnt\n+++ b/s.qnt\n@@ -1,1 +1,1 @@\n-a\n+x\n b\n"),
            "Unexpected|surplus",
        ),
        # Garbage trailing line after hunk
        (
            "a\nb\n",
            "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n@@ -1,1 +1,1 @@\n-a\n+x\ngarbage\n",
            "Unexpected|surplus",
        ),
        # Mismatched new-side start line
        (
            "a\nb\nc\n",
            "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n@@ -1,1 +9,1 @@\n-a\n+x\n",
            "new-side range",
        ),
        # Second hunk has wrong new-side start line (fails to account for +1 delta)
        (
            "a\nb\nc\n",
            (
                "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n"
                "@@ -1,1 +1,2 @@\n-a\n+a1\n+a2\n"
                "@@ -3,1 +3,1 @@\n-c\n+c2\n"
            ),
            "new-side range",
        ),
        # Overlapping / out-of-order hunks
        (
            "a\nb\nc\n",
            (
                "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n"
                "@@ -2,1 +2,1 @@\n-b\n+B\n"
                "@@ -1,1 +1,1 @@\n-a\n+A\n"
            ),
            "out of order|overlap",
        ),
        # Old-side no-newline marker disagrees with source that DOES end with newline
        (
            "a\nb\n",
            (
                "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n"
                "@@ -1,2 +1,2 @@\n a\n-b\n\\ No newline at end of file\n+B\n"
            ),
            "trailing newline",
        ),
        # Missing old-side no-newline marker disagrees with source that has NO trailing newline
        (
            "a\nb",
            "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n@@ -1,2 +1,2 @@\n a\n-b\n+B\n",
            "trailing newline",
        ),
        # No-newline marker on non-EOF hunk
        (
            "a\nb\nc\n",
            (
                "# property: p\n--- a/s.qnt\n+++ b/s.qnt\n"
                "@@ -1,1 +1,1 @@\n-a\n\\ No newline at end of file\n+A\n"
            ),
            "not at EOF",
        ),
    ],
)
def test_finding_3_strict_diff_body_ranges_and_eof_newline_validation(
    tmp_path: Path,
    source_text: str,
    patch_text: str,
    match: str,
) -> None:
    """Surplus lines, bad new-side ranges, and EOF newline mismatches raise PatchApplyError."""
    target = tmp_path / "s.qnt"
    target.write_text(source_text, encoding="utf-8")

    with pytest.raises(PatchApplyError, match=match):
        UnifiedDiffPatchApplier().apply(
            patch_text=patch_text,
            target_root=tmp_path,
            patch_path=Path("mutants/bad.patch"),
        )
    assert target.read_text(encoding="utf-8") == source_text


@pytest.mark.anyio
async def test_finding_4_patch_targets_restricted_to_configured_specs_and_imports(
    tmp_path: Path,
) -> None:
    """Only configured specs and their transitive imports are copied and patchable."""
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "mutants").mkdir()
    (project / "specs" / "helper.qnt").write_text(
        "module helper {\n  val step_inc = 1\n}\n", encoding="utf-8"
    )
    (project / "specs" / "counter.qnt").write_text(
        'import helper.* from "./helper"\n' + COUNTER_SPEC,
        encoding="utf-8",
    )
    (project / "specs" / "unrelated.qnt").write_text(
        "module unrelated {\n  val x = 1\n}\n", encoding="utf-8"
    )

    # 1. Patch targeting an unconfigured file is rejected with TOOL_ERROR
    bad_patch = (
        "# property: bounded_ok\n"
        "--- a/specs/unrelated.qnt\n"
        "+++ b/specs/unrelated.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        " module unrelated {\n"
        "-  val x = 1\n"
        "+  val x = 2\n"
        " }\n"
    )
    (project / "mutants" / "hit_unrelated.patch").write_text(bad_patch, encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\nspec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "[[verify.mutants]]\n"
        'name = "hit_unrelated"\ninstance = "counter_holds"\n'
        'patch = "mutants/hit_unrelated.patch"\n',
        encoding="utf-8",
    )

    cfg = load_config(project)
    res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(),
        port_allocator=FakePortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "not an allowed" in res.detail

    # 2. Direct applier enforces allowed_targets even when the regular file exists in target_root
    with pytest.raises(PatchApplyError, match="not an allowed"):
        UnifiedDiffPatchApplier().apply(
            patch_text=bad_patch,
            target_root=project,
            patch_path=Path("mutants/hit_unrelated.patch"),
            allowed_targets=frozenset({Path("specs/counter.qnt"), Path("specs/helper.qnt")}),
        )

    # 3. Patch targeting the imported helper IS allowed and unrelated.qnt is NOT copied
    helper_patch = (
        "# property: bounded_ok\n"
        "--- a/specs/helper.qnt\n"
        "+++ b/specs/helper.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        " module helper {\n"
        "-  val step_inc = 1\n"
        "+  val step_inc = 2\n"
        " }\n"
    )
    (project / "mutants" / "hit_helper.patch").write_text(helper_patch, encoding="utf-8")
    copied_sets: list[set[str]] = []

    def inspect_copy(request: ProcessRequest) -> ProcessResult:
        copy_root = Path(request.argv[-1]).parent.parent
        copied_sets.append(
            {p.relative_to(copy_root).as_posix() for p in copy_root.rglob("*") if p.is_file()}
        )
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

    helper_mutant = VerifyMutantConfig(
        name="hit_helper",
        instance="counter_holds",
        patch=Path("mutants/hit_helper.patch"),
        timeout_seconds=30.0,
    )
    ok_res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=helper_mutant,
        runner=_VerifyFakeRunner(inspect_copy),
        port_allocator=FakePortAllocator(start=43_700),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert ok_res.outcome is VerifyOutcome.HELD
    assert copied_sets == [{"specs/counter.qnt", "specs/helper.qnt"}]


@pytest.mark.anyio
async def test_finding_5_symlinked_entry_spec_preserves_canonical_path_for_relative_import(
    tmp_path: Path,
) -> None:
    """Symlinked entry spec keeps its canonical path in the snapshot so `./helper` resolves."""
    project = tmp_path / "project"
    (project / "specs" / "real").mkdir(parents=True)
    (project / "mutants").mkdir()
    (project / "specs" / "real" / "helper.qnt").write_text(
        "module helper {\n  val k = 1\n}\n",
        encoding="utf-8",
    )
    entry_text = 'import helper.* from "./helper"\n' + COUNTER_SPEC
    (project / "specs" / "real" / "entry.qnt").write_text(entry_text, encoding="utf-8")
    (project / "specs" / "alias.qnt").symlink_to(Path("real/entry.qnt"))

    patch_text = (
        "# property: bounded_ok\n"
        "--- a/specs/real/entry.qnt\n"
        "+++ b/specs/real/entry.qnt\n"
        "@@ -9,6 +9,6 @@\n"
        "   action step = {\n"
        "     if (count < 3) {\n"
        "-      count' = count + 1\n"
        "+      count' = count + 2\n"
        "     } else {\n"
        "       count' = 3\n"
        "     }\n"
    )
    (project / "mutants" / "m.patch").write_text(patch_text, encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/alias.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\nspec = "specs/alias.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "[[verify.mutants]]\n"
        'name = "m"\ninstance = "counter_holds"\npatch = "mutants/m.patch"\n',
        encoding="utf-8",
    )

    def check_canonical_layout(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        assert spec_path.as_posix().endswith("/specs/real/entry.qnt")
        # Relative import `./helper` exists right next to the canonical entry spec!
        assert (spec_path.parent / "helper.qnt").is_file()
        assert "count' = count + 2" in spec_path.read_text(encoding="utf-8")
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

    cfg = load_config(project)
    res = await verify_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=_VerifyFakeRunner(check_canonical_layout),
        port_allocator=FakePortAllocator(start=43_720),
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )
    assert res.outcome is VerifyOutcome.HELD
    assert res.spec == Path("specs/alias.qnt")


@pytest.mark.parametrize("huge_digits", ["9" * 5000, "999999999999"])
def test_finding_6_oversized_hunk_header_number_returns_patch_error_exit_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    huge_digits: str,
) -> None:
    """Oversized hunk header numbers raise PatchApplyError (never ValueError) and exit 3."""
    bad_patch = (
        "# property: bounded_ok\n"
        "--- a/specs/counter.qnt\n"
        "+++ b/specs/counter.qnt\n"
        f"@@ -1,{huge_digits} +1,1 @@\n"
        "-module counter {\n"
        "+module counter {\n"
    )
    project = _make_mutant_project(tmp_path, patch_text=bad_patch)

    with pytest.raises(PatchApplyError, match=r"exceed_bound\.patch"):
        UnifiedDiffPatchApplier().apply(
            patch_text=bad_patch,
            target_root=project,
            patch_path=Path("mutants/exceed_bound.patch"),
        )

    def ok_handler(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, {"stage": "verifying", "status": "ok"})
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime = _make_runtime(tmp_path, process_runner=_VerifyFakeRunner(ok_handler))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    cli_res = _cli_runner().invoke(cli_module.app, ["verify"])
    assert cli_res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert "TOOL_ERROR mutant:counter_holds:exceed_bound" in cli_res.stderr
    assert "exceed_bound.patch" in cli_res.stderr


def test_finding_7_wrong_property_mutant_violates_other_invariant_but_fails_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutant breaking `bounded_ok` while header names `non_negative` fails verify as surviving."""
    wrong_prop_patch = EXCEED_BOUND_PATCH.replace(
        "# property: bounded_ok",
        "# property: non_negative",
    )
    project = _make_mutant_project(
        tmp_path,
        patch_text=wrong_prop_patch,
        invariants='["non_negative", "bounded_ok"]',
    )

    def spec_aware_quint_handler(request: ProcessRequest) -> ProcessResult:
        spec_text = Path(request.argv[-1]).read_text(encoding="utf-8")
        checked_invs = set(_extract_flag(request.argv, "--invariant=").split(","))
        mutated_exceeds_bound = "count' = count + 2" in spec_text
        # `bounded_ok` is violated on the mutated spec, whereas `non_negative` still holds!
        if mutated_exceeds_bound and "bounded_ok" in checked_invs:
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

    runner = _VerifyFakeRunner(spec_aware_quint_handler)
    runtime = _make_runtime(tmp_path, process_runner=runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)
    monkeypatch.chdir(project)

    cli_res = _cli_runner().invoke(cli_module.app, ["verify"])
    assert cli_res.exit_code == VERIFY_EXIT_VIOLATION
    assert "HELD instance:counter_holds" in cli_res.stdout
    assert "VIOLATED mutant:counter_holds:exceed_bound" in cli_res.stderr
    assert "mutant survived: property 'non_negative' was not violated" in cli_res.stderr
    # Confirm instance checked both invariants while mutant checked ONLY `non_negative`.
    invs_passed = [_extract_flag(call.argv, "--invariant=") for call in runner.quint_calls]
    assert invs_passed == ["non_negative,bounded_ok", "non_negative"]


# -------------------------------------------------------- mutant preflight ---


@pytest.mark.anyio
async def test_preflight_mutant_passes_good_and_imported_patches_and_cleans_up(
    tmp_path: Path,
) -> None:
    """`preflight_mutant` validates, patches a copy, typechecks with `--out`, and cleans up."""
    from smolquint.mutants import preflight_mutant  # noqa: PLC0415  Direct unit test.
    from smolquint.quint import QuintToolchain  # noqa: PLC0415  Direct unit test.

    project = _make_mutant_project(tmp_path / "entry_proj")
    cfg = load_config(project)
    seen_copy_specs: list[Path] = []
    seen_copy_contents: list[str] = []

    def typecheck_handler(request: ProcessRequest) -> ProcessResult:
        assert request.argv[1] == "typecheck"
        spec_path = Path(request.argv[-1])
        if "smolquint-mutant-" in str(spec_path):
            seen_copy_specs.append(spec_path)
            seen_copy_contents.append(spec_path.read_text(encoding="utf-8"))
        _write_json_out(request, _default_counter_typecheck_ir())
        return ProcessResult(returncode=0, stdout="", stderr="")

    runner = FakeProcessRunner(typecheck_handler)
    res = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=runner,
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=cfg.specs,
    )

    assert res.passed is True
    assert res.error is None
    assert res.property_name == "bounded_ok"
    assert res.check_id == mutant_check_id("counter_holds", "exceed_bound")
    assert runner.started_calls == []
    expected_calls = 2  # 1 original spec + 1 patched copy
    assert len(runner.calls) == expected_calls
    assert len(seen_copy_specs) == 1
    assert not seen_copy_specs[0].resolve().is_relative_to(project.resolve())
    assert "count' = count + 2" in seen_copy_contents[0]
    assert not seen_copy_specs[0].exists()
    assert not seen_copy_specs[0].parent.parent.exists()
    assert (project / "specs" / "counter.qnt").read_text(encoding="utf-8") == COUNTER_SPEC

    # Patch modifying only an imported helper file also passes the no-op check and QuintToolchain.
    imp_project = tmp_path / "imp_proj"
    (imp_project / "specs").mkdir(parents=True)
    (imp_project / "mutants").mkdir()
    (imp_project / "specs" / "helper.qnt").write_text(
        "module helper {\n  val step_inc = 1\n}\n",
        encoding="utf-8",
    )
    (imp_project / "specs" / "counter.qnt").write_text(
        'import helper.* from "./helper"\n' + COUNTER_SPEC,
        encoding="utf-8",
    )
    helper_patch = (
        "# property: bounded_ok\n"
        "--- a/specs/helper.qnt\n"
        "+++ b/specs/helper.qnt\n"
        "@@ -1,3 +1,3 @@\n"
        " module helper {\n"
        "-  val step_inc = 1\n"
        "+  val step_inc = 2\n"
        " }\n"
    )
    (imp_project / "mutants" / "hit_helper.patch").write_text(helper_patch, encoding="utf-8")
    (imp_project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\nspec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "[[verify.mutants]]\n"
        'name = "hit_helper"\ninstance = "counter_holds"\n'
        'patch = "mutants/hit_helper.patch"\n',
        encoding="utf-8",
    )
    imp_cfg = load_config(imp_project)

    def ok_tc(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, _default_counter_typecheck_ir())
        return ProcessResult(returncode=0, stdout="", stderr="")

    imp_runner = FakeProcessRunner(ok_tc)
    imp_res = await preflight_mutant(
        toolchain=QuintToolchain(
            binary=tmp_path / "quint",
            quint_home=tmp_path / "quint-home",
        ),
        project_root=imp_cfg.root,
        instance=imp_cfg.verify.instances[0],
        mutant=imp_cfg.verify.mutants[0],
        runner=imp_runner,
        patch_applier=UnifiedDiffPatchApplier(),
        configured_specs=imp_cfg.specs,
    )
    assert imp_res.passed is True
    assert imp_res.error is None
    assert len(imp_runner.calls) == expected_calls
    assert all(call.argv[1] == "typecheck" for call in imp_runner.calls)


@pytest.mark.anyio
async def test_preflight_mutant_rejects_header_membership_and_apply_errors(
    tmp_path: Path,
) -> None:
    """Broken header, wrong property, and failing patch apply return TOOL_ERROR cleanly."""
    from smolquint.mutants import preflight_mutant  # noqa: PLC0415  Direct unit test.

    # 1. Missing header
    no_header = _make_mutant_project(
        tmp_path / "no_header",
        patch_text="--- a/specs/counter.qnt\n+++ b/specs/counter.qnt\n@@ -1 +1 @@\n-a\n+b\n",
    )
    cfg1 = load_config(no_header)
    runner1 = FakeProcessRunner()
    res1 = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg1.root,
        instance=cfg1.verify.instances[0],
        mutant=cfg1.verify.mutants[0],
        runner=runner1,
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res1.passed is False
    assert res1.error is not None
    assert res1.error.outcome is VerifyOutcome.TOOL_ERROR
    assert res1.error.target is None
    assert res1.error.detail is not None
    assert "must name one property" in res1.error.detail
    assert runner1.calls == []

    # 2. Property not in instance.invariants
    wrong_prop = _make_mutant_project(
        tmp_path / "wrong_prop",
        patch_text=EXCEED_BOUND_PATCH.replace("bounded_ok", "unknown_prop"),
    )
    cfg2 = load_config(wrong_prop)
    runner2 = FakeProcessRunner()
    res2 = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg2.root,
        instance=cfg2.verify.instances[0],
        mutant=cfg2.verify.mutants[0],
        runner=runner2,
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res2.passed is False
    assert res2.error is not None
    assert res2.error.outcome is VerifyOutcome.TOOL_ERROR
    assert res2.error.target == "unknown_prop"
    assert res2.error.detail is not None
    assert "not in instance" in res2.error.detail
    assert runner2.calls == []

    # 3. Patch fails to apply (via FakePatchApplier seam) and cleans up temp copy
    apply_fail = _make_mutant_project(tmp_path / "apply_fail")
    cfg3 = load_config(apply_fail)
    seen_roots: list[Path] = []

    def fail_apply(*, patch_text: str, target_root: Path, patch_path: Path) -> None:
        del patch_text, patch_path
        seen_roots.append(target_root)
        msg = "hunk #1 failed"
        raise PatchApplyError(msg)

    runner3 = FakeProcessRunner()
    res3 = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg3.root,
        instance=cfg3.verify.instances[0],
        mutant=cfg3.verify.mutants[0],
        runner=runner3,
        patch_applier=FakePatchApplier(handler=fail_apply),
    )
    assert res3.passed is False
    assert res3.error is not None
    assert res3.error.outcome is VerifyOutcome.TOOL_ERROR
    assert res3.error.target == "bounded_ok"
    assert res3.error.detail is not None
    assert "failed to apply" in res3.error.detail
    assert runner3.calls == []
    assert len(seen_roots) == 1
    assert not seen_roots[0].exists()


@pytest.mark.anyio
async def test_preflight_mutant_rejects_noop_patches(tmp_path: Path) -> None:
    """A patch whose applied copy is identical to the original fails as TOOL_ERROR."""
    from smolquint.mutants import preflight_mutant  # noqa: PLC0415  Direct unit test.

    # 1. No-op unified diff (replaces a line with itself) rejected as TOOL_ERROR without typecheck
    noop_patch = EXCEED_BOUND_PATCH.replace(
        "+      count' = count + 2",
        "+      count' = count + 1",
    )
    noop_proj = _make_mutant_project(tmp_path / "noop_diff", patch_text=noop_patch)
    cfg1 = load_config(noop_proj)
    runner1 = FakeProcessRunner()
    res1 = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg1.root,
        instance=cfg1.verify.instances[0],
        mutant=cfg1.verify.mutants[0],
        runner=runner1,
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert res1.passed is False
    assert res1.error is not None
    assert res1.error.outcome is VerifyOutcome.TOOL_ERROR
    assert res1.error.target == "bounded_ok"
    assert res1.error.invariants == ("bounded_ok",)
    assert res1.error.detail is not None
    assert "no-op" in res1.error.detail
    assert runner1.calls == []

    # 2. Default FakePatchApplier (leaves copy untouched) also trips the no-op guard
    fake_noop_proj = _make_mutant_project(tmp_path / "fake_noop")
    cfg2 = load_config(fake_noop_proj)
    fake_noop_applier = FakePatchApplier()
    runner2 = FakeProcessRunner()
    res2 = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg2.root,
        instance=cfg2.verify.instances[0],
        mutant=cfg2.verify.mutants[0],
        runner=runner2,
        patch_applier=fake_noop_applier,
    )
    assert res2.passed is False
    assert res2.error is not None
    assert res2.error.outcome is VerifyOutcome.TOOL_ERROR
    assert res2.error.detail is not None
    assert "no-op" in res2.error.detail
    assert runner2.calls == []
    assert len(fake_noop_applier.calls) == 1
    assert not fake_noop_applier.calls[0].target_root.exists()


@pytest.mark.anyio
async def test_preflight_mutant_rejects_ill_typed_and_typecheck_tool_errors(
    tmp_path: Path,
) -> None:
    """Ill-typed mutants and `quint typecheck` tool failures return TOOL_ERROR and clean up."""
    from smolquint.mutants import preflight_mutant  # noqa: PLC0415  Direct unit test.

    project = _make_mutant_project(tmp_path / "ill_typed")
    cfg = load_config(project)
    seen_copy_specs: list[Path] = []
    expected_elapsed = 0.25
    ticks = iter([10.0, 10.0 + expected_elapsed])

    def type_err_handler(request: ProcessRequest) -> ProcessResult:
        spec_path = Path(request.argv[-1])
        if "smolquint-mutant-" not in str(spec_path):
            _write_json_out(request, _default_counter_typecheck_ir())
            return ProcessResult(returncode=0, stdout="", stderr="")
        seen_copy_specs.append(spec_path)
        _write_json_out(
            request,
            {
                "stage": "typechecking",
                "errors": [{"explanation": "Couldn't unify int and str"}],
            },
        )
        return ProcessResult(returncode=1, stdout="", stderr="")

    res = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=FakeProcessRunner(type_err_handler),
        patch_applier=UnifiedDiffPatchApplier(),
        clock=lambda: next(ticks),
    )
    assert res.passed is False
    assert res.error is not None
    assert res.error.outcome is VerifyOutcome.TOOL_ERROR
    assert res.error.target == "bounded_ok"
    assert res.error.returncode == 1
    assert res.error.duration_seconds == expected_elapsed
    assert res.error.detail is not None
    assert "Couldn't unify int and str" in res.error.detail
    assert len(seen_copy_specs) == 1
    assert not seen_copy_specs[0].exists()
    assert (project / "specs" / "counter.qnt").read_text(encoding="utf-8") == COUNTER_SPEC

    # Tool timeout on mutant typecheck also produces TOOL_ERROR with the timeout detail.
    def timeout_mutant_handler(request: ProcessRequest) -> ProcessResult:
        if "smolquint-mutant-" not in request.argv[-1]:
            _write_json_out(request, _default_counter_typecheck_ir())
            return ProcessResult(returncode=0, stdout="", stderr="")
        return ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True)

    timeout_res = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=FakeProcessRunner(timeout_mutant_handler),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert timeout_res.passed is False
    assert timeout_res.error is not None
    assert timeout_res.error.outcome is VerifyOutcome.TOOL_ERROR
    assert timeout_res.error.detail is not None
    assert "timed out" in timeout_res.error.detail


@pytest.mark.anyio
async def test_preflight_mutant_reports_copy_setup_and_cleanup_errors_and_sigterm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copy setup/cleanup failures return TOOL_ERROR and SIGTERM cleans up without check_id."""
    import tempfile as _tempfile  # noqa: PLC0415  Inject TemporaryDirectory errors cleanly.

    from smolquint.mutants import preflight_mutant  # noqa: PLC0415  Direct unit test.

    project = _make_mutant_project(tmp_path / "copy_err")
    cfg = load_config(project)

    # 1. Setup error (TMPDIR inside project)
    inner_tmp = project / "inner-tmp"
    inner_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(inner_tmp))
    monkeypatch.setattr(_tempfile, "tempdir", None)
    setup_res = await preflight_mutant(
        toolchain=_make_toolchain(tmp_path),
        project_root=cfg.root,
        instance=cfg.verify.instances[0],
        mutant=cfg.verify.mutants[0],
        runner=FakeProcessRunner(),
        patch_applier=UnifiedDiffPatchApplier(),
    )
    assert setup_res.passed is False
    assert setup_res.error is not None
    assert setup_res.error.outcome is VerifyOutcome.TOOL_ERROR
    assert setup_res.error.detail is not None
    assert "temporary spec copy setup failed" in setup_res.error.detail
    monkeypatch.delenv("TMPDIR")
    monkeypatch.setattr(_tempfile, "tempdir", None)

    # 2. Persistent cleanup OSError
    real_tempdir = _tempfile.TemporaryDirectory
    leaked: list[_tempfile.TemporaryDirectory[str]] = []

    class _StickyTempDir:
        def __init__(
            self,
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | Path | None = None,  # noqa: A002  Matches TemporaryDirectory signature.
        ) -> None:
            self._inner = real_tempdir(suffix=suffix, prefix=prefix, dir=dir)
            self.name = self._inner.name
            self._fail = prefix == "smolquint-mutant-"
            if self._fail:
                leaked.append(self._inner)

        def __enter__(self) -> str:
            return self.name

        def __exit__(self, *args: object) -> None:
            del args
            self.cleanup()

        def cleanup(self) -> None:
            if self._fail:
                msg = "busy"
                raise OSError(msg)
            self._inner.cleanup()

    def ok_tc(request: ProcessRequest) -> ProcessResult:
        _write_json_out(request, _default_counter_typecheck_ir())
        return ProcessResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_tempfile, "TemporaryDirectory", _StickyTempDir)
    try:
        cleanup_res = await preflight_mutant(
            toolchain=_make_toolchain(tmp_path),
            project_root=cfg.root,
            instance=cfg.verify.instances[0],
            mutant=cfg.verify.mutants[0],
            runner=FakeProcessRunner(ok_tc),
            patch_applier=UnifiedDiffPatchApplier(),
        )
        assert cleanup_res.passed is False
        assert cleanup_res.error is not None
        assert cleanup_res.error.outcome is VerifyOutcome.TOOL_ERROR
        assert cleanup_res.error.detail is not None
        assert "Failed to remove temporary mutant directory" in cleanup_res.error.detail
    finally:
        monkeypatch.setattr(_tempfile, "TemporaryDirectory", real_tempdir)
        for inner in leaked:
            inner.cleanup()


@pytest.mark.anyio
async def test_preflight_mutant_sigterm_removes_temp_copy_without_single_check_id(
    tmp_path: Path,
) -> None:
    """SIGTERM during preflight removes the temp copy and omits a single check_id."""
    from smolquint.mutants import preflight_mutant  # noqa: PLC0415  Direct unit test.

    project = _make_mutant_project(tmp_path / "sigterm_err")
    cfg = load_config(project)
    captured_roots: list[Path] = []

    async def sigterm_typecheck(request: ProcessRequest) -> ProcessResult:
        if "smolquint-mutant-" in request.argv[-1]:
            captured_roots.append(Path(request.argv[-1]).parent.parent)
            os.kill(os.getpid(), signal.SIGTERM)
        await anyio.sleep(60)
        return ProcessResult(returncode=0, stdout="", stderr="")  # pragma: no cover

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda _ctx: preflight_mutant(
                toolchain=_make_toolchain(tmp_path),
                project_root=cfg.root,
                instance=cfg.verify.instances[0],
                mutant=cfg.verify.mutants[0],
                runner=FakeProcessRunner(sigterm_typecheck),
                patch_applier=UnifiedDiffPatchApplier(),
            ),
            command_label="Verification",
        )
    assert exc_info.value.signal_name == "SIGTERM"
    assert exc_info.value.check_id is None
    assert len(captured_roots) == 1
    assert not captured_roots[0].exists()
