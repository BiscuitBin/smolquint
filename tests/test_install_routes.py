# Copyright 2026 Steven Cutting
"""Offline tests for both installation routes (`uvx` and Python dev dependency) using fakes."""

import gzip
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pytest

from smolquint.pins import Platform
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "fixtures"
NON_PYTHON_FIXTURE = FIXTURES_DIR / "non-python"
PYTHON_DEV_FIXTURE = FIXTURES_DIR / "python-dev"
LIVE_SMOKE_SCRIPT = REPO_ROOT / "scripts" / "live_smoke.py"
DECISIONS_DIR = REPO_ROOT / "docs" / "decisions"

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary for install-route tests\n"
FAKE_QUINT_SHA256 = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()


def _build_fake_evaluator_tar() -> bytes:
    buf = io.BytesIO()
    binary_bytes = b"#!/bin/sh\nexit 0\n"
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        info = tarfile.TarInfo(name="quint_evaluator")
        info.type = tarfile.REGTYPE
        info.mode = 0o755
        info.size = len(binary_bytes)
        tf.addfile(info, io.BytesIO(binary_bytes))
    return buf.getvalue()


FAKE_EVALUATOR_TAR = _build_fake_evaluator_tar()
FAKE_EVALUATOR_SHA256 = hashlib.sha256(FAKE_EVALUATOR_TAR).hexdigest()
POISON_PROXY = "http://127.0.0.1:1"
EXPECTED_TWO_SPECS = 2
EXPECTED_TWO_TOOLS = 2
EXPECTED_TWO_CHECK_CALLS = 2

STRIPPED_ENV_VARS = frozenset(
    {
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "COVERAGE_FILE",
        "COVERAGE_PROCESS_START",
        "COVERAGE_PROCESS_CONFIG",
        "GITHUB_ACTIONS",
        "FORCE_COLOR",
        "CLICOLOR_FORCE",
        "PY_COLORS",
    }
)
PROXY_ENV_NAMES = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy"})

_SITECUSTOMIZE_SOURCE = '''# Copyright 2026 Steven Cutting
"""Test-only sitecustomize hook wiring smolquint.cli._build_runtime to in-memory fakes."""

import atexit
import json
import os
import sys
from pathlib import Path


def _fail_harness(exc: BaseException) -> None:
    sys.stderr.write(f"smolquint fake harness setup failed: {type(exc).__name__}: {exc}\\n")
    sys.stderr.flush()
    os._exit(2)


def _install_fake_runtime_hook() -> None:
    config_raw = os.environ.get("SMOLQUINT_FAKE_HARNESS_CONFIG")
    if not config_raw:
        return

    try:
        import smolquint
        import smolquint.cli as cli_module
        from smolquint.cache import resolve_cache_dir
        from smolquint.fakes import FakeDownloader, FakeProcessRunner
        from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
        from smolquint.process import ProcessRequest, ProcessResult
        from smolquint.workflows import Runtime

        config = json.loads(Path(config_raw).read_text(encoding="utf-8"))
        trace_path = Path(config["trace_path"])
        payload = bytes.fromhex(config["fake_quint_hex"])
        expected_sha = config["fake_quint_sha256"]
        eval_payload = bytes.fromhex(config["fake_evaluator_hex"])
        eval_sha = config["fake_evaluator_sha256"]
        fake_platform = Platform(config["platform"])
        fail_specs = set(config.get("fail_specs", []))

        linux_pin = ArtifactPin(
            name="quint",
            version="0.35.0",
            platform=Platform.LINUX_X86_64,
            url="https://example.invalid/v0.35.0/quint-linux-amd64",
            sha256=expected_sha,
            filename="quint-linux-amd64",
        )
        darwin_pin = ArtifactPin(
            name="quint",
            version="0.35.0",
            platform=Platform.DARWIN_ARM64,
            url="https://example.invalid/v0.35.0/quint-macos-arm64",
            sha256=expected_sha,
            filename="quint-macos-arm64",
        )
        eval_linux = ArtifactPin(
            name="rust-evaluator",
            version="v0.8.0",
            platform=Platform.LINUX_X86_64,
            url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-linux.tar.gz",
            sha256=eval_sha,
            filename="quint_evaluator-linux.tar.gz",
            kind=ArtifactKind.ARCHIVE,
            required_executables=(Path("quint_evaluator"),),
        )
        eval_darwin = ArtifactPin(
            name="rust-evaluator",
            version="v0.8.0",
            platform=Platform.DARWIN_ARM64,
            url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-darwin.tar.gz",
            sha256=eval_sha,
            filename="quint_evaluator-darwin.tar.gz",
            kind=ArtifactKind.ARCHIVE,
            required_executables=(Path("quint_evaluator"),),
        )
        pins = PinSet.create(
            quint_version="0.35.0",
            quint={Platform.LINUX_X86_64: linux_pin, Platform.DARWIN_ARM64: darwin_pin},
            evaluator_version="v0.8.0",
            evaluator={Platform.LINUX_X86_64: eval_linux, Platform.DARWIN_ARM64: eval_darwin},
        )
        if not hasattr(cli_module, "_build_runtime"):
            msg = "smolquint.cli._build_runtime seam not found"
            raise AttributeError(msg)
    except Exception as exc:
        _fail_harness(exc)

    state: dict[str, object] = {
        "downloader": None,
        "runner": None,
    }

    def fake_handler(request: ProcessRequest) -> ProcessResult:
        spec_name = Path(request.argv[-1]).name
        if request.argv[1] == "test":
            for token in request.argv:
                if token.startswith("--out="):
                    out_path = Path(token.removeprefix("--out="))
                    out_path.write_text(
                        json.dumps(
                            {
                                "stage": "testing",
                                "passed": ["incrementTest"],
                                "failed": [],
                                "ignored": [],
                            }
                        ),
                        encoding="utf-8",
                    )
                    break
            return ProcessResult(returncode=0, stdout="", stderr="")
        if spec_name in fail_specs:
            return ProcessResult(
                returncode=1,
                stdout="",
                stderr=f"Error [QNT000]: fake typecheck failure in {spec_name}\\n",
            )
        return ProcessResult(returncode=0, stdout="", stderr="")

    def fake_build_runtime() -> Runtime:
        pin = pins.quint_for(fake_platform)
        eval_pin = pins.evaluator_for(fake_platform)
        downloader = FakeDownloader(payloads={pin.url: payload, eval_pin.url: eval_payload})
        runner = FakeProcessRunner(fake_handler)
        state["downloader"] = downloader
        state["runner"] = runner
        return Runtime(
            platform=fake_platform,
            cache_dir=resolve_cache_dir(),
            downloader=downloader,
            process_runner=runner,
            pins=pins,
        )

    cli_module._build_runtime = fake_build_runtime

    def _record_trace() -> None:
        downloader = state["downloader"]
        runner = state["runner"]
        download_urls = (
            [call.url for call in downloader.calls]
            if isinstance(downloader, FakeDownloader)
            else []
        )
        recorded_calls: list[ProcessRequest] = (
            list(runner.calls) if isinstance(runner, FakeProcessRunner) else []
        )
        process_calls = [
            {
                "argv": list(call.argv),
                "cwd": str(call.cwd) if call.cwd is not None else None,
                "env_keys": sorted(call.env) if call.env is not None else [],
            }
            for call in recorded_calls
        ]
        record = {
            "smolquint_file": str(Path(smolquint.__file__).resolve()),
            "sys_prefix": str(Path(sys.prefix).resolve()),
            "download_urls": download_urls,
            "process_calls": process_calls,
        }
        with trace_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\\n")

    atexit.register(_record_trace)


_install_fake_runtime_hook()
'''


@dataclass(frozen=True)
class _FakeHarness:
    """Temporary `sitecustomize.py` harness files for out-of-process fake seam tests."""

    harness_dir: Path
    config_path: Path
    trace_path: Path
    cache_dir: Path

    def env(self, *, project: Path | None = None) -> dict[str, str]:
        """Build the offline subprocess environment wired to this harness and cache."""
        extra: dict[str, str] = {
            "SMOLQUINT_CACHE_DIR": str(self.cache_dir),
            "PYTHONPATH": str(self.harness_dir),
            "SMOLQUINT_FAKE_HARNESS_CONFIG": str(self.config_path),
        }
        if project is not None:
            extra["UV_PROJECT"] = str(project)
            extra["UV_PROJECT_ENVIRONMENT"] = str(project / ".venv")
        return _offline_env(extra=extra)

    def read_traces(self) -> list[dict[str, Any]]:
        """Read all recorded JSONL invocation traces emitted so far."""
        if not self.trace_path.is_file():
            return []
        lines = [line for line in self.trace_path.read_text(encoding="utf-8").splitlines() if line]
        return [json.loads(line) for line in lines]


def _tool_bin(name: str) -> str:
    """Resolve an executable on PATH or fail clearly."""
    resolved = shutil.which(name)
    assert resolved is not None, f"{name} executable not found on PATH"
    return resolved


def _base_python() -> str:
    """Return the base Python interpreter matching the active test environment."""
    resolved = Path(sys.executable).resolve()
    prefix = Path(sys.prefix).resolve()
    if not resolved.is_relative_to(prefix):
        return str(resolved)
    candidate = (
        Path(sys.base_prefix) / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    )
    if candidate.is_file():
        return str(candidate)
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def _offline_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build an offline subprocess environment with poisoned proxies and plain CLI output."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in STRIPPED_ENV_VARS and k.lower() not in PROXY_ENV_NAMES
    }
    env["UV_OFFLINE"] = "1"
    env["NO_COLOR"] = "1"
    env["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"
    env["COLUMNS"] = "200"
    env["TERMINAL_WIDTH"] = "200"
    for proxy_var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        env[proxy_var] = POISON_PROXY
    if extra:
        env.update(extra)
    return env


def _write_fake_harness(
    base_dir: Path,
    *,
    cache_dir: Path,
    platform: Platform = Platform.LINUX_X86_64,
    fail_specs: Sequence[str] = ("type_err.qnt",),
) -> _FakeHarness:
    """Write a temporary `sitecustomize.py` fake-seam harness outside the repository."""
    harness_dir = base_dir / "fake-harness"
    harness_dir.mkdir(exist_ok=True)
    (harness_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE_SOURCE, encoding="utf-8")

    trace_path = base_dir / "trace.jsonl"
    config_path = base_dir / "harness-config.json"
    config_path.write_text(
        json.dumps(
            {
                "trace_path": str(trace_path),
                "fake_quint_hex": FAKE_QUINT_BYTES.hex(),
                "fake_quint_sha256": FAKE_QUINT_SHA256,
                "fake_evaluator_hex": FAKE_EVALUATOR_TAR.hex(),
                "fake_evaluator_sha256": FAKE_EVALUATOR_SHA256,
                "platform": platform.value,
                "fail_specs": list(fail_specs),
            }
        ),
        encoding="utf-8",
    )
    return _FakeHarness(
        harness_dir=harness_dir,
        config_path=config_path,
        trace_path=trace_path,
        cache_dir=cache_dir,
    )


async def _run_cmd(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> ProcessResult:
    """Run a command without a shell and capture stdout/stderr."""
    return await AnyioProcessRunner().run(
        ProcessRequest(
            argv=tuple(cmd),
            cwd=cwd,
            env=env,
        )
    )


def _uvx_cmd(wheel_path: Path, *smolquint_args: str) -> list[str]:
    """Construct an offline isolated `uvx` invocation using the locally built wheel."""
    return [
        _tool_bin("uvx"),
        "--offline",
        "--no-python-downloads",
        "--isolated",
        "--no-config",
        "--python",
        _base_python(),
        "--from",
        str(wheel_path),
        "smolquint",
        *smolquint_args,
    ]


def _uv_run_cmd(project: Path, *smolquint_args: str) -> list[str]:
    """Construct an offline `uv run` invocation pinned to a synced Python fixture project."""
    return [
        _tool_bin("uv"),
        "run",
        "--offline",
        "--no-python-downloads",
        "--no-sync",
        "--project",
        str(project),
        "smolquint",
        *smolquint_args,
    ]


def _pin_local_wheel_source(project: Path, wheel_path: Path) -> None:
    """Pin `[tool.uv.sources]` in a temporary fixture copy to the exact local wheel."""
    wheel_str = json.dumps(str(wheel_path.resolve()))
    with (project / "pyproject.toml").open("a", encoding="utf-8") as fh:
        fh.write(f"\n[tool.uv.sources]\nsmolquint = {{ path = {wheel_str} }}\n")


def _resolve_path(path: Path | str) -> Path:
    """Resolve a local path synchronously for pure path-containment assertions."""
    return Path(path).resolve()


async def _assert_direct_url_points_at_wheel(project_venv: Path, expected_wheel: Path) -> None:
    """Assert the installed `smolquint` `direct_url.json` points at `expected_wheel`."""
    probe = await _run_cmd(
        [
            str(project_venv / "bin" / "python"),
            "-I",
            "-c",
            (
                "import importlib.metadata; "
                "print(importlib.metadata.distribution('smolquint').read_text('direct_url.json'))"
            ),
        ],
        cwd=project_venv.parent,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    raw_text = probe.stdout.strip()
    assert raw_text
    assert raw_text != "None", "installed smolquint distribution is missing direct_url.json"
    payload = json.loads(raw_text)
    url = payload["url"]
    parsed = urlparse(url)
    assert parsed.scheme == "file", f"expected file:// direct_url, got {url!r}"
    assert _resolve_path(unquote(parsed.path)) == _resolve_path(expected_wheel)


async def _sync_python_dev_fixture(project: Path, wheel_path: Path) -> Path:
    """Pin `[tool.uv.sources]` to `wheel_path`, sync offline, and verify `direct_url.json`."""
    _pin_local_wheel_source(project, wheel_path)
    project_venv = project / ".venv"
    sync_proc = await _run_cmd(
        [
            _tool_bin("uv"),
            "sync",
            "--offline",
            "--no-python-downloads",
            "--project",
            str(project),
            "--python",
            _base_python(),
        ],
        cwd=project,
        env=_offline_env(
            extra={
                "UV_PROJECT": str(project),
                "UV_PROJECT_ENVIRONMENT": str(project_venv),
            }
        ),
    )
    assert sync_proc.returncode == 0, sync_proc.stdout + sync_proc.stderr
    resolved_venv = project_venv.resolve()
    assert resolved_venv.is_dir()
    await _assert_direct_url_points_at_wheel(resolved_venv, wheel_path)
    return resolved_venv


@pytest.fixture(scope="module")
async def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Build the local smolquint wheel once offline into a temporary directory."""
    dist_dir = tmp_path_factory.mktemp("install-route-dist")
    proc = await _run_cmd(
        [
            _tool_bin("uv"),
            "build",
            "--offline",
            "--no-python-downloads",
            "--no-create-gitignore",
            "--wheel",
            "--python",
            _base_python(),
            "--out-dir",
            str(dist_dir),
        ],
        cwd=REPO_ROOT,
        env=_offline_env(),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    wheels = sorted(dist_dir.glob("*.whl"))
    assert len(wheels) == 1, wheels
    return dist_dir, wheels[0].resolve()


def test_non_python_fixture_has_no_python_manifest_or_smolquint_config() -> None:
    """`fixtures/non-python` is a non-Python project with no Python manifest or smolquint.toml."""
    assert NON_PYTHON_FIXTURE.is_dir()
    assert (NON_PYTHON_FIXTURE / "README.md").is_file()
    for forbidden in (
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
        "uv.lock",
        "smolquint.toml",
    ):
        assert not (NON_PYTHON_FIXTURE / forbidden).exists(), forbidden


def test_python_dev_fixture_declares_smolquint_dev_dependency_without_smolquint_config() -> None:
    """`fixtures/python-dev` declares `smolquint` under `[dependency-groups].dev`."""
    pyproject_path = PYTHON_DEV_FIXTURE / "pyproject.toml"
    assert pyproject_path.is_file()
    assert not (PYTHON_DEV_FIXTURE / "smolquint.toml").exists()

    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    dev_deps = data["dependency-groups"]["dev"]
    assert "smolquint" in dev_deps


def _snapshot_project_files(project: Path, *, ignore_venv: bool = False) -> list[Path]:
    """Return sorted relative file paths under `project`, optionally excluding `.venv`."""
    return sorted(
        p.relative_to(project)
        for p in project.rglob("*")
        if not ignore_venv or ".venv" not in p.relative_to(project).parts
    )


async def _exercise_init_and_check_route(
    *,
    invoke: Sequence[str],
    project: Path,
    harness: _FakeHarness,
    ignore_venv: bool = False,
) -> list[dict[str, Any]]:
    """Run init, overwrite refusal, cold/warm check, and failing-spec check; return traces."""
    env = harness.env(project=project if ignore_venv else None)
    init_proc = await _run_cmd([*invoke, "init"], cwd=project, env=env)
    assert init_proc.returncode == 0, init_proc.stdout + init_proc.stderr
    assert "Created smolquint.toml" in init_proc.stdout
    assert "Created specs/counter.qnt" in init_proc.stdout
    assert (project / "smolquint.toml").is_file()
    assert (project / "specs" / "counter.qnt").is_file()

    second_init = await _run_cmd([*invoke, "init"], cwd=project, env=env)
    assert second_init.returncode == 1
    assert "already exists" in second_init.stderr

    before_files = _snapshot_project_files(project, ignore_venv=ignore_venv)

    cold_check = await _run_cmd([*invoke, "check"], cwd=project, env=env)
    assert cold_check.returncode == 0, cold_check.stdout + cold_check.stderr
    assert "PASS specs/counter.qnt" in cold_check.stdout
    assert "1 passed, 0 failed" in cold_check.stdout
    assert _snapshot_project_files(project, ignore_venv=ignore_venv) == before_files
    assert len([p for p in harness.cache_dir.rglob("quint") if p.is_file()]) == 1

    warm_check = await _run_cmd([*invoke, "check"], cwd=project, env=env)
    assert warm_check.returncode == 0, warm_check.stdout + warm_check.stderr
    assert "PASS specs/counter.qnt" in warm_check.stdout

    (project / "specs" / "type_err.qnt").write_text("module type_err {}\n", encoding="utf-8")
    (project / "smolquint.toml").write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt", "specs/type_err.qnt"]\n',
        encoding="utf-8",
    )
    fail_check = await _run_cmd([*invoke, "check"], cwd=project, env=env)
    assert fail_check.returncode == 1
    assert "PASS specs/counter.qnt" in fail_check.stdout
    assert "FAIL specs/type_err.qnt" in fail_check.stderr
    assert "fake typecheck failure in type_err.qnt" in fail_check.stderr

    traces = harness.read_traces()
    expected_invocations = 5
    assert len(traces) == expected_invocations
    cold_trace, warm_trace, fail_trace = traces[2], traces[3], traces[4]
    assert len(cold_trace["download_urls"]) == EXPECTED_TWO_TOOLS
    assert len(cold_trace["process_calls"]) == EXPECTED_TWO_CHECK_CALLS
    cold_call = cold_trace["process_calls"][0]
    assert Path(cold_call["argv"][0]).is_relative_to(harness.cache_dir.resolve())
    assert cold_call["argv"][1] == "typecheck"
    assert cold_call["argv"][2] == str((project / "specs" / "counter.qnt").resolve())
    assert cold_call["env_keys"] == ["HOME", "PATH", "QUINT_HOME", "TMPDIR"]
    assert cold_trace["process_calls"][1]["argv"][1] == "test"

    assert warm_trace["download_urls"] == []
    assert len(warm_trace["process_calls"]) == EXPECTED_TWO_CHECK_CALLS

    assert fail_trace["download_urls"] == []
    assert len(fail_trace["process_calls"]) == EXPECTED_TWO_SPECS
    return traces


@pytest.mark.anyio
async def test_non_python_fixture_runs_init_and_check_through_uvx_offline_against_fakes(
    built_wheel: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Non-Python fixture runs `init` and `check` via `uvx` + local wheel offline using fakes."""
    _dist_dir, wheel_path = built_wheel
    project = tmp_path / "non-python"
    shutil.copytree(NON_PYTHON_FIXTURE, project)
    harness = _write_fake_harness(tmp_path, cache_dir=tmp_path / "user-cache")

    traces = await _exercise_init_and_check_route(
        invoke=_uvx_cmd(wheel_path),
        project=project,
        harness=harness,
    )
    for absent in ("pyproject.toml", ".venv", "uv.lock"):
        assert not (project / absent).exists(), f"uvx created unexpected {absent}"
    for entry in traces:
        smolquint_file = _resolve_path(entry["smolquint_file"])
        assert not smolquint_file.is_relative_to(_resolve_path(REPO_ROOT))
        assert not smolquint_file.is_relative_to(_resolve_path(project))


@pytest.mark.anyio
async def test_python_dev_fixture_runs_init_and_check_offline_against_fakes(
    built_wheel: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Python fixture with `smolquint` dev dependency runs `init` and `check` offline via fakes."""
    _dist_dir, wheel_path = built_wheel
    project = tmp_path / "python-dev"
    shutil.copytree(PYTHON_DEV_FIXTURE, project)
    harness = _write_fake_harness(tmp_path, cache_dir=tmp_path / "user-cache")

    project_venv = await _sync_python_dev_fixture(project, wheel_path)

    traces = await _exercise_init_and_check_route(
        invoke=_uv_run_cmd(project),
        project=project,
        harness=harness,
        ignore_venv=True,
    )
    for entry in traces:
        smolquint_file = _resolve_path(entry["smolquint_file"])
        assert not smolquint_file.is_relative_to(_resolve_path(REPO_ROOT))
        assert smolquint_file.is_relative_to(project_venv)


@pytest.mark.anyio
async def test_both_install_routes_share_per_user_cache(
    built_wheel: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Quint and evaluator cached by `uvx` are reused with zero downloads by a dev-dep project."""
    _dist_dir, wheel_path = built_wheel
    non_python = tmp_path / "non-python"
    python_dev = tmp_path / "python-dev"
    shutil.copytree(NON_PYTHON_FIXTURE, non_python)
    shutil.copytree(PYTHON_DEV_FIXTURE, python_dev)

    harness = _write_fake_harness(tmp_path, cache_dir=tmp_path / "shared-user-cache")
    uvx_env = harness.env()

    assert (
        await _run_cmd(_uvx_cmd(wheel_path, "init"), cwd=non_python, env=uvx_env)
    ).returncode == 0
    uvx_check = await _run_cmd(_uvx_cmd(wheel_path, "check"), cwd=non_python, env=uvx_env)
    assert uvx_check.returncode == 0, uvx_check.stdout + uvx_check.stderr

    await _sync_python_dev_fixture(python_dev, wheel_path)
    dev_env = harness.env(project=python_dev)

    assert (
        await _run_cmd(_uv_run_cmd(python_dev, "init"), cwd=python_dev, env=dev_env)
    ).returncode == 0
    dev_check = await _run_cmd(_uv_run_cmd(python_dev, "check"), cwd=python_dev, env=dev_env)
    assert dev_check.returncode == 0, dev_check.stdout + dev_check.stderr

    traces = harness.read_traces()
    uvx_check_trace = traces[1]
    dev_check_trace = traces[3]
    assert len(uvx_check_trace["download_urls"]) == EXPECTED_TWO_TOOLS
    assert dev_check_trace["download_urls"] == []
    assert (
        uvx_check_trace["process_calls"][0]["argv"][0]
        == (dev_check_trace["process_calls"][0]["argv"][0])
    )


def test_docs_show_both_install_routes_including_pipx_and_same_commands() -> None:
    """README.md shows `uvx`/`pipx` and Python dev-dependency routes with the same commands."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert "uvx smolquint init" in readme
    assert "uvx smolquint check" in readme
    assert "pipx run smolquint init" in readme
    assert "pipx run smolquint check" in readme
    assert "uv add --dev smolquint" in readme
    assert "uv run smolquint init" in readme
    assert "uv run smolquint check" in readme


def test_decision_0017_exists_and_is_indexed() -> None:
    """Decision record 0017 exists and is listed in docs/decisions/README.md."""
    filename = "0017-dual-install-routes-and-fixture-testing.md"
    assert (DECISIONS_DIR / filename).is_file(), f"missing {filename}"
    index = (DECISIONS_DIR / "README.md").read_text(encoding="utf-8")
    assert filename in index


def test_live_smoke_covers_both_install_route_fixtures() -> None:
    """`scripts/live_smoke.py` pins the wheel via `[tool.uv.sources]` and checks direct_url."""
    script_text = LIVE_SMOKE_SCRIPT.read_text(encoding="utf-8")
    assert "non-python" in script_text
    assert "python-dev" in script_text
    assert "uvx" in script_text
    assert "--from" in script_text
    assert "[tool.uv.sources]" in script_text
    assert "direct_url.json" in script_text
    assert "UV_PROJECT_ENVIRONMENT" in script_text
    assert "--find-links" not in script_text


def test_initialize_sh_resolves_python_via_uv_run_and_isolates_fixture_env() -> None:
    """`scripts/initialize.sh` resolves Python via `uv run`, pins wheel source, and clears env."""
    script_text = (REPO_ROOT / "scripts" / "initialize.sh").read_text(encoding="utf-8")
    assert ".venv/bin/python" not in script_text
    assert "uv run --frozen --no-sync python" in script_text
    assert "[tool.uv.sources]" in script_text
    assert "UV_PROJECT_ENVIRONMENT" in script_text
    assert "unset UV_PROJECT UV_PROJECT_ENVIRONMENT" in script_text
    assert "--find-links" not in script_text


@pytest.mark.anyio
async def test_fake_harness_uses_explicit_platform_without_host_detection(
    built_wheel: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Harness uses its configured fake platform instead of calling host platform detection."""
    _dist_dir, wheel_path = built_wheel
    assert "detect_platform" not in _SITECUSTOMIZE_SOURCE

    project = tmp_path / "non-python-darwin-fake"
    shutil.copytree(NON_PYTHON_FIXTURE, project)
    harness = _write_fake_harness(tmp_path, cache_dir=tmp_path / "user-cache")
    config = json.loads(harness.config_path.read_text(encoding="utf-8"))
    config["platform"] = "darwin-arm64"
    harness.config_path.write_text(json.dumps(config), encoding="utf-8")

    env = harness.env()
    assert (await _run_cmd(_uvx_cmd(wheel_path, "init"), cwd=project, env=env)).returncode == 0
    check_proc = await _run_cmd(_uvx_cmd(wheel_path, "check"), cwd=project, env=env)
    assert check_proc.returncode == 0, check_proc.stdout + check_proc.stderr

    traces = harness.read_traces()
    quint_argv0 = traces[1]["process_calls"][0]["argv"][0]
    assert "/darwin-arm64/" in quint_argv0


@pytest.mark.anyio
async def test_fake_harness_exits_with_diagnostic_on_setup_failure(
    built_wheel: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """When harness config is set, any setup/import error exits before the CLI runs."""
    _dist_dir, wheel_path = built_wheel
    harness = _write_fake_harness(tmp_path, cache_dir=tmp_path / "user-cache")

    # 1) Missing smolquint package in child interpreter: must exit non-zero before script runs.
    missing_pkg_env = _offline_env(
        extra={
            "PYTHONPATH": str(harness.harness_dir),
            "SMOLQUINT_FAKE_HARNESS_CONFIG": str(harness.config_path),
        }
    )
    import_err_proc = await _run_cmd(
        [_base_python(), "-c", 'print("CLI_SHOULD_NOT_RUN")'],
        cwd=tmp_path,
        env=missing_pkg_env,
    )
    assert import_err_proc.returncode != 0
    assert "CLI_SHOULD_NOT_RUN" not in import_err_proc.stdout
    assert "smolquint fake harness setup failed" in import_err_proc.stderr
    assert "ModuleNotFoundError" in import_err_proc.stderr

    # 2) Missing config file: must exit non-zero before smolquint CLI runs.
    missing_cfg_env = _offline_env(
        extra={
            "PYTHONPATH": str(harness.harness_dir),
            "SMOLQUINT_FAKE_HARNESS_CONFIG": str(tmp_path / "does-not-exist.json"),
        }
    )
    cfg_err_proc = await _run_cmd(
        _uvx_cmd(wheel_path, "--version"),
        cwd=tmp_path,
        env=missing_cfg_env,
    )
    assert cfg_err_proc.returncode != 0
    assert cfg_err_proc.stdout == ""
    assert "smolquint fake harness setup failed" in cfg_err_proc.stderr


@pytest.mark.anyio
async def test_fixture_sync_and_run_ignore_ambient_uv_project_env(
    built_wheel: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient `UV_PROJECT` and `UV_PROJECT_ENVIRONMENT` cannot leak into fixture runs."""
    decoy_project = tmp_path / "decoy-project"
    decoy_venv = tmp_path / "decoy-venv"
    decoy_project.mkdir()
    monkeypatch.setenv("UV_PROJECT", str(decoy_project))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(decoy_venv))

    env = _offline_env()
    assert "UV_PROJECT" not in env
    assert "UV_PROJECT_ENVIRONMENT" not in env

    # Verify the python-dev fixture runs cleanly and never touches decoy paths.
    await test_python_dev_fixture_runs_init_and_check_offline_against_fakes(
        built_wheel,
        tmp_path / "run",
    )
    assert not decoy_venv.exists()
    assert list(decoy_project.iterdir()) == []
