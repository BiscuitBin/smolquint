# Copyright 2026 Steven Cutting
"""Shared helpers for tests that run real processes or a real `smolquint` CLI with fake tools.

Fake tools are Python scripts. `cli_request` runs the real CLI in a subprocess whose downloads are
served from memory, so signals, exit codes, and process groups are all the production ones.
"""

import gzip
import hashlib
import io
import os
import select
import sys
import tarfile
import time
from pathlib import Path

import anyio

from smolquint.fakes import FakeDownloader
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import AnyioProcessRunner, ProcessRequest
from smolquint.workflows import Runtime

# Records its PID and a helper's PID in `ready`, then blocks. Both ignore SIGTERM.
STUBBORN_GROUP = """
import os, pathlib, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
helper = subprocess.Popen(["/bin/sleep", "60"])
tmp = ready.with_suffix(".tmp")
tmp.write_text(f"{os.getpid()}\\n{helper.pid}\\n")
tmp.replace(ready)
time.sleep(60)
"""


def python_tool(body: str, **names: Path) -> bytes:
    """Build an executable Python script whose `names` are bound to the given paths."""
    bindings = "".join(f"{name} = pathlib.Path({str(path)!r})\n" for name, path in names.items())
    return f"#!{sys.executable}\nimport pathlib\n{bindings}{body}".encode()


def python_request(body: str, **names: Path) -> ProcessRequest:
    """Build a request running `body` with the current interpreter and a minimal environment."""
    return ProcessRequest(
        argv=(sys.executable, "-I", "-c", python_tool(body, **names).decode()),
        env={"PATH": "/usr/bin:/bin"},
    )


def read_pids(path: Path) -> list[int]:
    """Return the PIDs recorded one per line in `path`, or an empty list if it is missing."""
    return [int(line) for line in path.read_text().split()] if path.is_file() else []


async def wait_for_file(path: Path) -> None:
    """Wait until `path` exists."""
    with anyio.fail_after(15):
        while not path.exists():  # noqa: ASYNC110, ASYNC240  Written by another process.
            await anyio.sleep(0.01)


async def assert_all_gone(*pid_files: Path) -> None:
    """Assert that each file recorded PIDs and that every one of those processes is gone."""
    for path in pid_files:
        pids = read_pids(path)
        assert pids, f"{path} recorded no PIDs"
        for pid in pids:
            with anyio.fail_after(5):
                while _exists(pid):  # noqa: ASYNC110  Orphans are reaped by init.
                    await anyio.sleep(0.01)


def assert_all_gone_sync(*pid_files: Path) -> None:
    """Do the same as `assert_all_gone` in a test that runs the CLI in-process."""
    deadline = time.monotonic() + 5
    for path in pid_files:
        pids = read_pids(path)
        assert pids, f"{path} recorded no PIDs"
        for pid in pids:
            while _exists(pid):
                assert time.monotonic() < deadline, f"process {pid} is still running"
                select.select([], [], [], 0.01)


def _exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def tool_archive(files: dict[str, bytes]) -> bytes:
    """Build a deterministic `.tar.gz` of executable `files`."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def fake_tool_runtime(
    cache_dir: Path, *, quint: bytes, apalache: bytes = b"#!/bin/sh\n"
) -> Runtime:
    """Build a Runtime that installs fake tools from memory and runs them for real."""
    platform = Platform.LINUX_X86_64
    payloads: dict[str, bytes] = {}

    def _pin(
        name: str, version: str, payload: bytes, *, on: Platform | None, executable: str = ""
    ) -> ArtifactPin:
        url = f"https://tools.example/{name}"
        payloads[url] = payload
        return ArtifactPin(
            name=name,
            version=version,
            platform=on,
            url=url,
            sha256=hashlib.sha256(payload).hexdigest(),
            filename=name,
            kind=ArtifactKind.ARCHIVE if executable else ArtifactKind.BINARY,
            required_executables=(Path(executable),) if executable else (),
        )

    def _archive_pin(
        name: str, version: str, executable: str, script: bytes, *, on: Platform | None
    ) -> ArtifactPin:
        payload = tool_archive({executable: script})
        return _pin(name, version, payload, on=on, executable=executable)

    stub = b"#!/bin/sh\n"
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={platform: _pin("quint", "0.35.0", quint, on=platform)},
        evaluator={
            platform: _archive_pin("evaluator", "v0.8.0", "quint_evaluator", stub, on=platform)
        },
        jre={platform: _archive_pin("jre", "21", "jre/bin/java", stub, on=platform)},
        apalache=_archive_pin("apalache", "0.62.4", "bin/apalache-mc", apalache, on=None),
    )
    return Runtime(
        platform=platform,
        cache_dir=cache_dir,
        downloader=FakeDownloader(payloads),
        process_runner=AnyioProcessRunner(terminate_grace_seconds=0.2),
        pins=pins,
    )


def cli_request(
    *args: str, project: Path, quint: bytes, apalache: bytes = b"#!/bin/sh\n", setup: str = ""
) -> ProcessRequest:
    """Build a request running `smolquint *args` in `project` with fake tools, after `setup`."""
    tools = project.parent / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "quint").write_bytes(quint)
    (tools / "apalache").write_bytes(apalache)
    driver = f"""
import pathlib, signal, sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
import process_helpers
import smolquint.cli as cli
tools = pathlib.Path({str(tools)!r})
runtime = process_helpers.fake_tool_runtime(
    tools / "cache",
    quint=(tools / "quint").read_bytes(),
    apalache=(tools / "apalache").read_bytes(),
)
cli._build_runtime = lambda: runtime
{setup}
cli.app({list(args)!r}, prog_name="smolquint")
"""
    return ProcessRequest(
        argv=(sys.executable, "-c", driver),
        cwd=project,
        env={"PATH": os.environ["PATH"], "NO_COLOR": "1", "TERMINAL_WIDTH": "200"},
    )
