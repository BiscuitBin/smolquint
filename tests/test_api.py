# Copyright 2026 Steven Cutting
"""Public package surface tests for `import smolquint`."""

import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path

import pytest

# Probe runs in a fresh, isolated interpreter (`python -I`) so imports from the
# pytest process cannot affect `sys.modules`.
PROBE = """
import importlib.metadata
import json
from pathlib import Path
import sys

import smolquint

package_dir = Path(smolquint.__file__).resolve().parent
print(json.dumps({
    "modules": sorted(sys.modules),
    "all": getattr(smolquint, "__all__", None),
    "all_type": type(getattr(smolquint, "__all__", None)).__name__,
    "version": getattr(smolquint, "__version__", None),
    "metadata_version": importlib.metadata.version("smolquint"),
    "has_py_typed": (package_dir / "py.typed").is_file(),
}))
"""

CLI_ONLY = frozenset({"typer", "rich", "click"})


@pytest.fixture(scope="module")
def imported() -> dict[str, object]:
    """Inspect `import smolquint` inside a fresh isolated Python process."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", PROBE],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report: dict[str, object] = json.loads(result.stdout)
    return report


def test_import_smolquint_does_not_load_cli_stack(imported: dict[str, object]) -> None:
    """`import smolquint` does not eagerly import typer, rich, or click."""
    modules = imported["modules"]
    assert isinstance(modules, list)
    loaded = sorted(name for name in modules if str(name).partition(".")[0] in CLI_ONLY)
    assert loaded == []


def test_public_api_exports_only_version(imported: dict[str, object]) -> None:
    """`smolquint.__all__` lists only `__version__`."""
    assert imported["all"] == ["__version__"]
    assert imported["all_type"] == "list"


def test_version_matches_installed_metadata(imported: dict[str, object]) -> None:
    """`smolquint.__version__` comes from installed package metadata."""
    expected = importlib.metadata.version("smolquint")
    assert imported["version"] == imported["metadata_version"]
    assert imported["version"] == expected


def test_package_ships_py_typed_marker(imported: dict[str, object]) -> None:
    """The installed package includes a PEP 561 `py.typed` marker."""
    assert imported["has_py_typed"] is True


def test_package_metadata_carries_apache_license_and_python_floor() -> None:
    """Installed distribution metadata declares Apache-2.0 and Python >=3.11."""
    metadata = importlib.metadata.metadata("smolquint")
    assert metadata["License-Expression"] == "Apache-2.0"
    assert metadata["Requires-Python"] == ">=3.11"
    repo_root = Path(__file__).resolve().parent.parent
    assert (repo_root / "LICENSE").is_file()


def test_deliberate_ci_failure() -> None:
    """Deliberate failure for ticket 07 CI red-run verification (will be reverted)."""
    expected = "green"
    actual = "red"
    assert actual == expected
