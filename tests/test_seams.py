# Copyright 2026 Steven Cutting
"""Offline tests for port-allocator seams and the completed AnyIO seam contract."""

import dataclasses
import importlib.util
import socket
from pathlib import Path

import smolquint.doctor as doctor_module
import smolquint.fakes as fakes_module
import smolquint.process as process_module
import smolquint.workflows as workflows_module
from smolquint.fakes import FakePortAllocator
from smolquint.process import LoopbackPortAllocator

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_loopback_port_allocator_returns_bindable_ports() -> None:
    """LoopbackPortAllocator yields ephemeral ports on 127.0.0.1 that are free to bind."""
    allocator = LoopbackPortAllocator()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occupied_port = occupied.getsockname()[1]

        port = allocator.allocate()
        max_tcp_port = 65_535
        assert 1 <= port <= max_tcp_port
        assert port != occupied_port

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))


def test_fake_port_allocator_returns_scripted_and_sequential_ports() -> None:
    """FakePortAllocator returns scripted ports first and then increments sequentially."""
    expected_scripted = (45_001, 45_002)
    expected_next = 49_000
    allocator = FakePortAllocator(expected_scripted, start=expected_next)

    assert allocator.allocate() == expected_scripted[0]
    assert allocator.allocate() == expected_scripted[1]
    assert allocator.allocate() == expected_next
    assert allocator.allocate() == expected_next + 1
    assert allocator.allocated == [
        expected_scripted[0],
        expected_scripted[1],
        expected_next,
        expected_next + 1,
    ]


def test_legacy_sync_runner_and_signal_machinery_are_deleted() -> None:
    """Legacy sync runner, global cancellation helpers, and split module are removed."""
    deleted_process_symbols = (
        "SubprocessRunner",
        "_SubprocessHandle",
        "CancellationError",
        "_CANCELLATION",
        "_CancellationState",
        "cancellation_scope",
        "cancellation_check_context",
        "defer_cancellation",
        "is_cancellation_pending",
        "_forward_signals_to_group",
        "AsyncProcessRunner",
        "AsyncProcessRunnerProtocol",
        "AsyncManagedProcess",
    )
    for name in deleted_process_symbols:
        assert not hasattr(process_module, name), f"stale symbol {name!r} in smolquint.process"

    assert importlib.util.find_spec("smolquint.async_process") is None

    for name in ("FakeAsyncProcessRunner", "FakeAsyncManagedProcess"):
        assert not hasattr(fakes_module, name), f"stale symbol {name!r} in smolquint.fakes"

    for name in ("ProcessRunner", "ManagedProcess", "AnyioProcessRunner", "owns_tcp_port"):
        assert hasattr(process_module, name), f"missing {name!r} in smolquint.process"
    for name in ("FakeProcessRunner", "FakeManagedProcess"):
        assert hasattr(fakes_module, name), f"missing {name!r} in smolquint.fakes"

    runtime_fields = {f.name for f in dataclasses.fields(workflows_module.Runtime)}
    assert "process_runner" in runtime_fields
    assert "async_process_runner" not in runtime_fields

    doctor_fields = {f.name for f in dataclasses.fields(doctor_module.DoctorRuntime)}
    assert "process_runner" in doctor_fields
    assert "async_process_runner" not in doctor_fields


def test_decision_0015_and_contributor_docs_record_concurrency_rules() -> None:
    """Decision 0015 cites 0024 and 0025; AGENTS.md and CONTRIBUTING.md state concurrency rules."""
    decision_0015 = (
        REPO_ROOT / "docs" / "decisions" / "0015-process-and-download-seams.md"
    ).read_text(encoding="utf-8")
    status_section = decision_0015.split("## Status", 1)[1].split("## Context", 1)[0]
    assert "0024" in status_section
    assert "0025" in status_section

    decisions_index = (REPO_ROOT / "docs" / "decisions" / "README.md").read_text(encoding="utf-8")
    row_0015 = next(
        line
        for line in decisions_index.splitlines()
        if "0015-process-and-download-seams.md" in line
    )
    assert "0024" in row_0015
    assert "0025" in row_0015

    for doc_name in ("AGENTS.md", "CONTRIBUTING.md"):
        text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
        for citation in ("0024", "0026", "0027"):
            assert citation in text, f"{doc_name} missing citation to decision {citation}"
        assert "anyio.run" in text
        assert "shield=True" in text
        assert "to_thread.run_sync" in text
