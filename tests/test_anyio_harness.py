# Copyright 2026 Steven Cutting
"""Tests for the dual-backend AnyIO harness, dependency policy, CI split, and decision 0024."""

import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

import anyio
import pytest
import sniffio

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFTEST_PATH = REPO_ROOT / "tests" / "conftest.py"
PYTEST_INI = REPO_ROOT / "pytest.ini"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"
JUSTFILE = REPO_ROOT / "Justfile"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DECISION_0024 = REPO_ROOT / "docs" / "decisions" / "0024-structured-concurrency-on-anyio.md"
DECISIONS_INDEX = REPO_ROOT / "docs" / "decisions" / "README.md"
EXPECTED_CI_GATE_LEGS = 6


def _justfile_recipe_body(justfile_text: str, recipe_name: str) -> str:
    """Extract the indented body lines of a top-level recipe in Justfile."""
    lines = justfile_text.splitlines()
    header_re = re.compile(rf"^{re.escape(recipe_name)}(?:\s+[^:]*)?:")
    for idx, line in enumerate(lines):
        if header_re.match(line):
            body: list[str] = []
            for follow in lines[idx + 1 :]:
                if follow == "" or follow.startswith((" ", "\t")):
                    body.append(follow)
                else:
                    break
            return "\n".join(body)
    msg = f"recipe {recipe_name!r} not found in Justfile"
    raise AssertionError(msg)


def _clean_pytest_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a child pytest environment without inherited coverage or backend overrides."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "SMOLQUINT_ANYIO_BACKEND",
            "COVERAGE_FILE",
            "COVERAGE_PROCESS_START",
            "COVERAGE_PROCESS_CONFIG",
        }
    }
    if extra:
        env.update(extra)
    return env


@pytest.mark.anyio
async def test_anyio_plugin_executes_under_selected_backend(anyio_backend: str) -> None:
    """Async tests run on the active AnyIO backend reported by sniffio."""
    assert anyio_backend in {"asyncio", "trio"}
    seen: list[str] = []

    async def _record_backend() -> None:
        seen.append(sniffio.current_async_library())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_record_backend)

    assert seen == [anyio_backend]


@pytest.mark.anyio
async def test_conftest_selects_backend_via_flag_env_and_rejects_unknown(tmp_path: Path) -> None:
    """`--backend` and `SMOLQUINT_ANYIO_BACKEND` select asyncio/trio and reject invalid values."""
    shutil.copy2(CONFTEST_PATH, tmp_path / "conftest.py")
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import anyio\n"
        "import pytest\n"
        "import sniffio\n"
        "\n"
        "@pytest.mark.anyio\n"
        "async def test_probe_backend(anyio_backend: str) -> None:\n"
        "    await anyio.sleep(0)\n"
        "    lib = sniffio.current_async_library()\n"
        "    assert lib == anyio_backend\n"
        '    print(f"ACTIVE_BACKEND={lib}")\n',
        encoding="utf-8",
    )

    async def _run_probe(
        *pytest_args: str,
        env_backend: str | None = None,
    ) -> tuple[int, str, str]:
        extra = {"SMOLQUINT_ANYIO_BACKEND": env_backend} if env_backend is not None else None
        result = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "pytest",
                "-c",
                str(PYTEST_INI),
                "-s",
                *pytest_args,
                str(probe),
            ],
            cwd=tmp_path,
            env=_clean_pytest_env(extra=extra),
            check=False,
        )
        return (
            result.returncode,
            result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )

    # Default (no flag, no env) selects asyncio.
    code, out, err = await _run_probe()
    assert code == 0, out + err
    assert "ACTIVE_BACKEND=asyncio" in out

    # `--backend trio` selects trio.
    code, out, err = await _run_probe("--backend", "trio")
    assert code == 0, out + err
    assert "ACTIVE_BACKEND=trio" in out

    # `SMOLQUINT_ANYIO_BACKEND=trio` selects trio when `--backend` is absent.
    code, out, err = await _run_probe(env_backend="trio")
    assert code == 0, out + err
    assert "ACTIVE_BACKEND=trio" in out

    # `--backend asyncio` overrides `SMOLQUINT_ANYIO_BACKEND=trio`.
    code, out, err = await _run_probe("--backend", "asyncio", env_backend="trio")
    assert code == 0, out + err
    assert "ACTIVE_BACKEND=asyncio" in out

    # Invalid backend via flag or env fails with a clear usage error.
    code, out, err = await _run_probe("--backend", "curio")
    assert code != 0
    assert "unsupported AnyIO backend" in (out + err)

    code, out, err = await _run_probe(env_backend="curio")
    assert code != 0
    assert "unsupported AnyIO backend" in (out + err)


def test_runtime_and_dev_dependency_pinning_policy() -> None:
    """`anyio`/`httpx2` are compatible runtime ranges; `trio`/`respx`/`pytest-httpx2` exact dev."""
    pyproject = tomllib.loads(PYPROJECT_TOML.read_text(encoding="utf-8"))
    runtime_deps: list[str] = pyproject["project"]["dependencies"]
    dev_deps: list[str] = pyproject["dependency-groups"]["dev"]

    for runtime_pkg in ("anyio", "httpx2"):
        matches = [dep for dep in runtime_deps if re.match(rf"^{runtime_pkg}\b", dep)]
        assert len(matches) == 1, f"expected one runtime dep for {runtime_pkg}, got {matches}"
        assert "==" not in matches[0], f"runtime dep must be a compatible range: {matches[0]}"
        assert ">=" in matches[0], matches[0]
        assert "<" in matches[0], matches[0]

    for dev_pkg in ("trio", "respx", "pytest-httpx2"):
        assert not any(re.match(rf"^{dev_pkg}\b", dep) for dep in runtime_deps), (
            f"dev-only package {dev_pkg} must not appear in runtime dependencies"
        )
        matches = [dep for dep in dev_deps if re.match(rf"^{dev_pkg}\b", dep)]
        assert len(matches) == 1, f"expected one dev dep for {dev_pkg}, got {matches}"
        assert re.fullmatch(rf"{re.escape(dev_pkg)}==[0-9A-Za-z._-]+", matches[0]), matches[0]


def test_decision_0024_exists_and_is_indexed() -> None:
    """Decision 0024 records the structured-concurrency rules and is listed in the index."""
    assert DECISION_0024.is_file()
    decision_text = DECISION_0024.read_text(encoding="utf-8")
    for phrase in (
        "One event loop per command",
        "Every child process is owned by a scope",
        "CancelScope(shield=True)",
        "open_signal_receiver",
        "anyio.to_thread.run_sync",
        "scripts/check_structured_concurrency.py",
        "TID251",
    ):
        assert phrase in decision_text, f"decision 0024 missing expected section/detail: {phrase}"

    index_text = DECISIONS_INDEX.read_text(encoding="utf-8")
    assert "0024-structured-concurrency-on-anyio.md" in index_text


def test_ci_splits_gate_by_backend_and_preserves_check_summary_job() -> None:
    """Each CI gate leg runs asyncio and trio separately while keeping the `check` aggregate."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    non_comment = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )

    matrix_entries = re.findall(
        r"-\s+os:\s+(\S+)\s*\n\s+python-version:\s+['\"]([^'\"]+)['\"]\s*\n\s+backend:\s+(\S+)",
        non_comment,
    )
    expected_entries = [
        ("ubuntu-latest", "3.11", "asyncio"),
        ("ubuntu-latest", "3.11", "trio"),
        ("ubuntu-latest", "3.14", "asyncio"),
        ("ubuntu-latest", "3.14", "trio"),
        ("macos-latest", "3.14", "asyncio"),
        ("macos-latest", "3.14", "trio"),
    ]
    assert len(matrix_entries) == EXPECTED_CI_GATE_LEGS
    assert sorted(matrix_entries) == sorted(expected_entries)
    assert "SMOLQUINT_ANYIO_BACKEND: ${{ matrix.backend }}" in non_comment
    assert re.search(r"^\s{2}check:\s*$", non_comment, re.MULTILINE)
    assert re.search(r"^\s+name:\s+check\s*$", non_comment, re.MULTILINE)
    assert re.search(r"^\s+needs:\s+\[gate\]\s*$", non_comment, re.MULTILINE)


def test_justfile_wires_concurrency_gate_and_dual_backend_recipes() -> None:
    """`Justfile` runs `concurrency-gate` in `check`, supports both backends, and accepts flags."""
    text = JUSTFILE.read_text(encoding="utf-8")

    check_body = _justfile_recipe_body(text, "check")
    check_tokens = re.findall(r"[A-Za-z0-9_-]+", check_body)
    assert "concurrency-gate" in check_tokens
    assert "coverage" in check_tokens

    gate_body = _justfile_recipe_body(text, "concurrency-gate")
    assert "scripts/check_structured_concurrency.py" in gate_body

    coverage_body = _justfile_recipe_body(text, "coverage")
    assert "SMOLQUINT_ANYIO_BACKEND" in coverage_body
    assert "asyncio" in coverage_body
    assert "trio" in coverage_body
    assert "--backend" in coverage_body

    py_test_body = _justfile_recipe_body(text, "py-test")
    assert "--backend" in py_test_body
