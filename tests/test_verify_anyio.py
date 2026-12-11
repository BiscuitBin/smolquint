# Copyright 2026 Steven Cutting
"""Dual-backend AnyIO tests for async `verify`, supervision, mutants, split receipts, and join."""

import contextlib
import gzip
import hashlib
import io
import json
import os
import select
import signal
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
import typer
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.verify as verify_module
from smolquint.async_process import AsyncProcessRunner
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME, VerifyInstanceConfig, load_config
from smolquint.errors import DownloadError, ToolExecutionError
from smolquint.fakes import (
    FakeAsyncManagedProcess,
    FakeAsyncProcessRunner,
    FakeDownloader,
    FakePortAllocator,
    FakeProcessRunner,
)
from smolquint.mutants import UnifiedDiffPatchApplier, verify_mutant
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import LoopbackPortAllocator, ProcessRequest, ProcessResult
from smolquint.split import VerifyPart, build_verify_receipt, load_verify_receipt
from smolquint.verify import (
    VERIFY_EXIT_OK,
    VERIFY_EXIT_TOOL_ERROR,
    VerifyOutcome,
    VerifyToolchain,
    verify_canary,
    verify_instance,
    verify_witness,
)
from smolquint.workflows import Runtime, run_verify, run_verify_join

NON_EMPTY_TRACE: list[dict[str, object]] = [{"id": 0, "kind": "app", "opcode": "Rec", "args": []}]
EXPECTED_TWO_PIDS = 2

COUNTER_SPEC = (
    "module counter {\n"
    "  var count: int\n"
    "  action init = { count' = 0 }\n"
    "  action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
    "  val non_negative = count >= 0\n"
    "  val bounded_ok = count >= 0 and count <= 3\n"
    "  val canary_moves = count < 1\n"
    "  val reached_three = count == 3\n"
    "}\n"
)

MUTANT_PATCH = (
    "# property: bounded_ok\n"
    "--- a/specs/counter.qnt\n"
    "+++ b/specs/counter.qnt\n"
    "@@ -3,2 +3,2 @@\n"
    "   action init = { count' = 0 }\n"
    "-  action step = { if (count < 3) { count' = count + 1 } else { count' = 3 } }\n"
    "+  action step = { if (count < 3) { count' = count + 2 } else { count' = 3 } }\n"
)


def _build_deterministic_archive(files: dict[str, tuple[bytes, int]]) -> bytes:
    """Build a deterministic `.tar.gz` archive (`mtime=0`) matching test fixture SHA stability."""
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


def _make_pins(
    *,
    quint_bytes: bytes,
    apalache_script: bytes = b"#!/bin/sh\nexit 0\n",
) -> tuple[PinSet, dict[str, bytes]]:
    eval_tar = _build_deterministic_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    jre_linux = _build_deterministic_archive(
        {"jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)}
    )
    jre_darwin = _build_deterministic_archive(
        {"jdk-21.0.13.1+2-jre/Contents/Home/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)}
    )
    apal_tar = _build_deterministic_archive(
        {
            "apalache/bin/apalache-mc": (apalache_script, 0o755),
            "apalache/lib/apalache.jar": (b"fake-jar", 0o644),
        }
    )
    quint_sha = hashlib.sha256(quint_bytes).hexdigest()
    eval_sha = hashlib.sha256(eval_tar).hexdigest()
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={
            Platform.LINUX_X86_64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/quint-linux",
                sha256=quint_sha,
                filename="quint-linux",
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="quint",
                version="0.35.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/quint-darwin",
                sha256=quint_sha,
                filename="quint-darwin",
            ),
        },
        evaluator={
            Platform.LINUX_X86_64: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=Platform.LINUX_X86_64,
                url="https://example.invalid/eval-linux.tar.gz",
                sha256=eval_sha,
                filename="eval-linux.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("quint_evaluator"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="rust-evaluator",
                version="v0.8.0",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/eval-darwin.tar.gz",
                sha256=eval_sha,
                filename="eval-darwin.tar.gz",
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
                sha256=hashlib.sha256(jre_linux).hexdigest(),
                filename="jre-linux.tar.gz",
                kind=ArtifactKind.ARCHIVE,
                required_executables=(Path("jdk-21.0.13.1+2-jre/bin/java"),),
            ),
            Platform.DARWIN_ARM64: ArtifactPin(
                name="jre",
                version="jdk-21.0.13.1+2",
                platform=Platform.DARWIN_ARM64,
                url="https://example.invalid/jre-darwin.tar.gz",
                sha256=hashlib.sha256(jre_darwin).hexdigest(),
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
            sha256=hashlib.sha256(apal_tar).hexdigest(),
            filename="apalache.tgz",
            kind=ArtifactKind.ARCHIVE,
            required_executables=(Path("apalache/bin/apalache-mc"),),
        ),
    )
    payloads = {
        pins.quint_for(Platform.LINUX_X86_64).url: quint_bytes,
        pins.quint_for(Platform.DARWIN_ARM64).url: quint_bytes,
        pins.evaluator_for(Platform.LINUX_X86_64).url: eval_tar,
        pins.evaluator_for(Platform.DARWIN_ARM64).url: eval_tar,
        pins.jre_for(Platform.LINUX_X86_64).url: jre_linux,
        pins.jre_for(Platform.DARWIN_ARM64).url: jre_darwin,
        pins.apalache.url: apal_tar,
    }
    return pins, payloads


def _make_verify_project(root: Path, *, with_mutant: bool = True) -> Path:
    (root / "specs").mkdir(parents=True, exist_ok=True)
    (root / "specs" / "counter.qnt").write_text(COUNTER_SPEC, encoding="utf-8")
    mutant_block = ""
    if with_mutant:
        (root / "mutants").mkdir(parents=True, exist_ok=True)
        (root / "mutants" / "mut_a.patch").write_text(MUTANT_PATCH, encoding="utf-8")
        mutant_block = (
            "\n[[verify.mutants]]\n"
            'name = "mut_a"\n'
            'instance = "alpha"\n'
            'patch = "mutants/mut_a.patch"\n'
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
        'invariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_moves"\n'
        'witnesses = ["reached_three"]\n'
        f"{mutant_block}",
        encoding="utf-8",
    )
    return root


def _stubborn_apalache_script(server_pid_file: Path) -> bytes:
    """Fake `apalache-mc` that binds `--port=<N>`, ignores SIGTERM, and records its PID."""
    return (
        f"#!{sys.executable}\n"
        "import os, pathlib, signal, socket, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "port = int(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--port=')))\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.bind(('127.0.0.1', port))\n"
        "sock.listen(5)\n"
        f"p = pathlib.Path({str(server_pid_file)!r})\n"
        "tmp = p.with_suffix('.tmp')\n"
        "tmp.write_text(f'{os.getpid()}\\n', encoding='utf-8')\n"
        "tmp.replace(p)\n"
        "while True:\n"
        "    time.sleep(60)\n"
    ).encode()


def _hanging_quint_for_kind(
    *,
    ready_file: Path,
    block_kind: str,
) -> bytes:
    """Fake `quint` that passes earlier checks and blocks with a stubborn grandchild on target."""
    grandchild_code = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while True:\n"
        "    time.sleep(60)\n"
    )
    return (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, subprocess, sys, time\n"
        "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
        "obs = [a.removeprefix('--observation=') for a in sys.argv "
        "if a.startswith('--observation=')]\n"
        "inv = next((a.removeprefix('--invariant=') for a in sys.argv "
        "if a.startswith('--invariant=')), '')\n"
        "is_mutant = 'smolquint-mutant-' in sys.argv[-1]\n"
        "if obs:\n"
        "    kind = 'witness'\n"
        "elif is_mutant:\n"
        "    kind = 'mutant'\n"
        "elif inv == 'canary_moves':\n"
        "    kind = 'canary'\n"
        "else:\n"
        "    kind = 'instance'\n"
        f"if kind == {block_kind!r}:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"    child = subprocess.Popen([sys.executable, '-I', '-c', {grandchild_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"    ready = pathlib.Path({str(ready_file)!r})\n"
        "    tmp = ready.with_suffix('.tmp')\n"
        "    tmp.write_text(f'{os.getpid()}\\n{child.pid}\\n{sys.argv[-1]}\\n', "
        "encoding='utf-8')\n"
        "    tmp.replace(ready)\n"
        "    while True:\n"
        "        time.sleep(60)\n"
        "if kind == 'witness':\n"
        "    payload = {'stage': 'verifying', 'status': 'observed', 'reached': obs}\n"
        "    pathlib.Path(out).write_text(json.dumps(payload), encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if kind in ('canary', 'mutant'):\n"
        "    payload = {'stage': 'verifying', 'status': 'violation', "
        "'message': 'found a counterexample', 'trace': [{'id': 0}]}\n"
        "    pathlib.Path(out).write_text(json.dumps(payload), encoding='utf-8')\n"
        "    sys.exit(1)\n"
        "payload = {'stage': 'verifying', 'status': 'ok'}\n"
        "pathlib.Path(out).write_text(json.dumps(payload), encoding='utf-8')\n"
        "sys.exit(0)\n"
    ).encode()


def _read_nonempty(path: Path) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


async def _wait_for_file(path: Path, *, timeout_seconds: float = 10.0) -> str:
    with anyio.move_on_after(timeout_seconds):
        while True:
            text = _read_nonempty(path)
            if text is not None:
                return text
            await anyio.sleep(0.02)
    msg = f"timed out waiting for {path}"
    raise AssertionError(msg)


async def _assert_pid_gone(pid: int, *, timeout_seconds: float = 5.0) -> None:
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await anyio.sleep(0.02)
    msg = f"process {pid} still alive after {timeout_seconds}s"
    raise AssertionError(msg)


async def _assert_group_gone(pgid: int, *, timeout_seconds: float = 5.0) -> None:
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return
            await anyio.sleep(0.02)
    msg = f"process group {pgid} still alive after {timeout_seconds}s"
    raise AssertionError(msg)


def _kill_recorded_pids(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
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


def _wait_fd_byte(fd: int, *, timeout_seconds: float = 5.0) -> bytes:
    ready, _, _ = select.select([fd], [], [], timeout_seconds)
    if not ready:
        msg = f"timed out after {timeout_seconds}s waiting on fd {fd}"
        raise TimeoutError(msg)
    return os.read(fd, 1)


def _close_fds(fds: tuple[int, ...]) -> None:
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


# -------- 1. Real-signal verify, canary, witness, mutant on both backends ---


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize(
    ("block_kind", "expected_check_id"),
    [
        ("instance", "instance:alpha"),
        ("canary", "canary:alpha:canary_moves"),
        ("witness", "witness:alpha:reached_three"),
        ("mutant", "mutant:alpha:mut_a"),
    ],
)
async def test_real_signal_cancels_verify_check_kills_both_groups_and_restores_mutant(
    tmp_path: Path,
    sig: signal.Signals,
    block_kind: str,
    expected_check_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real SIGINT/SIGTERM/SIGHUP kills Apalache+Quint groups, cleans mutant copy, and exits 3."""
    project = _make_verify_project(tmp_path / f"proj-{sig.name}-{block_kind}", with_mutant=True)
    server_pid_file = tmp_path / f"srv-{sig.name}-{block_kind}.pid"
    quint_ready_file = tmp_path / f"quint-{sig.name}-{block_kind}.pids"

    pins, payloads = _make_pins(
        quint_bytes=_hanging_quint_for_kind(ready_file=quint_ready_file, block_kind=block_kind),
        apalache_script=_stubborn_apalache_script(server_pid_file),
    )
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-{sig.name}-{block_kind}",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.15),
        pins=pins,
        port_allocator=LoopbackPortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
    )

    body_done = anyio.Event()
    caught: CommandCancelledError | None = None

    async def _signal_when_ready() -> None:
        await _wait_for_file(quint_ready_file, timeout_seconds=10.0)
        if not body_done.is_set():
            os.kill(os.getpid(), sig)

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_signal_when_ready)
            try:
                await cli_module.run_command_async(
                    lambda ctx: run_verify(project, runtime, command_ctx=ctx),
                    command_label="Verification",
                )
            except CommandCancelledError as exc:
                caught = exc
            finally:
                body_done.set()

        srv_pid = int(server_pid_file.read_text(encoding="utf-8").strip())
        quint_lines = quint_ready_file.read_text(encoding="utf-8").splitlines()
        quint_pid = int(quint_lines[0])
        grandchild_pid = int(quint_lines[1])
        spec_arg = Path(quint_lines[2])

        for pid in (srv_pid, quint_pid, grandchild_pid):
            await _assert_pid_gone(pid)
        await _assert_group_gone(srv_pid)
        await _assert_group_gone(quint_pid)

        if block_kind == "mutant":
            _assert_mutant_restored(spec_arg, project)

        assert caught is not None
        assert caught.sig is sig
        assert caught.check_id == expected_check_id
        assert str(caught) == f"Verification interrupted by {sig.name} during {expected_check_id}."

        with pytest.raises(typer.Exit) as exit_info:
            cli_module.handle_command_cancelled(caught, cancel_exit_code=VERIFY_EXIT_TOOL_ERROR)
        assert exit_info.value.exit_code == VERIFY_EXIT_TOOL_ERROR
        captured = capsys.readouterr()
        assert captured.out == ""
        assert (
            captured.err
            == f"Error: Verification interrupted by {sig.name} during {expected_check_id}.\n"
        )
    finally:
        _kill_recorded_pids(server_pid_file)
        _kill_recorded_pids(quint_ready_file)


def _assert_mutant_restored(spec_arg: Path, project: Path) -> None:
    """Assert the temporary mutant copy is gone and the project's spec is untouched."""
    assert "smolquint-mutant-" in str(spec_arg)
    assert not spec_arg.exists()
    assert not spec_arg.parent.parent.exists()
    assert (project / "specs" / "counter.qnt").read_text(encoding="utf-8") == COUNTER_SPEC


# -- 2. Synchronous mutant restore under direct mid-check CancelScope cancel --


@pytest.mark.anyio
async def test_mutant_restore_runs_synchronously_on_mid_check_cancel_on_both_backends(
    tmp_path: Path,
) -> None:
    """Cancelling `verify_mutant` mid-check kills server+quint and removes temp spec copy."""
    project = _make_verify_project(tmp_path / "mutant-cancel-proj", with_mutant=True)
    cfg = load_config(project)
    server_pid_file = tmp_path / "mutant-srv.pid"
    quint_ready_file = tmp_path / "mutant-quint.pids"

    jre_bin = tmp_path / "jre-bin"
    jre_bin.mkdir()
    ap_bin = tmp_path / "ap" / "bin" / "apalache-mc"
    ap_bin.parent.mkdir(parents=True)
    ap_bin.write_bytes(_stubborn_apalache_script(server_pid_file))
    ap_bin.chmod(0o755)
    quint_bin = tmp_path / "quint"
    quint_bin.write_bytes(
        _hanging_quint_for_kind(ready_file=quint_ready_file, block_kind="mutant")
    )
    quint_bin.chmod(0o755)
    quint_home = tmp_path / "qh"
    quint_home.mkdir()

    toolchain = VerifyToolchain(
        quint_binary=quint_bin,
        quint_home=quint_home,
        java_bin_dir=jre_bin,
        apalache_mc=ap_bin,
        apalache_version="0.62.4",
    )
    runner = AsyncProcessRunner(terminate_grace_seconds=0.15)
    completed = False

    try:
        with anyio.CancelScope() as outer:

            async def _cancel_mid_check() -> None:
                await _wait_for_file(quint_ready_file, timeout_seconds=10.0)
                outer.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_mid_check)
                await verify_mutant(
                    toolchain=toolchain,
                    project_root=cfg.root,
                    instance=cfg.verify.instances[0],
                    mutant=cfg.verify.mutants[0],
                    runner=runner,
                    port_allocator=LoopbackPortAllocator(),
                    patch_applier=UnifiedDiffPatchApplier(),
                    configured_specs=cfg.specs,
                )
                completed = True  # pragma: no cover  Must be cancelled before returning.

        assert outer.cancelled_caught is True
        assert completed is False

        srv_pid = int(server_pid_file.read_text(encoding="utf-8").strip())
        lines = quint_ready_file.read_text(encoding="utf-8").splitlines()
        quint_pid = int(lines[0])
        grandchild_pid = int(lines[1])
        mutant_spec = Path(lines[2])

        for pid in (srv_pid, quint_pid, grandchild_pid):
            await _assert_pid_gone(pid)
        await _assert_group_gone(srv_pid)
        await _assert_group_gone(quint_pid)
        _assert_mutant_restored(mutant_spec, project)
    finally:
        _kill_recorded_pids(server_pid_file)
        _kill_recorded_pids(quint_ready_file)


# -- 3. Settle-before-receipt & late signals on --part and verify join --------


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_signal_as_last_check_finishes_before_receipt_leaves_no_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """Real signal after last tool exits and before receipt write leaves no receipt and exits 3."""
    project = _make_verify_project(tmp_path / f"late-part-{sig.name}", with_mutant=True)
    receipt_path = tmp_path / f"late-part-{sig.name}.json"

    def _quint_ok(request: ProcessRequest) -> ProcessResult:
        out_path = Path(
            next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out="))
        )
        obs = [
            a.removeprefix("--observation=")
            for a in request.argv
            if a.startswith("--observation=")
        ]
        if obs:
            out_path.write_text(
                json.dumps({"stage": "verifying", "status": "observed", "reached": obs}),
                encoding="utf-8",
            )
            return ProcessResult(returncode=0, stdout="", stderr="")
        inv = next(
            a.removeprefix("--invariant=") for a in request.argv if a.startswith("--invariant=")
        )
        if inv == "canary_moves" or "smolquint-mutant-" in request.argv[-1]:
            out_path.write_text(
                json.dumps(
                    {
                        "stage": "verifying",
                        "status": "violation",
                        "message": "found a counterexample",
                        "trace": NON_EMPTY_TRACE,
                    }
                ),
                encoding="utf-8",
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        out_path.write_text(
            json.dumps({"stage": "verifying", "status": "ok"}),
            encoding="utf-8",
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    def _start_handler(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return FakeAsyncManagedProcess(owned_ports={port})
        return FakeAsyncManagedProcess(exit_result=_quint_ok(request))

    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-late-{sig.name}",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_start_handler),
        pins=pins,
        port_allocator=FakePortAllocator(start=47_000),
        patch_applier=UnifiedDiffPatchApplier(),
    )

    # Part 1/2 of 4 checks runs 2 checks: instance:alpha then witness:alpha:reached_three.
    # Deliver a real signal synchronously inside parse_quint_verify_output on the 2nd (last) check,
    # after the tool has already exited and before the receipt is written.
    real_parse = verify_module.parse_quint_verify_output
    parse_calls = [0]

    def _parse_and_signal_on_last(
        returncode: int,
        out_path: Path,
    ) -> verify_module.ParsedQuintVerify:
        parsed = real_parse(returncode, out_path)
        parse_calls[0] += 1
        if parse_calls[0] == EXPECTED_TWO_PIDS:
            os.kill(os.getpid(), sig)
        return parsed

    monkeypatch.setattr(verify_module, "parse_quint_verify_output", _parse_and_signal_on_last)

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda ctx: run_verify(
                project,
                runtime,
                part=VerifyPart(index=1, total=2),
                receipt_path=receipt_path,
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    assert not receipt_path.exists()
    assert exc_info.value.sig is sig
    assert exc_info.value.check_id == "witness:alpha:reached_three"
    assert str(exc_info.value) == (
        f"Verification interrupted by {sig.name} during witness:alpha:reached_three."
    )


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_real_cli_part_signal_after_last_tool_exits_leaves_no_receipt_and_exits_3(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    """Real subprocess CLI `--part 1/2`: tool signals parent on exit before receipt write -> 3."""
    project = _make_verify_project(tmp_path / f"cli-late-{sig.name}", with_mutant=True)
    receipt_path = tmp_path / f"cli-late-{sig.name}.json"
    cache_dir = tmp_path / f"cli-late-cache-{sig.name}"
    server_pid_file = tmp_path / f"cli-late-srv-{sig.name}.pid"

    # Fake quint writes valid --out JSON; on the 2nd check (witness:alpha:reached_three, last of
    # part 1/2), it delivers `sig` to its parent (`smolquint verify`) and immediately exits 0.
    fake_quint = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, sys\n"
        "out = next(a.removeprefix('--out=') for a in sys.argv if a.startswith('--out='))\n"
        "obs = [a.removeprefix('--observation=') for a in sys.argv "
        "if a.startswith('--observation=')]\n"
        "if obs:\n"
        "    payload = {'stage': 'verifying', 'status': 'observed', 'reached': obs}\n"
        "    pathlib.Path(out).write_text(json.dumps(payload), encoding='utf-8')\n"
        f"    os.kill(os.getppid(), {int(sig)})\n"
        "    sys.exit(0)\n"
        "pathlib.Path(out).write_text("
        "json.dumps({'stage': 'verifying', 'status': 'ok'}), encoding='utf-8')\n"
        "sys.exit(0)\n"
    ).encode()
    apalache_script = _stubborn_apalache_script(server_pid_file)
    pins, payloads = _make_pins(quint_bytes=fake_quint, apalache_script=apalache_script)

    driver = "\n".join(
        [
            "import os, pathlib",
            "import smolquint.cli as cli_module",
            "from smolquint.async_process import AsyncProcessRunner",
            "from smolquint.fakes import FakeDownloader, FakeProcessRunner",
            "from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform",
            "from smolquint.process import LoopbackPortAllocator",
            "from smolquint.workflows import Runtime",
            f"os.chdir({str(project)!r})",
            f"q_bytes = {fake_quint!r}",
            f"e_bytes = {payloads[pins.evaluator_for(Platform.LINUX_X86_64).url]!r}",
            f"j_bytes = {payloads[pins.jre_for(Platform.LINUX_X86_64).url]!r}",
            f"a_bytes = {payloads[pins.apalache.url]!r}",
            (
                "q_pin = ArtifactPin('quint', '0.35.0', Platform.LINUX_X86_64, "
                f"{pins.quint_for(Platform.LINUX_X86_64).url!r}, "
                f"{pins.quint_for(Platform.LINUX_X86_64).sha256!r}, 'quint-linux')"
            ),
            (
                "e_pin = ArtifactPin('rust-evaluator', 'v0.8.0', Platform.LINUX_X86_64, "
                f"{pins.evaluator_for(Platform.LINUX_X86_64).url!r}, "
                f"{pins.evaluator_for(Platform.LINUX_X86_64).sha256!r}, 'eval.tar.gz', "
                "kind=ArtifactKind.ARCHIVE, "
                "required_executables=(pathlib.Path('quint_evaluator'),))"
            ),
            (
                "j_pin = ArtifactPin('jre', 'jdk-21.0.13.1+2', Platform.LINUX_X86_64, "
                f"{pins.jre_for(Platform.LINUX_X86_64).url!r}, "
                f"{pins.jre_for(Platform.LINUX_X86_64).sha256!r}, 'jre.tar.gz', "
                "kind=ArtifactKind.ARCHIVE, "
                "required_executables=(pathlib.Path('jdk-21.0.13.1+2-jre/bin/java'),))"
            ),
            (
                "a_pin = ArtifactPin('apalache', '0.62.4', None, "
                f"{pins.apalache.url!r}, {pins.apalache.sha256!r}, 'ap.tgz', "
                "kind=ArtifactKind.ARCHIVE, "
                "required_executables=(pathlib.Path('apalache/bin/apalache-mc'),))"
            ),
            "pins = PinSet.create(",
            "    quint_version='0.35.0', quint={Platform.LINUX_X86_64: q_pin},",
            "    evaluator_version='v0.8.0', evaluator={Platform.LINUX_X86_64: e_pin},",
            "    jre={Platform.LINUX_X86_64: j_pin}, apalache=a_pin,",
            ")",
            "rt = Runtime(",
            "    platform=Platform.LINUX_X86_64,",
            f"    cache_dir=pathlib.Path({str(cache_dir)!r}),",
            (
                "    downloader=FakeDownloader({q_pin.url: q_bytes, e_pin.url: e_bytes, "
                "j_pin.url: j_bytes, a_pin.url: a_bytes}),"
            ),
            "    process_runner=FakeProcessRunner(),",
            "    async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.15),",
            "    pins=pins,",
            "    port_allocator=LoopbackPortAllocator(),",
            ")",
            "cli_module._build_runtime = lambda: rt",
            (
                f"cli_module.app(['verify', '--part', '1/2', '--receipt', {str(receipt_path)!r}], "
                "prog_name='smolquint')"
            ),
        ]
    )

    outer = AsyncProcessRunner(terminate_grace_seconds=0.5)
    try:
        result = await outer.run(
            ProcessRequest(
                argv=(sys.executable, "-c", driver),
                cwd=project,
                env=_subprocess_env(),
                timeout_seconds=15.0,
            )
        )
        assert result.timed_out is False
        assert result.returncode == VERIFY_EXIT_TOOL_ERROR, (
            f"stdout={result.stdout!r}, stderr={result.stderr!r}"
        )
        assert result.stdout == ""
        assert f"Error: Verification interrupted by {sig.name}" in result.stderr
        assert not receipt_path.exists()
        if server_pid_file.is_file():
            await _assert_pid_gone(int(server_pid_file.read_text(encoding="utf-8").strip()))
    finally:
        _kill_recorded_pids(server_pid_file)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signal_during_verify_report_rendering_removes_receipt_and_exits_3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """A signal delivered during `_emit_verify_report` removes the written receipt and exits 3."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)
    project = _make_verify_project(tmp_path / f"render-sig-{sig.name}", with_mutant=False)
    receipt_path = tmp_path / f"render-sig-{sig.name}.json"
    monkeypatch.chdir(project)

    def _start_handler(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return FakeAsyncManagedProcess(owned_ports={port})
        out = Path(next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out=")))
        obs = [
            a.removeprefix("--observation=")
            for a in request.argv
            if a.startswith("--observation=")
        ]
        if obs:
            out.write_text(
                json.dumps({"stage": "verifying", "status": "observed", "reached": obs}),
                encoding="utf-8",
            )
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=0, stdout="", stderr="")
            )
        inv = next(
            a.removeprefix("--invariant=") for a in request.argv if a.startswith("--invariant=")
        )
        if inv == "canary_moves":
            out.write_text(
                json.dumps(
                    {
                        "stage": "verifying",
                        "status": "violation",
                        "message": "found a counterexample",
                        "trace": NON_EMPTY_TRACE,
                    }
                ),
                encoding="utf-8",
            )
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=1, stdout="", stderr="")
            )
        out.write_text(json.dumps({"stage": "verifying", "status": "ok"}), encoding="utf-8")
        return FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr="")
        )

    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-render-{sig.name}",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_start_handler),
        pins=pins,
        port_allocator=FakePortAllocator(start=47_200),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    real_emit = cli_module._emit_verify_checks  # noqa: SLF001  Wrap rendering to deliver signal.

    def _emit_and_signal(checks: object) -> None:
        real_emit(checks)  # type: ignore[arg-type]
        assert receipt_path.is_file()
        os.kill(os.getpid(), sig)

    monkeypatch.setattr(cli_module, "_emit_verify_checks", _emit_and_signal)

    res = CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"}).invoke(
        cli_module.app,
        ["verify", "--part", "1/1", "--receipt", str(receipt_path)],
        prog_name="smolquint",
    )
    assert res.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert f"Error: Verification interrupted by {sig.name}." in res.stderr
    assert not receipt_path.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
async def test_verify_join_signal_exits_3_on_both_backends(
    tmp_path: Path,
    sig: signal.Signals,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`verify join` inside `run_command_async` turns SIGINT/SIGTERM/SIGHUP into exit 3."""
    project = _make_verify_project(tmp_path / f"join-sig-{sig.name}", with_mutant=False)
    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    receipt_path = tmp_path / f"join-sig-{sig.name}.json"

    def _start_handler(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return FakeAsyncManagedProcess(owned_ports={port})
        out = Path(next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out=")))
        obs = [
            a.removeprefix("--observation=")
            for a in request.argv
            if a.startswith("--observation=")
        ]
        if obs:
            out.write_text(
                json.dumps({"stage": "verifying", "status": "observed", "reached": obs}),
                encoding="utf-8",
            )
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=0, stdout="", stderr="")
            )
        inv = next(
            a.removeprefix("--invariant=") for a in request.argv if a.startswith("--invariant=")
        )
        if inv == "canary_moves":
            out.write_text(
                json.dumps(
                    {
                        "stage": "verifying",
                        "status": "violation",
                        "message": "found a counterexample",
                        "trace": NON_EMPTY_TRACE,
                    }
                ),
                encoding="utf-8",
            )
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=1, stdout="", stderr="")
            )
        out.write_text(json.dumps({"stage": "verifying", "status": "ok"}), encoding="utf-8")
        return FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr="")
        )

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-join-{sig.name}",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_start_handler),
        pins=pins,
        port_allocator=FakePortAllocator(start=47_300),
    )
    rep = await run_verify(
        project,
        runtime,
        part=VerifyPart(index=1, total=1),
        receipt_path=receipt_path,
    )
    assert rep.exit_code == VERIFY_EXIT_OK
    assert load_verify_receipt(receipt_path).outcome is VerifyOutcome.HELD

    async def _join_and_signal(ctx: CommandContext) -> None:
        await run_verify_join(project, [receipt_path], pins=pins)
        os.kill(os.getpid(), sig)
        await ctx.settle_signals()

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(_join_and_signal, command_label="Verification")

    assert exc_info.value.sig is sig
    assert str(exc_info.value) == f"Verification interrupted by {sig.name}."
    with pytest.raises(typer.Exit) as exit_info:
        cli_module.handle_command_cancelled(
            exc_info.value,
            cancel_exit_code=VERIFY_EXIT_TOOL_ERROR,
        )
    assert exit_info.value.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert capsys.readouterr().err == f"Error: Verification interrupted by {sig.name}.\n"


# ------ 4. Transitional verify cache `to_thread` limiter & non-abandon -------


@dataclass
class _VerifyDownloadState:
    started: bool = False
    finished: bool = False
    borrowed_tokens: int = 0


class _BlockingVerifyDownloader:
    """Fake downloader blocking on a pipe so verify cache offload can be observed on cancel."""

    def __init__(
        self,
        *,
        pins: PinSet,
        payloads: dict[str, bytes],
        runner: FakeAsyncProcessRunner,
        pipes: tuple[int, int],
    ) -> None:
        self._quint_url = pins.quint_for(Platform.LINUX_X86_64).url
        self._payloads = payloads
        self._runner = runner
        self._started_w, self._release_r = pipes
        self.state = _VerifyDownloadState()

    def is_started(self) -> bool:
        return self.state.started

    def is_finished(self) -> bool:
        return self.state.finished

    def borrowed_tokens(self) -> int:
        return self.state.borrowed_tokens

    def download(self, url: str, destination: Path) -> None:
        if url == self._quint_url:
            self.state.started = True
            self.state.borrowed_tokens = self._runner.thread_limiter().borrowed_tokens
            os.write(self._started_w, b"1")
            ready, _, _ = select.select([self._release_r], [], [], 5.0)
            if not ready:
                msg = "Timed out waiting to release verify cache downloader"
                raise DownloadError(msg)
            os.read(self._release_r, 1)
            destination.write_bytes(self._payloads[url])
            self.state.finished = True
            return
        destination.write_bytes(self._payloads[url])


def _setup_blocking_verify_runtime(
    tmp_path: Path,
) -> tuple[
    Path,
    Runtime,
    _BlockingVerifyDownloader,
    FakeAsyncProcessRunner,
    tuple[int, int, int, int],
]:
    project = _make_verify_project(tmp_path / "cache-offload-proj", with_mutant=False)
    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    started_r, started_w = os.pipe()
    release_r, release_w = os.pipe()
    runner = FakeAsyncProcessRunner(thread_limiter_tokens=1)
    downloader = _BlockingVerifyDownloader(
        pins=pins,
        payloads=payloads,
        runner=runner,
        pipes=(started_w, release_r),
    )
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "cache-offload",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=runner,
        pins=pins,
        port_allocator=FakePortAllocator(start=47_400),
    )
    return project, runtime, downloader, runner, (started_r, started_w, release_r, release_w)


@pytest.mark.anyio
async def test_verify_cache_offload_uses_runner_limiter_and_never_abandons_worker_on_cancel(
    tmp_path: Path,
) -> None:
    """`run_verify` offloads toolchain prep via `to_thread` with limiter, never abandoned."""
    project, runtime, downloader, runner, pipes = _setup_blocking_verify_runtime(tmp_path)
    started_r, _started_w, _release_r, release_w = pipes
    body_done = anyio.Event()
    caught: list[CommandCancelledError] = []
    pipe_limiter = anyio.CapacityLimiter(1)

    async def _run_verify_task() -> None:
        try:
            await cli_module.run_command_async(
                lambda ctx: run_verify(project, runtime, command_ctx=ctx),
                command_label="Verification",
            )
        except CommandCancelledError as exc:
            caught.append(exc)
        finally:
            body_done.set()

    worker_released = False
    try:
        async with anyio.create_task_group() as tg:
            try:
                async with runner.thread_limiter():
                    tg.start_soon(_run_verify_task)
                    await anyio.sleep(0.05)
                    assert not downloader.is_started()

                await anyio.to_thread.run_sync(_wait_fd_byte, started_r, limiter=pipe_limiter)
                assert downloader.is_started()
                assert downloader.borrowed_tokens() == 1

                os.kill(os.getpid(), signal.SIGTERM)
                await anyio.sleep(0.08)
                assert not downloader.is_finished()
                assert not body_done.is_set()

                os.write(release_w, b"1")
                worker_released = True
                await body_done.wait()
            finally:
                if not worker_released:
                    with contextlib.suppress(OSError):
                        os.write(release_w, b"1")
    finally:
        _close_fds(pipes)

    assert downloader.is_finished()
    assert len(caught) == 1
    assert caught[0].sig is signal.SIGTERM
    assert str(caught[0]) == "Verification interrupted by SIGTERM."
    assert runner.started_calls == []


# ------ 5. Direct verify_instance / verify_canary / verify_witness async -----


@pytest.mark.anyio
async def test_verify_instance_canary_witness_run_async_on_both_backends(tmp_path: Path) -> None:
    """Direct `verify_instance`, `verify_canary`, and `verify_witness` run async on any backend."""
    project = _make_verify_project(tmp_path / "direct-async", with_mutant=False)
    inst = VerifyInstanceConfig(
        name="alpha",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=5,
        invariants=("non_negative",),
        canary="canary_moves",
        witnesses=("reached_three",),
        timeout_seconds=10.0,
    )
    qh = tmp_path / "qh"
    qh.mkdir()
    toolchain = VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=qh,
        java_bin_dir=tmp_path / "jre-bin",
        apalache_mc=tmp_path / "apalache-mc",
        apalache_version="0.62.4",
    )

    def _start(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return FakeAsyncManagedProcess(owned_ports={port})
        out = Path(next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out=")))
        obs = [
            a.removeprefix("--observation=")
            for a in request.argv
            if a.startswith("--observation=")
        ]
        if obs:
            out.write_text(
                json.dumps({"stage": "verifying", "status": "observed", "reached": obs}),
                encoding="utf-8",
            )
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=0, stdout="", stderr="")
            )
        inv = next(
            a.removeprefix("--invariant=") for a in request.argv if a.startswith("--invariant=")
        )
        if inv == "canary_moves":
            out.write_text(
                json.dumps(
                    {
                        "stage": "verifying",
                        "status": "violation",
                        "message": "found a counterexample",
                        "trace": NON_EMPTY_TRACE,
                    }
                ),
                encoding="utf-8",
            )
            return FakeAsyncManagedProcess(
                exit_result=ProcessResult(returncode=1, stdout="", stderr="")
            )
        out.write_text(json.dumps({"stage": "verifying", "status": "ok"}), encoding="utf-8")
        return FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr="")
        )

    runner = FakeAsyncProcessRunner(start_handler=_start)
    ports = FakePortAllocator(start=47_500)

    inst_res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=ports,
    )
    canary_res = await verify_canary(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=runner,
        port_allocator=ports,
    )
    witness_res = await verify_witness(
        toolchain=toolchain,
        project_root=project,
        target=verify_module.WitnessTarget(instance=inst, witness="reached_three"),
        runner=runner,
        port_allocator=ports,
    )
    assert inst_res.outcome is VerifyOutcome.HELD
    assert canary_res.outcome is VerifyOutcome.HELD
    assert witness_res.outcome is VerifyOutcome.HELD


@pytest.mark.anyio
async def test_periodic_port_recheck_probe_error_unwraps_to_per_check_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ToolExecutionError` from periodic port recheck unwraps cleanly into TOOL_ERROR."""
    project = _make_verify_project(tmp_path / "recheck-probe-err", with_mutant=False)
    inst = VerifyInstanceConfig(
        name="probe_boom",
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=2,
        invariants=("non_negative",),
        canary="canary_moves",
        timeout_seconds=10.0,
    )
    qh = tmp_path / "qh"
    qh.mkdir()
    toolchain = VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=qh,
        java_bin_dir=tmp_path / "jre-bin",
        apalache_mc=tmp_path / "apalache-mc",
        apalache_version="0.62.4",
    )
    monkeypatch.setattr(verify_module, "_OWNERSHIP_RECHECK_INTERVAL_SECONDS", 0.01)

    class _FailOnSecondProbeServer(FakeAsyncManagedProcess):
        def __init__(self, port: int) -> None:
            super().__init__(owned_ports={port})
            self._probes = 0

        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            del port, timeout_seconds
            self._probes += 1
            if self._probes == 1:
                return True
            msg = "lsof failed during periodic recheck"
            raise ToolExecutionError(msg)

    def _start(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return _FailOnSecondProbeServer(port)
        return FakeAsyncManagedProcess()

    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=FakeAsyncProcessRunner(start_handler=_start),
        port_allocator=FakePortAllocator(start=47_600),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail is not None
    assert "lsof failed during periodic recheck" in res.detail


@pytest.mark.anyio
async def test_signal_during_build_verify_receipt_cancels_before_write_on_both_backends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signal arriving during `build_verify_receipt` cancels via `settle_signals` before write."""
    import smolquint.workflows as workflows_module  # noqa: PLC0415  Wrap build_verify_receipt.

    project = _make_verify_project(tmp_path / "pre-write-settle", with_mutant=False)
    receipt_path = tmp_path / "pre-write-settle.json"
    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")

    def _start(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return FakeAsyncManagedProcess(owned_ports={port})
        out = Path(next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out=")))
        out.write_text(json.dumps({"stage": "verifying", "status": "ok"}), encoding="utf-8")
        return FakeAsyncManagedProcess(
            exit_result=ProcessResult(returncode=0, stdout="", stderr="")
        )

    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "pre-write-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_start),
        pins=pins,
        port_allocator=FakePortAllocator(start=47_700),
    )

    write_called = [False]

    def _build_and_signal(**kwargs: object) -> object:
        res = build_verify_receipt(**kwargs)  # type: ignore[arg-type]
        os.kill(os.getpid(), signal.SIGTERM)
        return res

    def _spy_write(path: Path, receipt: object) -> Path:
        del receipt
        write_called[0] = True
        return path

    monkeypatch.setattr(workflows_module, "build_verify_receipt", _build_and_signal)
    monkeypatch.setattr(workflows_module, "write_verify_receipt", _spy_write)

    with pytest.raises(CommandCancelledError) as exc_info:
        await cli_module.run_command_async(
            lambda ctx: run_verify(
                project,
                runtime,
                part=VerifyPart(index=1, total=3),
                receipt_path=receipt_path,
                command_ctx=ctx,
            ),
            command_label="Verification",
        )

    assert exc_info.value.sig is signal.SIGTERM
    assert write_called[0] is False
    assert not receipt_path.exists()


def test_decision_0030_exists_and_is_indexed() -> None:
    """Decision record 0030 exists and is indexed in docs/decisions/README.md."""
    repo_root = Path(__file__).resolve().parent.parent
    decision = repo_root / "docs" / "decisions" / "0030-verify-on-anyio.md"
    index = repo_root / "docs" / "decisions" / "README.md"
    assert decision.is_file()
    assert "0030-verify-on-anyio.md" in index.read_text(encoding="utf-8")
