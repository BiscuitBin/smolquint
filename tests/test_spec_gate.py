# Copyright 2026 Steven Cutting
"""Tests for the Allium specification gate and dependency policy."""

import importlib.metadata
import re
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

REPO_ROOT = Path(__file__).resolve().parent.parent
SPECS_DIR = REPO_ROOT / "docs" / "specs"
GATE_FAILED_EXIT_CODE = 1
NO_SPECS_EXIT_CODE = 2


def _alliumpy_bin() -> str:
    """Return the `alliumpy` console script installed beside the active interpreter."""
    script = shutil.which("alliumpy", path=str(Path(sys.executable).parent))
    assert script is not None, f"no alliumpy console script beside {sys.executable}"
    return script


async def _run_gate(*args: str) -> ProcessResult:
    """Run `alliumpy gate` out of process without a shell."""
    return await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(_alliumpy_bin(), "gate", *args),
            cwd=REPO_ROOT,
        )
    )


def test_alliumpy_is_exact_pinned_dev_dependency_not_runtime() -> None:
    """`alliumpy` is exact-pinned in the dev group and absent from runtime dependencies."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    runtime_deps = pyproject["project"]["dependencies"]
    assert not any(dep.lower().startswith("alliumpy") for dep in runtime_deps)

    installed_requires = importlib.metadata.requires("smolquint") or []
    assert not any(req.lower().startswith("alliumpy") for req in installed_requires)

    dev_deps = pyproject["dependency-groups"]["dev"]
    alliumpy_pins = [dep for dep in dev_deps if re.match(r"^alliumpy\b", dep, re.IGNORECASE)]
    assert len(alliumpy_pins) == 1
    assert re.fullmatch(r"alliumpy==[0-9A-Za-z._-]+", alliumpy_pins[0]), alliumpy_pins[0]


def test_root_spec_exists_and_no_vendored_allium_skills() -> None:
    """The root spec exists under docs/specs/ and no Allium skills are vendored."""
    assert (SPECS_DIR / "smolquint.allium").is_file()

    forbidden_paths = (
        REPO_ROOT / ".agents" / "skills" / "allium",
        REPO_ROOT / ".claude" / "skills" / "allium",
        REPO_ROOT / ".codex" / "skills" / "allium",
        REPO_ROOT / "allium-skill-reference",
    )
    for path in forbidden_paths:
        assert not path.exists(), f"unexpected vendored Allium skill path: {path}"


@pytest.mark.anyio
async def test_spec_gate_passes_on_clean_spec(tmp_path: Path) -> None:
    """`alliumpy gate` passes with exit 0 on a clean Allium v3 specification."""
    clean_spec = tmp_path / "ok.allium"
    clean_spec.write_text(
        "-- allium: 3\n\nentity Parcel {}\n\nrule SendParcel {\n"
        "    when: parcel: Parcel.created\n    ensures: Parcel.created()\n}\n",
        encoding="utf-8",
    )

    result = await _run_gate(str(tmp_path))

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.stderr == ""
    assert (
        "alliumpy gate: 1 files, 0 errors, 0 warnings, 0 info, 0 findings, 0 unreadable: passed"
        in result.stdout
    )


@pytest.mark.anyio
async def test_spec_gate_fails_when_no_spec_files_found(tmp_path: Path) -> None:
    """The gate exits 2 when a directory contains no `.allium` files."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    (empty_dir / "README.md").write_text("# Not a spec\n", encoding="utf-8")

    result = await _run_gate(str(empty_dir))

    assert result.returncode == NO_SPECS_EXIT_CODE
    assert "No .allium files found." in result.stderr


@pytest.mark.anyio
async def test_spec_gate_fails_when_path_is_missing(tmp_path: Path) -> None:
    """The gate exits non-zero when pointed at a non-existent path."""
    missing = tmp_path / "does-not-exist"

    result = await _run_gate(str(missing))

    assert result.returncode != 0


@pytest.mark.anyio
async def test_spec_gate_fails_on_warning(tmp_path: Path) -> None:
    """The gate fails with exit code 1 on a spec that produces a warning."""
    warning_spec = tmp_path / "warning.allium"
    warning_spec.write_text(
        "-- allium: 3\n\nvalue Unused {\n    name: String\n}\n",
        encoding="utf-8",
    )

    result = await _run_gate(str(warning_spec))

    assert result.returncode == GATE_FAILED_EXIT_CODE
    assert ": warning: " in result.stdout
    assert "0 errors, 1 warnings," in result.stdout
    assert result.stdout.rstrip().endswith(": failed")


@pytest.mark.anyio
async def test_spec_gate_fails_on_syntax_error(tmp_path: Path) -> None:
    """The gate fails with exit code 1 on a spec with a syntax error."""
    broken_spec = tmp_path / "broken.allium"
    broken_spec.write_text("-- allium: 3\n\nentity {\n", encoding="utf-8")

    result = await _run_gate(str(broken_spec))

    assert result.returncode == GATE_FAILED_EXIT_CODE
    assert ": error: " in result.stdout
    assert result.stdout.rstrip().endswith(": failed")
