# Copyright 2026 Steven Cutting
"""Tests for ruff banned-API enforcement and scripts/check_structured_concurrency.py."""

import importlib.util
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest

if TYPE_CHECKING:
    from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
RUFF_TOML = REPO_ROOT / "ruff.toml"
GATE_SCRIPT = REPO_ROOT / "scripts" / "check_structured_concurrency.py"

EXPECTED_BANNED_APIS = (
    "subprocess",
    "threading",
    "asyncio",
    "concurrent.futures",
    "multiprocessing",
    "signal.signal",
    "time.sleep",
    "os.fork",
    "os.system",
    "os.popen",
    "urllib.request",
)


def _load_gate_module() -> "ModuleType":
    """Load scripts/check_structured_concurrency.py as a module without mutating sys.path."""
    assert GATE_SCRIPT.is_file(), f"missing {GATE_SCRIPT}"
    spec = importlib.util.spec_from_file_location("check_structured_concurrency", GATE_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _ruff_bin() -> str:
    """Locate the ruff executable installed beside the active Python interpreter."""
    resolved = shutil.which("ruff", path=str(Path(sys.executable).parent))
    assert resolved is not None, f"ruff not found beside {sys.executable}"
    return resolved


@pytest.mark.anyio
async def test_ruff_banned_api_rejects_every_forbidden_api(tmp_path: Path) -> None:
    """Planting each banned API in a Python file is rejected by ruff with TID251."""
    bad_file = tmp_path / "planted_banned.py"
    bad_file.write_text(
        '"""Planted banned API usages."""\n'
        "\n"
        "import asyncio\n"
        "import concurrent.futures\n"
        "import multiprocessing\n"
        "import os\n"
        "import signal\n"
        "import subprocess\n"
        "import threading\n"
        "import time\n"
        "import urllib.request\n"
        "\n"
        "def trigger() -> None:\n"
        '    """Call banned APIs."""\n'
        "    _ = (asyncio, concurrent.futures, multiprocessing, subprocess, threading)\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
        "    time.sleep(0)\n"
        "    os.fork()\n"
        '    os.system("true")\n'
        '    os.popen("true")\n'
        '    urllib.request.urlopen("https://example.com")\n',
        encoding="utf-8",
    )

    result = await anyio.run_process(
        [
            _ruff_bin(),
            "check",
            "--no-cache",
            "--config",
            str(RUFF_TOML),
            "--select",
            "TID251",
            str(bad_file),
        ],
        cwd=REPO_ROOT,
        check=False,
    )
    output = result.stdout.decode("utf-8", errors="replace") + result.stderr.decode(
        "utf-8", errors="replace"
    )
    assert result.returncode != 0, f"expected ruff to reject banned APIs:\n{output}"
    for api in EXPECTED_BANNED_APIS:
        assert f"`{api}` is banned" in output, f"ruff did not flag `{api}`:\n{output}"


@pytest.mark.anyio
async def test_ruff_banned_api_allows_signal_constants_and_child_script_strings(
    tmp_path: Path,
) -> None:
    """`signal` constants and child-script strings are not flagged by TID251."""
    clean_file = tmp_path / "allowed_usages.py"
    clean_file.write_text(
        '"""Allowed signal constants and child-script literal."""\n'
        "\n"
        "import signal\n"
        "\n"
        "HANDLED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)\n"
        'CHILD_SCRIPT = "import subprocess, time; time.sleep(60)"\n',
        encoding="utf-8",
    )

    result = await anyio.run_process(
        [
            _ruff_bin(),
            "check",
            "--no-cache",
            "--config",
            str(RUFF_TOML),
            "--select",
            "TID251",
            str(clean_file),
        ],
        cwd=REPO_ROOT,
        check=False,
    )
    output = result.stdout.decode("utf-8", errors="replace") + result.stderr.decode(
        "utf-8", errors="replace"
    )
    assert result.returncode == 0, output


def test_ruff_toml_has_banned_apis_and_commented_legacy_allowlist() -> None:
    """`ruff.toml` bans all required APIs and documents a ticket for every legacy TID251 entry."""
    raw = RUFF_TOML.read_text(encoding="utf-8")
    cfg = tomllib.loads(raw)

    banned = cfg["lint"]["flake8-tidy-imports"]["banned-api"]
    for api in EXPECTED_BANNED_APIS:
        assert api in banned, f"missing banned API {api!r} in ruff.toml"

    per_file: dict[str, list[str]] = cfg["lint"]["per-file-ignores"]
    legacy_tid251_paths = [
        path
        for path, rules in per_file.items()
        if "TID251" in rules and (path.startswith(("src/", "tests/")))
    ]
    assert legacy_tid251_paths, "expected current legacy src/tests files on TID251 allowlist"

    for path in legacy_tid251_paths:
        # Each legacy allowlist entry must name the ticket that removes it.
        pattern = re.compile(
            rf'"{re.escape(path)}"\s*=\s*\[[^\]]*"TID251"[^\n]*#\s*.*ticket\s+0\d'
        )
        assert pattern.search(raw), f"legacy TID251 entry for {path!r} lacks a ticket comment"


def test_ast_gate_accepts_clean_structured_concurrency_code(tmp_path: Path) -> None:
    """Clean structured-concurrency idioms (and `anyio.run` inside `cli.py`) pass the AST gate."""
    gate = _load_gate_module()

    cli_file = tmp_path / "src" / "smolquint" / "cli.py"
    cli_file.parent.mkdir(parents=True)
    cli_file.write_text(
        "import anyio\n"
        "from anyio.abc import TaskGroup\n"
        "\n"
        "async def _worker(tg: TaskGroup, scope: anyio.CancelScope) -> None:\n"
        "    del tg, scope\n"
        "    await anyio.sleep(0)\n"
        "\n"
        "async def _body() -> None:\n"
        "    limiter = anyio.CapacityLimiter(2)\n"
        "    await anyio.to_thread.run_sync(int, '1', limiter=limiter, abandon_on_cancel=False)\n"
        "    async with anyio.create_task_group() as tg:\n"
        "        with anyio.move_on_after(5.0, shield=True) as scope:\n"
        "            tg.start_soon(_worker, tg, scope)\n"
        "    with anyio.CancelScope(deadline=anyio.current_time() + 2.0, shield=True):\n"
        "        await anyio.sleep(0)\n"
        "    with anyio.CancelScope(shield=True), anyio.move_on_after(2.0):\n"
        "        await anyio.sleep(0)\n"
        "    with anyio.CancelScope(shield=True):\n"
        "        with anyio.move_on_after(2.0):\n"
        "            await anyio.sleep(0)\n"
        "\n"
        "def entrypoint() -> None:\n"
        '    anyio.run(_body, backend="asyncio")\n',
        encoding="utf-8",
    )

    violations = gate.check_file(cli_file, root=tmp_path)
    assert violations == []
    assert gate.main(["--root", str(tmp_path), str(cli_file)]) == 0


@pytest.mark.parametrize(
    ("rel_path", "source", "expected_code"),
    [
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    await anyio.to_thread.run_sync(int, '1', abandon_on_cancel=True)\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f(flag: bool) -> None:\n"
                "    await anyio.to_thread.run_sync(int, '1', abandon_on_cancel=flag)\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio.from_thread\n",
            "SC002",
        ),
        (
            "src/smolquint/mod.py",
            "from anyio import from_thread\n_ = from_thread\n",
            "SC002",
        ),
        (
            "src/smolquint/mod.py",
            "from anyio.from_thread import run\n_ = run\n",
            "SC002",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\ndef f() -> None:\n    anyio.from_thread.run(int)\n",
            "SC002",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio.lowlevel\n",
            "SC003",
        ),
        (
            "src/smolquint/mod.py",
            "from anyio import lowlevel\n_ = lowlevel\n",
            "SC003",
        ),
        (
            "src/smolquint/mod.py",
            "from anyio.lowlevel import checkpoint\n_ = checkpoint\n",
            "SC003",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\nasync def f() -> None:\n    await anyio.lowlevel.checkpoint()\n",
            "SC003",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    tg = anyio.create_task_group()\n"
                "    _ = tg\n"
            ),
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from anyio import create_task_group\n"
                "def f() -> None:\n"
                "    with create_task_group():\n"
                "        pass\n"
            ),
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            "from anyio.abc import TaskGroup\ndef f() -> None:\n    _ = TaskGroup()\n",
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\ndef f() -> None:\n    scope = anyio.CancelScope()\n    _ = scope\n",
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from anyio import move_on_after\n"
                "def f() -> None:\n"
                "    scope = move_on_after(1.0)\n"
                "    _ = scope\n"
            ),
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    async with anyio.CancelScope():\n"
                "        pass\n"
            ),
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.CancelScope(shield=True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(None, shield=True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import math\n"
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.CancelScope(deadline=math.inf, shield=True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                '    with anyio.CancelScope(deadline=float("inf"), shield=True):\n'
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0), anyio.CancelScope(shield=True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0):\n"
                "        with anyio.CancelScope(shield=True):\n"
                "            await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.CancelScope(shield=True):\n"
                "        await anyio.sleep(0)\n"
                "        with anyio.move_on_after(5.0):\n"
                "            await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.CancelScope() as scope:\n"
                "        scope.shield = True\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/other.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f() -> None:\n"
                "    anyio.run(_noop)\n"
            ),
            "SC006",
        ),
        (
            "src/smolquint/other.py",
            (
                "import anyio as aio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f() -> None:\n"
                "    aio.run(_noop)\n"
            ),
            "SC006",
        ),
        (
            "src/smolquint/other.py",
            (
                "from anyio import run\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f() -> None:\n"
                "    run(_noop)\n"
            ),
            "SC006",
        ),
        (
            "tests/test_other.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def test_bad() -> None:\n"
                "    anyio.run(_noop)\n"
            ),
            "SC006",
        ),
    ],
)
def test_ast_gate_rejects_each_forbidden_pattern(
    tmp_path: Path,
    rel_path: str,
    source: str,
    expected_code: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every forbidden structured-concurrency pattern is rejected with its rule code."""
    gate = _load_gate_module()
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    violations = gate.check_file(target, root=tmp_path)
    codes = [v.code for v in violations]
    assert expected_code in codes, f"expected {expected_code}, got {violations}"

    exit_code = gate.main(["--root", str(tmp_path), str(target)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert expected_code in captured.err


def test_ast_gate_legacy_allowlist_mechanism_and_empty_default(tmp_path: Path) -> None:
    """Legacy allowlist starts empty and suppresses only explicitly allowlisted `(path, code)`."""
    gate = _load_gate_module()
    assert gate.LEGACY_ALLOWLIST == {}

    target = tmp_path / "src" / "smolquint" / "legacy.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "import anyio.lowlevel\n"
        "async def f() -> None:\n"
        "    await anyio.to_thread.run_sync(int, '1', abandon_on_cancel=True)\n",
        encoding="utf-8",
    )

    suppressed = gate.check_file(
        target,
        root=tmp_path,
        allowlist={"src/smolquint/legacy.py": frozenset({"SC003"})},
    )
    assert [v.code for v in suppressed] == ["SC001"]

    fully_allowed = gate.check_file(
        target,
        root=tmp_path,
        allowlist={"src/smolquint/legacy.py": frozenset({"SC001", "SC003"})},
    )
    assert fully_allowed == []


def test_ast_gate_passes_on_repository_tree() -> None:
    """The current repository `src/` and `tests/` pass the structured-concurrency AST gate."""
    gate = _load_gate_module()
    assert gate.main(["--root", str(REPO_ROOT)]) == 0
