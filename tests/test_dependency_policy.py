# Copyright 2026 Steven Cutting
"""Tests for the runtime and dev dependency pinning policy (decision 0003)."""

import re
import tomllib
from pathlib import Path

PYPROJECT_TOML = Path(__file__).resolve().parent.parent / "pyproject.toml"


def test_runtime_and_dev_dependency_pinning_policy() -> None:
    """`anyio`/`httpx2` are compatible runtime ranges; `respx`/`pytest-httpx2` exact dev."""
    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    runtime_deps: list[str] = pyproject["project"]["dependencies"]
    dev_deps: list[str] = pyproject["dependency-groups"]["dev"]

    for runtime_pkg in ("anyio", "httpx2"):
        matches = [dep for dep in runtime_deps if re.match(rf"^{runtime_pkg}\b", dep)]
        assert len(matches) == 1, f"expected one runtime dep for {runtime_pkg}, got {matches}"
        assert "==" not in matches[0], f"runtime dep must be a compatible range: {matches[0]}"
        assert ">=" in matches[0], matches[0]
        assert "<" in matches[0], matches[0]

    for dev_pkg in ("respx", "pytest-httpx2"):
        assert not any(re.match(rf"^{dev_pkg}\b", dep) for dep in runtime_deps), (
            f"dev-only package {dev_pkg} must not appear in runtime dependencies"
        )
        matches = [dep for dep in dev_deps if re.match(rf"^{dev_pkg}\b", dep)]
        assert len(matches) == 1, f"expected one dev dep for {dev_pkg}, got {matches}"
        assert re.fullmatch(rf"{re.escape(dev_pkg)}==[0-9A-Za-z._-]+", matches[0]), matches[0]
