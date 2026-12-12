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


def test_ruff_toml_has_banned_apis_and_empty_legacy_allowlist() -> None:
    """`ruff.toml` bans all required APIs with zero `src/` or `tests/` legacy TID251 ignores."""
    raw = RUFF_TOML.read_text(encoding="utf-8")
    cfg = tomllib.loads(raw)

    banned = cfg["lint"]["flake8-tidy-imports"]["banned-api"]
    for api in EXPECTED_BANNED_APIS:
        assert api in banned, f"missing banned API {api!r} in ruff.toml"

    per_file: dict[str, list[str]] = cfg["lint"]["per-file-ignores"]
    assert "TID251" in per_file.get("scripts/**", [])
    legacy_tid251_paths = [
        path
        for path, rules in per_file.items()
        if "TID251" in rules and path.startswith(("src/", "tests/"))
    ]
    assert legacy_tid251_paths == [], (
        f"legacy TID251 allowlist must be empty, found: {legacy_tid251_paths}"
    )


def test_only_two_reasoned_inline_tid251_suppressions_exist() -> None:
    """Only `cli.py` (signal restore) and `download.py` (pure-env proxy) suppress TID251 inline."""
    import io  # noqa: PLC0415  Local import for comment-token scan.
    import tokenize  # noqa: PLC0415  Local import for comment-token scan.

    noqa_re = re.compile(
        r"#\s*noqa\s*:\s*(?P<codes>[A-Z0-9]+(?:\s*,\s*[A-Z0-9]+)*)(?P<reason>.*)$"
    )
    found: dict[str, list[tuple[int, str]]] = {}
    for root_dir in (REPO_ROOT / "src", REPO_ROOT / "tests"):
        for py_file in sorted(root_dir.rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            source = py_file.read_text(encoding="utf-8")
            matches: list[tuple[int, str]] = []
            for tok in tokenize.generate_tokens(io.StringIO(source).readline):
                if tok.type != tokenize.COMMENT:
                    continue
                match = noqa_re.search(tok.string)
                if match is None:
                    continue
                codes = {code.strip() for code in match.group("codes").split(",")}
                if "TID251" in codes:
                    matches.append((tok.start[0], match.group("reason").strip()))
            if matches:
                found[rel] = matches

    assert set(found) == {"src/smolquint/cli.py", "src/smolquint/download.py"}, found
    for rel, entries in found.items():
        assert len(entries) == 1, found
        lineno, reason = entries[0]
        assert reason, f"{rel}:{lineno} `# noqa: TID251` is missing a reason after the code"


def test_ast_gate_accepts_clean_structured_concurrency_code(tmp_path: Path) -> None:
    """Clean structured-concurrency idioms (and one asyncio `anyio.run` in `cli.py`) pass."""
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
        "async def _body(limit: float) -> None:\n"
        "    limiter = anyio.CapacityLimiter(2)\n"
        "    await anyio.to_thread.run_sync(int, '1', limiter=limiter, abandon_on_cancel=False)\n"
        "    async with anyio.create_task_group() as tg:\n"
        "        with anyio.move_on_after(5.0, shield=True) as scope:\n"
        "            tg.start_soon(_worker, tg, scope)\n"
        "    with anyio.fail_after(limit, True):\n"
        "        await anyio.sleep(0)\n"
        "    with anyio.move_on_at(anyio.current_time() + 2.0, True):\n"
        "        await anyio.sleep(0)\n"
        "    with anyio.CancelScope(deadline=anyio.current_time() + 2.0, shield=True):\n"
        "        await anyio.sleep(0)\n"
        "    with anyio.CancelScope(shield=True), anyio.move_on_after(2.0):\n"
        "        await anyio.sleep(0)\n"
        "    with anyio.CancelScope(shield=True):\n"
        "        with anyio.move_on_after(2.0):\n"
        "            await anyio.sleep(0)\n"
        "\n"
        "def entrypoint() -> None:\n"
        '    anyio.run(_body, 1.0, backend="asyncio")\n',
        encoding="utf-8",
    )

    violations = gate.check_file(cli_file, root=tmp_path)
    assert violations == []
    assert gate.main(["--root", str(tmp_path), str(cli_file)]) == 0


def test_ast_gate_respects_lexical_scope_for_local_imports_and_shadowing(tmp_path: Path) -> None:
    """Parameters shadowing `anyio` and local imports in sibling functions do not cross scopes."""
    gate = _load_gate_module()

    clean_shadow = tmp_path / "src" / "smolquint" / "shadow.py"
    clean_shadow.parent.mkdir(parents=True)
    clean_shadow.write_text(
        "from typing import Any\n"
        "\n"
        "def uses_local_anyio() -> None:\n"
        "    import anyio as aio\n"
        "    _ = aio.CapacityLimiter(1)\n"
        "\n"
        "def shadows_with_param(aio: Any, anyio: Any) -> Any:\n"
        "    aio.run()\n"
        '    return getattr(anyio, "run")\n',
        encoding="utf-8",
    )
    assert gate.check_file(clean_shadow, root=tmp_path) == []

    bad_local = tmp_path / "src" / "smolquint" / "bad_local.py"
    bad_local.write_text(
        "async def _noop() -> None:\n"
        "    pass\n"
        "\n"
        "def calls_local_anyio_run() -> None:\n"
        "    import anyio as aio\n"
        '    aio.run(_noop, backend="asyncio")\n',
        encoding="utf-8",
    )
    assert [v.code for v in gate.check_file(bad_local, root=tmp_path)] == ["SC006"]


def test_ast_gate_avoids_false_positives_for_unrelated_cancellable_and_anyio_class_getattr(
    tmp_path: Path,
) -> None:
    """Unrelated `cancellable=` calls and `getattr()` on `anyio` classes are allowed."""
    gate = _load_gate_module()

    unrelated = tmp_path / "src" / "smolquint" / "unrelated.py"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text(
        "def helper(*, cancellable: bool = False, abandon_on_cancel: bool = False) -> bool:\n"
        "    return cancellable or abandon_on_cancel\n"
        "\n"
        "def caller() -> bool:\n"
        "    return helper(cancellable=True, abandon_on_cancel=True)\n",
        encoding="utf-8",
    )
    assert gate.check_file(unrelated, root=tmp_path) == []

    class_getattr = tmp_path / "src" / "smolquint" / "class_getattr.py"
    class_getattr.write_text(
        "from anyio.abc import Process\n"
        "\n"
        "def inspect_process() -> object:\n"
        '    return getattr(Process, "aclose")\n',
        encoding="utf-8",
    )
    assert gate.check_file(class_getattr, root=tmp_path) == []


@pytest.mark.parametrize(
    ("rel_path", "source", "expected_code"),
    [
        # SC001: abandon_on_cancel, cancellable=, **mapping, and value refs on to_thread.run_sync
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    lim = anyio.CapacityLimiter(1)\n"
                "    await anyio.to_thread.run_sync(\n"
                "        int, '1', limiter=lim, abandon_on_cancel=True\n"
                "    )\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f(flag: bool) -> None:\n"
                "    lim = anyio.CapacityLimiter(1)\n"
                "    await anyio.to_thread.run_sync(\n"
                "        int, '1', limiter=lim, abandon_on_cancel=flag\n"
                "    )\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    lim = anyio.CapacityLimiter(1)\n"
                "    await anyio.to_thread.run_sync(int, '1', limiter=lim, cancellable=True)\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f(flag: bool) -> None:\n"
                "    lim = anyio.CapacityLimiter(1)\n"
                "    await anyio.to_thread.run_sync(int, '1', limiter=lim, cancellable=flag)\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    lim = anyio.CapacityLimiter(1)\n"
                "    await anyio.to_thread.run_sync(int, '1', limiter=lim, cancellable=None)\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f(opts: dict[str, object]) -> None:\n"
                "    lim = anyio.CapacityLimiter(1)\n"
                "    await anyio.to_thread.run_sync(int, '1', limiter=lim, **opts)\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "def f() -> object:\n"
                "    offload = anyio.to_thread.run_sync\n"
                "    return offload\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from anyio import to_thread\n"
                "def f() -> object:\n"
                "    offload = to_thread.run_sync\n"
                "    return offload\n"
            ),
            "SC001",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from functools import partial\n"
                "from anyio.to_thread import run_sync\n"
                "def f() -> object:\n"
                "    return partial(run_sync, int)\n"
            ),
            "SC001",
        ),
        # Rule SC002 forbids importing or referencing anyio.from_thread.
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
        # Rule SC003 forbids importing or referencing anyio.lowlevel.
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
        # SC004: bare TaskGroup/CancelScope and restricted callables used as values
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
                "from functools import partial\n"
                "import anyio\n"
                "def f() -> object:\n"
                "    return partial(anyio.CancelScope, shield=True)\n"
            ),
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\ndef f() -> object:\n    return anyio.move_on_after\n",
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\ndef f() -> object:\n    return anyio.fail_after\n",
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\ndef f() -> object:\n    return anyio.move_on_at\n",
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            "import anyio\ndef f() -> object:\n    return anyio.fail_at\n",
            "SC004",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from functools import partial\n"
                "import anyio\n"
                "def f() -> object:\n"
                "    return partial(anyio.create_task_group)\n"
            ),
            "SC004",
        ),
        # SC005: unbounded shield, positional args, non-finite literals, **mapping, scope mutation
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
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(None, True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.fail_after(None, True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_at(None, True):\n"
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
                "    with anyio.fail_at(math.inf, True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.CancelScope(deadline=1e309, shield=True):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(1e309, True):\n"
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
                '    with anyio.CancelScope(**{"shield": True}):\n'
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f(opts: dict[str, object]) -> None:\n"
                "    with anyio.move_on_after(5.0, **opts):\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f(args: tuple[object, ...]) -> None:\n"
                "    with anyio.fail_after(*args):\n"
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
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        scope.shield = False\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        scope.shield: bool = True\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        scope.deadline = 1e309\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        scope.deadline: float = 10.0\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        scope.deadline += 10.0\n"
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
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        for scope.deadline in (math.inf,):\n"
                "            await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from contextlib import nullcontext\n"
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        with nullcontext(True) as scope.shield:\n"
                "            await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    with anyio.move_on_after(5.0) as scope:\n"
                "        scope.deadline: float\n"
                "        await anyio.sleep(0)\n"
            ),
            "SC005",
        ),
        # SC006: anyio.run outside cli.py, as a value, multiple calls or wrong backend in cli.py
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
            "src/smolquint/other.py",
            (
                "from functools import partial\n"
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f() -> object:\n"
                "    return partial(anyio.run, _noop)\n"
            ),
            "SC006",
        ),
        (
            "src/smolquint/other.py",
            "import anyio\ndef f() -> object:\n    start = anyio.run\n    return start\n",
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
        (
            "src/smolquint/cli.py",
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
            "src/smolquint/cli.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f() -> None:\n"
                '    anyio.run(_noop, backend="trio")\n'
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f(name: str) -> None:\n"
                "    anyio.run(_noop, backend=name)\n"
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f(opts: dict[str, object]) -> None:\n"
                "    anyio.run(_noop, **opts)\n"
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def f() -> None:\n"
                '    anyio.run(_noop, backend="asyncio")\n'
                "def g() -> None:\n"
                '    anyio.run(_noop, backend="asyncio")\n'
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            "def entrypoint() -> None:\n    pass\n",
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            (
                "from typing import TYPE_CHECKING\n"
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "if TYPE_CHECKING:\n"
                '    anyio.run(_noop, backend="asyncio")\n'
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "if False:\n"
                '    anyio.run(_noop, backend="asyncio")\n'
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            (
                "import anyio\n"
                "async def _noop() -> None:\n"
                "    pass\n"
                "def run() -> None:\n"
                '    anyio.run(_noop, backend="asyncio")\n'
                "    if False:\n"
                '        anyio.run(_noop, backend="asyncio")\n'
            ),
            "SC006",
        ),
        (
            "src/smolquint/cli.py",
            "import anyio\ndef f() -> object:\n    return anyio.run\n",
            "SC006",
        ),
        # SC007: missing or None limiter= on anyio.to_thread.run_sync
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    await anyio.to_thread.run_sync(int, '1')\n"
            ),
            "SC007",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "async def f() -> None:\n"
                "    await anyio.to_thread.run_sync(int, '1', limiter=None)\n"
            ),
            "SC007",
        ),
        (
            "src/smolquint/mod.py",
            (
                "from anyio.to_thread import run_sync\n"
                "async def f() -> None:\n"
                "    await run_sync(int, '1')\n"
            ),
            "SC007",
        ),
        # SC008: getattr() on anyio module or submodule
        (
            "src/smolquint/mod.py",
            'import anyio\ndef f() -> object:\n    return getattr(anyio, "run")\n',
            "SC008",
        ),
        (
            "src/smolquint/mod.py",
            (
                "import anyio\n"
                "def f() -> object:\n"
                '    return getattr(anyio.to_thread, "run_sync")\n'
            ),
            "SC008",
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


def test_ast_gate_full_scan_requires_cli_py_while_targeted_scan_works(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full scan fails with SC006 if `src/smolquint/cli.py` is absent; single-file scan passes."""
    gate = _load_gate_module()
    (tmp_path / "src" / "smolquint").mkdir(parents=True)
    (tmp_path / "src" / "smolquint" / "__init__.py").write_text("", encoding="utf-8")
    test_file = tmp_path / "tests" / "test_clean.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")

    # Full scan must require the canonical cli.py file to exist.
    full_rc = gate.main(["--root", str(tmp_path)])
    full_err = capsys.readouterr().err
    assert full_rc == 1
    assert "SC006" in full_err
    assert "src/smolquint/cli.py" in full_err

    # Targeted single-file scan of an unrelated file still passes.
    assert gate.main(["--root", str(tmp_path), str(test_file)]) == 0

    # An `else:` branch of `if False:` is live at runtime and satisfies SC006.
    cli_file = tmp_path / "src" / "smolquint" / "cli.py"
    cli_file.write_text(
        "import anyio\n"
        "async def _noop() -> None:\n"
        "    pass\n"
        "def run() -> None:\n"
        "    if False:\n"
        "        pass\n"
        "    else:\n"
        '        anyio.run(_noop, backend="asyncio")\n',
        encoding="utf-8",
    )
    assert gate.main(["--root", str(tmp_path)]) == 0


def test_ast_gate_legacy_allowlist_mechanism_and_empty_default(tmp_path: Path) -> None:
    """Legacy allowlist starts empty and suppresses only explicitly allowlisted `(path, code)`."""
    gate = _load_gate_module()
    assert gate.LEGACY_ALLOWLIST == {}

    target = tmp_path / "src" / "smolquint" / "legacy.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "import anyio.lowlevel\n"
        "async def f() -> None:\n"
        "    lim = anyio.CapacityLimiter(1)\n"
        "    await anyio.to_thread.run_sync(int, '1', limiter=lim, abandon_on_cancel=True)\n",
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
