# Copyright 2026 Steven Cutting
"""Dual-backend AnyIO tests for async `verify`, supervision, mutants, split receipts, and join."""

import contextlib
import errno
import functools
import gzip
import hashlib
import io
import json
import os
import select
import shlex
import signal
import sys
import tarfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path

import anyio
import anyio.abc
import pytest
import typer
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
import smolquint.mutants as mutants_module
import smolquint.verify as verify_module
from smolquint.async_process import AsyncManagedProcess, AsyncProcessRunner, owns_tcp_port
from smolquint.command import CommandCancelledError, CommandContext
from smolquint.config import CONFIG_FILENAME, VerifyInstanceConfig, load_config
from smolquint.errors import DownloadError, PatchApplyError, ToolExecutionError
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


@functools.cache
def _static_archive_blobs() -> tuple[bytes, bytes, bytes]:
    """Build deterministic evaluator and JRE `.tar.gz` archives once per test process."""
    eval_tar = _build_deterministic_archive({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    jre_linux = _build_deterministic_archive(
        {"jdk-21.0.13.1+2-jre/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)}
    )
    jre_darwin = _build_deterministic_archive(
        {"jdk-21.0.13.1+2-jre/Contents/Home/bin/java": (b"#!/bin/sh\nexit 0\n", 0o755)}
    )
    return eval_tar, jre_linux, jre_darwin


def _make_pins(
    *,
    quint_bytes: bytes,
    apalache_script: bytes = b"#!/bin/sh\nexit 0\n",
) -> tuple[PinSet, dict[str, bytes]]:
    eval_tar, jre_linux, jre_darwin = _static_archive_blobs()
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
    """Fake POSIX sh `quint` that blocks with a SIGTERM-ignoring grandchild on `block_kind`."""
    ready_q = shlex.quote(str(ready_file))
    tmp_q = shlex.quote(str(ready_file.with_suffix(".tmp")))
    kind_q = shlex.quote(block_kind)
    return (
        "#!/bin/sh\n"
        'obs=""\n'
        'inv=""\n'
        'last=""\n'
        'for arg in "$@"; do\n'
        '  last="$arg"\n'
        '  case "$arg" in\n'
        "    --observation=*) obs=1 ;;\n"
        "    --invariant=*) inv=${arg#--invariant=} ;;\n"
        "  esac\n"
        "done\n"
        'case "$last" in\n'
        "  *smolquint-mutant-*) kind=mutant ;;\n"
        "  *)\n"
        '    if [ -n "$obs" ]; then\n'
        "      kind=witness\n"
        '    elif [ "$inv" = "canary_moves" ]; then\n'
        "      kind=canary\n"
        "    else\n"
        "      kind=instance\n"
        "    fi\n"
        "    ;;\n"
        "esac\n"
        f'if [ "$kind" != {kind_q} ]; then\n'
        "  exit 99\n"
        "fi\n"
        "trap '' TERM\n"
        "sleep 60 </dev/null >/dev/null 2>&1 &\n"
        "child_pid=$!\n"
        f'printf "%s\\n%s\\n%s\\n" "$$" "$child_pid" "$last" > {tmp_q} && mv {tmp_q} {ready_q}\n'
        "exec sleep 60\n"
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
            await anyio.sleep(0.005)
    msg = f"timed out waiting for {path}"
    raise AssertionError(msg)


async def _assert_pid_gone(pid: int, *, timeout_seconds: float = 5.0) -> None:
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await anyio.sleep(0.005)
    msg = f"process {pid} still alive after {timeout_seconds}s"
    raise AssertionError(msg)


async def _assert_group_gone(pgid: int, *, timeout_seconds: float = 5.0) -> None:
    with anyio.move_on_after(timeout_seconds):
        while True:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return
            await anyio.sleep(0.005)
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
    "check_case",
    [
        ("instance", "instance:alpha", None),
        ("canary", "canary:alpha:canary_moves", 2),
        ("witness", "witness:alpha:reached_three", 3),
        ("mutant", "mutant:alpha:mut_a", 4),
    ],
    ids=["instance", "canary", "witness", "mutant"],
)
async def test_real_signal_cancels_verify_check_kills_both_groups_and_restores_mutant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
    check_case: tuple[str, str, int | None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real SIGINT/SIGTERM/SIGHUP kills Apalache+Quint groups, cleans mutant copy, and exits 3."""
    block_kind, expected_check_id, part_index = check_case
    monkeypatch.setattr(verify_module, "_SERVER_POLL_INTERVAL_SECONDS", 0.005)
    project = _make_verify_project(tmp_path / f"proj-{sig.name}-{block_kind}", with_mutant=True)
    server_pid_file = tmp_path / f"srv-{sig.name}-{block_kind}.pid"
    quint_ready_file = tmp_path / f"quint-{sig.name}-{block_kind}.pids"
    receipt_path = None if part_index is None else tmp_path / f"rec-{sig.name}-{block_kind}.json"
    selected_part = None if part_index is None else VerifyPart(index=part_index, total=4)

    pins, payloads = _make_pins(
        quint_bytes=_hanging_quint_for_kind(ready_file=quint_ready_file, block_kind=block_kind),
        apalache_script=_stubborn_apalache_script(server_pid_file),
    )
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / f"cache-{sig.name}-{block_kind}",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.02),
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
                    lambda ctx: run_verify(
                        project,
                        runtime,
                        part=selected_part,
                        receipt_path=receipt_path,
                        command_ctx=ctx,
                    ),
                    command_label="Verification",
                )
            except CommandCancelledError as exc:
                caught = exc
            finally:
                body_done.set()

        await _assert_verify_groups_killed(
            server_pid_file=server_pid_file,
            quint_ready_file=quint_ready_file,
            project=project,
            is_mutant=block_kind == "mutant",
        )
        if receipt_path is not None:
            assert not receipt_path.exists()
        _assert_cancelled_check_exit(
            caught, sig=sig, expected_check_id=expected_check_id, capsys=capsys
        )
    finally:
        _kill_recorded_pids(server_pid_file)
        _kill_recorded_pids(quint_ready_file)


def _read_verify_pids(
    server_pid_file: Path,
    quint_ready_file: Path,
) -> tuple[int, int, int, Path]:
    """Read server PID, Quint PID, grandchild PID, and spec argument synchronously."""
    srv_pid = int(server_pid_file.read_text(encoding="utf-8").strip())
    quint_lines = quint_ready_file.read_text(encoding="utf-8").splitlines()
    return srv_pid, int(quint_lines[0]), int(quint_lines[1]), Path(quint_lines[2])


async def _assert_verify_groups_killed(
    *,
    server_pid_file: Path,
    quint_ready_file: Path,
    project: Path,
    is_mutant: bool,
) -> None:
    """Assert server, Quint, and grandchild groups are gone and mutant temp copy is cleaned."""
    srv_pid, quint_pid, grandchild_pid, spec_arg = _read_verify_pids(
        server_pid_file, quint_ready_file
    )
    for pid in (srv_pid, quint_pid, grandchild_pid):
        await _assert_pid_gone(pid)
    await _assert_group_gone(srv_pid)
    await _assert_group_gone(quint_pid)
    if is_mutant:
        _assert_mutant_restored(spec_arg, project)


def _assert_cancelled_check_exit(
    caught: CommandCancelledError | None,
    *,
    sig: signal.Signals,
    expected_check_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Assert `CommandCancelledError` carries exact signal/check_id and exits 3 via boundary."""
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling `verify_mutant` mid-check kills server+quint and removes temp spec copy."""
    monkeypatch.setattr(verify_module, "_SERVER_POLL_INTERVAL_SECONDS", 0.005)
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
    runner = AsyncProcessRunner(terminate_grace_seconds=0.02)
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
    sig_short = sig.name.removeprefix("SIG")
    fake_quint = (
        "#!/bin/sh\n"
        'out=""\n'
        'obs=""\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        "    --out=*) out=${arg#--out=} ;;\n"
        "    --observation=*) obs=${arg#--observation=} ;;\n"
        "  esac\n"
        "done\n"
        'if [ -n "$obs" ]; then\n'
        '  printf \'{"stage":"verifying","status":"observed","reached":["%s"]}\\n\' "$obs" '
        '> "$out"\n'
        f'  kill -s {sig_short} "$PPID"\n'
        "  exit 0\n"
        "fi\n"
        'printf \'{"stage":"verifying","status":"ok"}\\n\' > "$out"\n'
        "exit 0\n"
    ).encode()
    apalache_script = _stubborn_apalache_script(server_pid_file)
    pins, payloads = _make_pins(quint_bytes=fake_quint, apalache_script=apalache_script)

    driver = "\n".join(
        [
            "import os, pathlib",
            "import smolquint.cli as cli_module",
            "import smolquint.verify as verify_module",
            "from smolquint.async_process import AsyncProcessRunner",
            "from smolquint.fakes import FakeDownloader, FakeProcessRunner",
            "from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform",
            "from smolquint.process import LoopbackPortAllocator",
            "from smolquint.workflows import Runtime",
            "verify_module._SERVER_POLL_INTERVAL_SECONDS = 0.005",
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
            "    async_process_runner=AsyncProcessRunner(terminate_grace_seconds=0.02),",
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

    async def _emit_and_signal(checks: object, *, ctx: CommandContext) -> None:
        await real_emit(checks, ctx=ctx)  # type: ignore[arg-type]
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
                    await anyio.sleep(0.015)
                    assert not downloader.is_started()

                await anyio.to_thread.run_sync(_wait_fd_byte, started_r, limiter=pipe_limiter)
                assert downloader.is_started()
                assert downloader.borrowed_tokens() == 1

                os.kill(os.getpid(), signal.SIGTERM)
                await anyio.sleep(0.02)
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


# ------ 6. REVIEW 06 regression tests (items 1-7, both backends) -------------


def _make_sample_toolchain(tmp_path: Path) -> VerifyToolchain:
    qh = tmp_path / "qh"
    qh.mkdir(exist_ok=True)
    return VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=qh,
        java_bin_dir=tmp_path / "jre-bin",
        apalache_mc=tmp_path / "apalache-mc",
        apalache_version="0.62.4",
    )


def _make_sample_instance(
    *,
    name: str = "alpha",
    timeout_seconds: float = 10.0,
) -> VerifyInstanceConfig:
    return VerifyInstanceConfig(
        name=name,
        spec=Path("specs/counter.qnt"),
        main="counter",
        init="init",
        step="step",
        max_steps=5,
        invariants=("non_negative", "bounded_ok"),
        canary="canary_moves",
        witnesses=("reached_three",),
        timeout_seconds=timeout_seconds,
    )


def _passing_start_handler(request: ProcessRequest) -> FakeAsyncManagedProcess:
    """Fake start handler returning healthy server and passing instance/canary/witness/mutant."""
    if len(request.argv) > 1 and request.argv[1] == "server":
        port = int(
            next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
        )
        return FakeAsyncManagedProcess(owned_ports={port})
    out = Path(next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out=")))
    obs = [
        a.removeprefix("--observation=") for a in request.argv if a.startswith("--observation=")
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
    if inv == "canary_moves" or "smolquint-mutant-" in request.argv[-1]:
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
    return FakeAsyncManagedProcess(exit_result=ProcessResult(returncode=0, stdout="", stderr=""))


@pytest.mark.anyio
async def test_review06_1_in_flight_port_loss_not_overridden_when_quint_exits_and_port_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight periodic probe observing port loss wins even if Quint exits and port recovers."""
    project = _make_verify_project(tmp_path / "r06-1", with_mutant=False)
    receipt_path = tmp_path / "r06-1-part1.json"
    monkeypatch.setattr(verify_module, "_OWNERSHIP_RECHECK_INTERVAL_SECONDS", 0.005)
    monkeypatch.setattr(verify_module, "_SERVER_POLL_INTERVAL_SECONDS", 0.005)

    probe_started = anyio.Event()
    quint_exited = anyio.Event()
    probe_calls = 0

    class _SlowLossThenRecoverServer(FakeAsyncManagedProcess):
        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            nonlocal probe_calls
            del port, timeout_seconds
            probe_calls += 1
            if probe_calls == 1:
                return True
            if probe_calls == EXPECTED_TWO_PIDS:
                probe_started.set()
                await quint_exited.wait()
                await anyio.sleep(0.03)
                return False
            return True

    async def _quint_wait_handler(_proc: FakeAsyncManagedProcess) -> ProcessResult:
        await probe_started.wait()
        quint_exited.set()
        return ProcessResult(returncode=0, stdout="", stderr="")

    def _start(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return _SlowLossThenRecoverServer(owned_ports={port})
        out = Path(next(a.removeprefix("--out=") for a in request.argv if a.startswith("--out=")))
        out.write_text(json.dumps({"stage": "verifying", "status": "ok"}), encoding="utf-8")
        return FakeAsyncManagedProcess(wait_handler=_quint_wait_handler)

    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "r06-1-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_start),
        pins=pins,
        port_allocator=FakePortAllocator(start=48_000),
    )

    report = await run_verify(
        project,
        runtime,
        part=VerifyPart(index=1, total=3),
        receipt_path=receipt_path,
    )
    assert report.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert len(report.checks) == 1
    assert report.checks[0].outcome is VerifyOutcome.TOOL_ERROR
    assert report.checks[0].detail is not None
    assert "lost ownership of port" in report.checks[0].detail
    assert probe_calls == EXPECTED_TWO_PIDS
    receipt = load_verify_receipt(receipt_path)
    assert receipt.outcome is VerifyOutcome.TOOL_ERROR


class _ControllableDeadlineAnyio:
    """Test proxy for `verify_module.anyio` arming supervision's deadline after a handshake."""

    def __init__(self, *, capture_min_delay: float) -> None:
        self._capture_min_delay = capture_min_delay
        self._captured_scopes: list[anyio.CancelScope] = []
        self.supervision_scope_entered = anyio.Event()

    def current_time(self) -> float:
        return anyio.current_time()

    async def sleep(self, delay: float) -> None:
        await anyio.sleep(delay)

    @contextlib.asynccontextmanager
    async def create_task_group(self) -> AsyncIterator[anyio.abc.TaskGroup]:
        async with anyio.create_task_group() as tg:
            yield tg

    @contextlib.contextmanager
    def move_on_after(self, delay: float) -> Iterator[anyio.CancelScope]:
        with anyio.move_on_after(delay) as scope:
            if delay >= self._capture_min_delay:
                self._captured_scopes.append(scope)
                if len(self._captured_scopes) >= EXPECTED_TWO_PIDS:
                    self.supervision_scope_entered.set()
            yield scope

    def cancel_supervision_deadline(self) -> None:
        """Fire supervision's check-deadline CancelScope on demand after probe readiness."""
        self._captured_scopes[1].cancel()


class _HandshakeLsofRunner:
    """AsyncProcessRunner wrapper that waits for `started_file` before entering real teardown."""

    def __init__(
        self,
        *,
        started_file: Path,
        probe_started: anyio.Event,
        terminate_grace_seconds: float = 0.08,
    ) -> None:
        self._real_runner = AsyncProcessRunner(terminate_grace_seconds=terminate_grace_seconds)
        self._started_file = started_file
        self._probe_started = probe_started

    def thread_limiter(self) -> anyio.CapacityLimiter:
        return self._real_runner.thread_limiter()

    def start(self, request: ProcessRequest) -> AbstractAsyncContextManager[AsyncManagedProcess]:
        return self._real_runner.start(request)

    async def run(self, request: ProcessRequest) -> ProcessResult:
        async with self._real_runner.start(request) as proc:
            await _wait_for_file(self._started_file, timeout_seconds=10.0)
            self._probe_started.set()
            result = await proc.terminate()
            return ProcessResult(
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                timed_out=True,
            )


async def _assert_healthy_probe_past_deadline_reports_timeout(
    *,
    project: Path,
    toolchain: VerifyToolchain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify an in-flight probe returning True past check deadline reports quint timeout."""
    proxy = _ControllableDeadlineAnyio(capture_min_delay=5.0)
    monkeypatch.setattr(verify_module, "anyio", proxy)
    clock_offset = 0.0
    monkeypatch.setattr(
        verify_module,
        "_current_time",
        lambda: anyio.current_time() + clock_offset,
    )

    probe_started = anyio.Event()
    deadline_fired = anyio.Event()
    healthy_probe_calls = 0
    healthy_probe_completed = False

    class _SlowHealthyRecheckServer(FakeAsyncManagedProcess):
        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            nonlocal healthy_probe_calls, healthy_probe_completed
            del port, timeout_seconds
            healthy_probe_calls += 1
            if healthy_probe_calls == 1:
                return True
            probe_started.set()
            await deadline_fired.wait()
            healthy_probe_completed = True
            return True

    def _start_healthy_case(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return _SlowHealthyRecheckServer(owned_ports={port})
        return FakeAsyncManagedProcess()

    async def _fire_deadline_once_probe_starts() -> None:
        nonlocal clock_offset
        await probe_started.wait()
        await proxy.supervision_scope_entered.wait()
        clock_offset = 20.0
        proxy.cancel_supervision_deadline()
        deadline_fired.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_fire_deadline_once_probe_starts)
        res_timeout = await verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=_make_sample_instance(name="healthy_past_deadline", timeout_seconds=10.0),
            runner=FakeAsyncProcessRunner(start_handler=_start_healthy_case),
            port_allocator=FakePortAllocator(start=48_110),
        )
    assert deadline_fired.is_set()
    assert healthy_probe_completed is True
    assert res_timeout.outcome is VerifyOutcome.TOOL_ERROR
    assert res_timeout.detail == "tool error: quint verify timed out after 10s"


@pytest.mark.anyio
async def test_review06_2_deadline_during_probe_teardown_grace_still_reports_port_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check deadline armed after probe startup during real teardown grace honours probe result."""
    project = _make_verify_project(tmp_path / "r06-2", with_mutant=False)
    monkeypatch.setattr(verify_module, "_OWNERSHIP_RECHECK_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(verify_module, "_SERVER_POLL_INTERVAL_SECONDS", 0.005)

    probe_started_file = tmp_path / "probe-started.pid"
    started_q = shlex.quote(str(probe_started_file))
    started_tmp_q = shlex.quote(str(probe_started_file.with_suffix(".tmp")))

    # Real SIGTERM-ignoring POSIX sh lsof script: publishes its PID atomically once trap is armed;
    # the test fires the check deadline only after this readiness marker appears.
    lsof_script = tmp_path / "fake-lsof-grace"
    lsof_script.write_text(
        "#!/bin/sh\n"
        "trap '' TERM\n"
        f'printf "%s\\n" "$$" > {started_tmp_q} && mv {started_tmp_q} {started_q}\n'
        "exec sleep 60\n",
        encoding="utf-8",
    )
    lsof_script.chmod(0o755)

    proxy = _ControllableDeadlineAnyio(capture_min_delay=5.0)
    monkeypatch.setattr(verify_module, "anyio", proxy)
    probe_started = anyio.Event()
    deadline_fired = anyio.Event()
    lsof_runner = _HandshakeLsofRunner(
        started_file=probe_started_file,
        probe_started=probe_started,
    )

    toolchain = _make_sample_toolchain(tmp_path)
    probe_calls = 0

    class _RealLsofOnRecheckServer(FakeAsyncManagedProcess):
        async def owns_tcp_port(self, port: int, *, timeout_seconds: float | None = None) -> bool:
            nonlocal probe_calls
            probe_calls += 1
            if probe_calls == 1:
                return True
            return await owns_tcp_port(
                os.getpid(),
                port,
                timeout_seconds=timeout_seconds,
                proc_root=tmp_path / "no-proc",
                runner=lsof_runner,
                lsof_bin=str(lsof_script),
            )

    def _start_lsof_case(request: ProcessRequest) -> FakeAsyncManagedProcess:
        if len(request.argv) > 1 and request.argv[1] == "server":
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return _RealLsofOnRecheckServer(owned_ports={port})
        return FakeAsyncManagedProcess()

    async def _arm_deadline_during_teardown_grace() -> None:
        await probe_started.wait()
        await proxy.supervision_scope_entered.wait()
        await anyio.sleep(0)  # noqa: ASYNC115  Let proc.terminate() enter its shielded grace.
        proxy.cancel_supervision_deadline()
        deadline_fired.set()

    inst = _make_sample_instance(name="grace_check", timeout_seconds=10.0)
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_arm_deadline_during_teardown_grace)
            res = await verify_instance(
                toolchain=toolchain,
                project_root=project,
                instance=inst,
                runner=FakeAsyncProcessRunner(start_handler=_start_lsof_case),
                port_allocator=FakePortAllocator(start=48_100),
            )
        assert probe_started_file.is_file()
        assert deadline_fired.is_set()
        await _assert_pid_gone(int(probe_started_file.read_text(encoding="utf-8").strip()))
        assert res.outcome is VerifyOutcome.TOOL_ERROR
        assert res.detail is not None
        assert "Apalache server lost ownership of port 48100 during verification" in res.detail
    finally:
        _kill_recorded_pids(probe_started_file)

    await _assert_healthy_probe_past_deadline_reports_timeout(
        project=project,
        toolchain=toolchain,
        monkeypatch=monkeypatch,
    )


def _runner_raising_on_wait(
    *,
    exc: BaseException,
    fail_on_server: bool,
) -> FakeAsyncProcessRunner:
    """Build a fake async runner whose server or Quint `wait()` raises `exc`."""

    async def _raise(_proc: FakeAsyncManagedProcess) -> ProcessResult:
        raise exc

    def _start(request: ProcessRequest) -> FakeAsyncManagedProcess:
        is_server = len(request.argv) > 1 and request.argv[1] == "server"
        if is_server:
            if fail_on_server:
                return FakeAsyncManagedProcess(wait_handler=_raise)
            port = int(
                next(a.removeprefix("--port=") for a in request.argv if a.startswith("--port="))
            )
            return FakeAsyncManagedProcess(owned_ports={port})
        return FakeAsyncManagedProcess(wait_handler=None if fail_on_server else _raise)

    return FakeAsyncProcessRunner(start_handler=_start)


@pytest.mark.anyio
async def test_review06_3_task_group_runner_errors_unwrap_to_per_check_tool_error_and_raw_errors(
    tmp_path: Path,
) -> None:
    """Single-exception groups from readiness/supervision task groups unwrap cleanly."""
    project = _make_verify_project(tmp_path / "r06-3", with_mutant=False)
    toolchain = _make_sample_toolchain(tmp_path)
    inst = _make_sample_instance(name="unwrap_case", timeout_seconds=5.0)

    res_readiness = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=inst,
        runner=_runner_raising_on_wait(
            exc=ToolExecutionError("server wait failed during readiness"),
            fail_on_server=True,
        ),
        port_allocator=FakePortAllocator(start=48_200),
    )
    assert res_readiness.outcome is VerifyOutcome.TOOL_ERROR
    assert res_readiness.detail == "tool error: server wait failed during readiness"

    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    receipt_path = tmp_path / "r06-3-receipt.json"
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "r06-3-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=_runner_raising_on_wait(
            exc=ToolExecutionError("quint wait failed during supervision"),
            fail_on_server=False,
        ),
        pins=pins,
        port_allocator=FakePortAllocator(start=48_210),
    )
    report = await run_verify(
        project,
        runtime,
        part=VerifyPart(index=1, total=3),
        receipt_path=receipt_path,
    )
    assert report.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert report.checks[0].outcome is VerifyOutcome.TOOL_ERROR
    assert report.checks[0].detail == "tool error: quint wait failed during supervision"
    assert load_verify_receipt(receipt_path).outcome is VerifyOutcome.TOOL_ERROR

    with pytest.raises(DownloadError, match="unwrapped smolquint error"):
        await verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=inst,
            runner=_runner_raising_on_wait(
                exc=DownloadError("unwrapped smolquint error"),
                fail_on_server=True,
            ),
            port_allocator=FakePortAllocator(start=48_220),
        )

    with pytest.raises(OSError, match="unwrapped os error"):
        await verify_instance(
            toolchain=toolchain,
            project_root=project,
            instance=inst,
            runner=_runner_raising_on_wait(
                exc=OSError("unwrapped os error"),
                fail_on_server=False,
            ),
            port_allocator=FakePortAllocator(start=48_230),
        )

    multi = ExceptionGroup("two", [ToolExecutionError("a"), OSError("b")])
    with pytest.raises(ExceptionGroup) as multi_exc:
        verify_module._reraise_unwrapped_group(multi)  # noqa: SLF001  Direct multi-error guard.
    assert multi_exc.value is multi


def _make_two_mutant_project(root: Path, *, bad_first_patch: bool) -> Path:
    (root / "specs").mkdir(parents=True, exist_ok=True)
    (root / "specs" / "counter.qnt").write_text(COUNTER_SPEC, encoding="utf-8")
    (root / "mutants").mkdir(parents=True, exist_ok=True)
    bad_patch = (
        "# property: bounded_ok\n"
        "--- a/specs/counter.qnt\n"
        "+++ b/specs/counter.qnt\n"
        "@@ -1,1 +1,1 @@\n"
        "-THIS LINE DOES NOT MATCH\n"
        "+replacement\n"
    )
    (root / "mutants" / "mut_a.patch").write_text(
        bad_patch if bad_first_patch else MUTANT_PATCH,
        encoding="utf-8",
    )
    (root / "mutants" / "mut_b.patch").write_text(MUTANT_PATCH, encoding="utf-8")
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
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_a"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_a.patch"\n'
        "\n"
        "[[verify.mutants]]\n"
        'name = "mut_b"\n'
        'instance = "alpha"\n'
        'patch = "mutants/mut_b.patch"\n',
        encoding="utf-8",
    )
    return root


@pytest.mark.anyio
async def test_review06_4_mutant_signal_during_failed_patch_and_classification_preserves_check_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signals during failed mutant patch apply or final classification keep mut_a's check_id."""
    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    real_applier = UnifiedDiffPatchApplier()

    class _SignalOnFirstPatchFailApplier:
        def __init__(self) -> None:
            self.calls = 0

        def apply(
            self,
            *,
            patch_text: str,
            target_root: Path,
            patch_path: Path,
            allowed_targets: frozenset[Path] | None = None,
        ) -> None:
            self.calls += 1
            if self.calls == 1:
                os.kill(os.getpid(), signal.SIGTERM)
                msg = f"deliberate patch failure for {patch_path.as_posix()}"
                raise PatchApplyError(msg)
            real_applier.apply(
                patch_text=patch_text,
                target_root=target_root,
                patch_path=patch_path,
                allowed_targets=allowed_targets,
            )

    # 4a. Two mutants (mut_a fails patch apply, mut_b follows): must report mut_a, never mut_b.
    proj_two = _make_two_mutant_project(tmp_path / "r06-4a", bad_first_patch=True)
    applier_two = _SignalOnFirstPatchFailApplier()
    rt_two = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "r06-4a-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_passing_start_handler),
        pins=pins,
        port_allocator=FakePortAllocator(start=48_300),
        patch_applier=applier_two,
    )
    with pytest.raises(CommandCancelledError) as exc_two:
        await cli_module.run_command_async(
            lambda ctx: run_verify(proj_two, rt_two, command_ctx=ctx),
            command_label="Verification",
        )
    assert exc_two.value.sig is signal.SIGTERM
    assert exc_two.value.check_id == "mutant:alpha:mut_a"
    assert applier_two.calls == 1

    # 4b. Single invalid-patch mutant alone: check_id must still be mutant:alpha:mut_a (not None).
    proj_one = _make_verify_project(tmp_path / "r06-4b", with_mutant=True)
    applier_one = _SignalOnFirstPatchFailApplier()
    rt_one = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "r06-4b-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_passing_start_handler),
        pins=pins,
        port_allocator=FakePortAllocator(start=48_310),
        patch_applier=applier_one,
    )
    with pytest.raises(CommandCancelledError) as exc_one:
        await cli_module.run_command_async(
            lambda ctx: run_verify(proj_one, rt_one, command_ctx=ctx),
            command_label="Verification",
        )
    assert exc_one.value.sig is signal.SIGTERM
    assert exc_one.value.check_id == "mutant:alpha:mut_a"

    # 4c. Signal during mut_a's final classification with mut_b following: must report mut_a.
    proj_cls = _make_two_mutant_project(tmp_path / "r06-4c", bad_first_patch=False)
    real_classify = mutants_module.classify_mutant_outcome
    classify_calls = 0

    def _classify_and_signal(*args: object, **kwargs: object) -> object:
        nonlocal classify_calls
        classify_calls += 1
        out = real_classify(*args, **kwargs)  # type: ignore[arg-type]
        if classify_calls == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return out

    monkeypatch.setattr(mutants_module, "classify_mutant_outcome", _classify_and_signal)
    rt_cls = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "r06-4c-cache",
        downloader=FakeDownloader(payloads=payloads),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(start_handler=_passing_start_handler),
        pins=pins,
        port_allocator=FakePortAllocator(start=48_320),
    )
    with pytest.raises(CommandCancelledError) as exc_cls:
        await cli_module.run_command_async(
            lambda ctx: run_verify(proj_cls, rt_cls, command_ctx=ctx),
            command_label="Verification",
        )
    assert exc_cls.value.sig is signal.SIGTERM
    assert exc_cls.value.check_id == "mutant:alpha:mut_a"
    assert classify_calls == 1


def _make_signal_on_first_held_echo(
    lines: list[str],
    *,
    on_first_held: Callable[[], object] | None = None,
) -> Callable[..., None]:
    """Build a `typer.echo` stub that records output and sends SIGTERM after the first HELD."""
    signalled = False

    def _echo(message: object = "", *, err: bool = False) -> None:
        nonlocal signalled
        del err
        text = str(message)
        lines.append(text)
        if not signalled and text.startswith("HELD "):
            signalled = True
            if on_first_held is not None:
                on_first_held()
            os.kill(os.getpid(), signal.SIGTERM)

    return _echo


@pytest.mark.anyio
async def test_review06_5_signal_after_first_held_line_stops_remaining_output_for_verify_and_join(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signal after the first HELD line stops further check lines, Wrote receipt, and summary."""
    project = _make_verify_project(tmp_path / "r06-5", with_mutant=False)
    receipt_path = tmp_path / "r06-5-part.json"
    join_receipt_path = tmp_path / "r06-5-join.json"
    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    shared_cache = tmp_path / "r06-5-cache"

    def _new_runtime(start_port: int) -> Runtime:
        return Runtime(
            platform=Platform.LINUX_X86_64,
            cache_dir=shared_cache,
            downloader=FakeDownloader(payloads=payloads),
            process_runner=FakeProcessRunner(),
            async_process_runner=FakeAsyncProcessRunner(start_handler=_passing_start_handler),
            pins=pins,
            port_allocator=FakePortAllocator(start=start_port),
        )

    pre_rep = await run_verify(
        project,
        _new_runtime(48_400),
        part=VerifyPart(index=1, total=1),
        receipt_path=join_receipt_path,
    )
    assert pre_rep.exit_code == VERIFY_EXIT_OK
    assert join_receipt_path.is_file()

    # 5a. Verify: signal right after first HELD stops remaining checks, Wrote receipt, summary.
    verify_lines: list[str] = []
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: _new_runtime(48_410))
    monkeypatch.setattr(typer, "echo", _make_signal_on_first_held_echo(verify_lines))
    receipt_state = cli_module._VerifyReceiptState()  # noqa: SLF001  Inspect boundary state.
    with pytest.raises(CommandCancelledError) as verify_exc:
        await cli_module.run_command_async(
            functools.partial(
                cli_module._verify_command_body,  # noqa: SLF001  Exercise production CLI body.
                cwd=project,
                parsed_part=VerifyPart(index=1, total=1),
                receipt=receipt_path,
                receipt_state=receipt_state,
            ),
            command_label="Verification",
        )
    assert verify_exc.value.sig is signal.SIGTERM
    assert len(verify_lines) == 1
    assert verify_lines[0].startswith("HELD ")
    assert not any("Wrote receipt" in line for line in verify_lines)
    assert not any("Verified " in line for line in verify_lines)
    cli_module._cleanup_cancelled_receipt(receipt_state.written_path)  # noqa: SLF001  Boundary call.
    assert not receipt_path.exists()

    # 5b. Verify join: signal right after first HELD stops remaining checks and summary.
    join_lines: list[str] = []
    monkeypatch.setattr(cli_module, "_build_pin_set", lambda: pins)
    monkeypatch.setattr(typer, "echo", _make_signal_on_first_held_echo(join_lines))
    with pytest.raises(CommandCancelledError) as join_exc:
        await cli_module.run_command_async(
            functools.partial(
                cli_module._verify_join_command_body,  # noqa: SLF001  Production join body.
                cwd=project,
                receipts=[join_receipt_path],
            ),
            command_label="Verification",
        )
    assert join_exc.value.sig is signal.SIGTERM
    assert len(join_lines) == 1
    assert join_lines[0].startswith("HELD ")
    assert not any("Joined " in line for line in join_lines)


def _readable_out_start_handler(request: ProcessRequest) -> FakeAsyncManagedProcess:
    """Wrap `_passing_start_handler` so `--out` stays readable even under restrictive umask."""
    proc = _passing_start_handler(request)
    for arg in request.argv:
        if arg.startswith("--out="):
            out_path = Path(arg.removeprefix("--out="))
            if out_path.exists():
                out_path.chmod(0o644)
    return proc


@pytest.mark.anyio
async def test_review06_6_cancellation_under_umask_0400_unlinks_new_receipt_without_rereading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under umask 0400 (mode 0200 receipt), cancellation unlinks it with no cleanup error."""
    project = _make_verify_project(tmp_path / "r06-6", with_mutant=False)
    pins, payloads = _make_pins(quint_bytes=b"#!/bin/sh\nexit 0\n")
    shared_cache = tmp_path / "r06-6-cache"

    def _new_runtime(start_port: int) -> Runtime:
        return Runtime(
            platform=Platform.LINUX_X86_64,
            cache_dir=shared_cache,
            downloader=FakeDownloader(payloads=payloads),
            process_runner=FakeProcessRunner(),
            async_process_runner=FakeAsyncProcessRunner(start_handler=_readable_out_start_handler),
            pins=pins,
            port_allocator=FakePortAllocator(start=start_port),
        )

    assert (await run_verify(project, _new_runtime(48_490))).exit_code == VERIFY_EXIT_OK

    # 6a. Signal delivered immediately after atomic replace inside run_verify under umask 0400.
    receipt_a = tmp_path / "r06-6a.json"
    real_replace = Path.replace
    observed_a_mode: list[int] = []

    def _replace_and_signal(self: Path, target: Path) -> Path:
        out = real_replace(self, target)
        if target == receipt_a:
            observed_a_mode.append(target.stat().st_mode & 0o777)
            os.kill(os.getpid(), signal.SIGTERM)
        return out

    monkeypatch.setattr(Path, "replace", _replace_and_signal)
    old_umask = os.umask(0o400)
    try:
        with pytest.raises(CommandCancelledError) as exc_a:
            await cli_module.run_command_async(
                lambda ctx: run_verify(
                    project,
                    _new_runtime(48_500),
                    part=VerifyPart(index=1, total=1),
                    receipt_path=receipt_a,
                    command_ctx=ctx,
                ),
                command_label="Verification",
            )
    finally:
        os.umask(old_umask)
    assert exc_a.value.sig is signal.SIGTERM
    assert observed_a_mode == [0o200]
    assert not receipt_a.exists()

    # 6b. Signal during report rendering after receipt write under umask 0400:
    #     boundary on_cancel must unlink the mode-0200 receipt with no cleanup error.
    monkeypatch.setattr(Path, "replace", real_replace)
    receipt_b = tmp_path / "r06-6b.json"
    observed_b_mode: list[int] = []
    emitted: list[str] = []

    monkeypatch.setattr(cli_module, "_build_runtime", lambda: _new_runtime(48_510))
    monkeypatch.setattr(
        typer,
        "echo",
        _make_signal_on_first_held_echo(
            emitted,
            on_first_held=lambda: observed_b_mode.append(receipt_b.stat().st_mode & 0o777),
        ),
    )
    receipt_state = cli_module._VerifyReceiptState()  # noqa: SLF001  Boundary state.
    old_umask = os.umask(0o400)
    try:
        with pytest.raises(CommandCancelledError) as exc_b:
            await cli_module.run_command_async(
                functools.partial(
                    cli_module._verify_command_body,  # noqa: SLF001  Production CLI body.
                    cwd=project,
                    parsed_part=VerifyPart(index=1, total=1),
                    receipt=receipt_b,
                    receipt_state=receipt_state,
                ),
                command_label="Verification",
            )
        with pytest.raises(typer.Exit) as exit_info:
            cli_module.handle_command_cancelled(
                exc_b.value,
                cancel_exit_code=VERIFY_EXIT_TOOL_ERROR,
                on_cancel=lambda: cli_module._cleanup_cancelled_receipt(  # noqa: SLF001
                    receipt_state.written_path
                ),
            )
    finally:
        os.umask(old_umask)
    assert observed_b_mode == [0o200]
    assert exit_info.value.exit_code == VERIFY_EXIT_TOOL_ERROR
    assert not receipt_b.exists()
    assert not any("Cleanup after interruption failed" in line for line in emitted)
    assert any("Error: Verification interrupted by SIGTERM." in line for line in emitted)


@pytest.mark.anyio
async def test_review06_7_lsof_launch_failure_message_matches_base_without_duplicate_prefix(
    tmp_path: Path,
) -> None:
    """Missing lsof probe formats exact base error without duplicating `Failed to start`."""
    project = _make_verify_project(tmp_path / "r06-7", with_mutant=False)
    missing_lsof = str(tmp_path / "missing-lsof-bin")
    port = 48_600
    expected_os_err = f"[Errno {errno.ENOENT}] {os.strerror(errno.ENOENT)}: {missing_lsof!r}"
    expected_probe_msg = (
        f"Failed to start {missing_lsof} to inspect port {port}: {expected_os_err}"
    )

    # Direct owns_tcp_port check.
    with pytest.raises(ToolExecutionError) as probe_exc:
        await owns_tcp_port(
            os.getpid(),
            port,
            timeout_seconds=1.0,
            proc_root=tmp_path / "no-proc",
            lsof_bin=missing_lsof,
        )
    assert str(probe_exc.value) == expected_probe_msg

    # End-to-end verify_instance check detail check.
    ap_script = tmp_path / "fake-ap-r06-7"
    ap_script.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
    ap_script.chmod(0o755)
    qh = tmp_path / "qh-r06-7"
    qh.mkdir()
    toolchain = VerifyToolchain(
        quint_binary=tmp_path / "quint",
        quint_home=qh,
        java_bin_dir=tmp_path,
        apalache_mc=ap_script,
        apalache_version="0.62.4",
    )
    runner = AsyncProcessRunner(
        terminate_grace_seconds=0.02,
        port_checker=functools.partial(
            owns_tcp_port,
            proc_root=tmp_path / "no-proc",
            lsof_bin=missing_lsof,
        ),
    )
    res = await verify_instance(
        toolchain=toolchain,
        project_root=project,
        instance=_make_sample_instance(name="lsof_parity", timeout_seconds=5.0),
        runner=runner,
        port_allocator=FakePortAllocator(start=port),
    )
    assert res.outcome is VerifyOutcome.TOOL_ERROR
    assert res.detail == f"tool error: {expected_probe_msg}"
    assert f"to inspect port {port}: Failed to start" not in res.detail
