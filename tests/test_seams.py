# Copyright 2026 Steven Cutting
"""Offline tests for port-allocator seams and the completed AnyIO seam contract."""

import socket
from pathlib import Path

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
