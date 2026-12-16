# Copyright 2026 Steven Cutting
"""Tests for scripts/wheel_smoke.py packaging and clean-environment smoke checks."""

import base64
import hashlib
import io
import os
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from git_helpers import run_git
from smolquint.process import AnyioProcessRunner, ProcessRequest, ProcessResult

REPO_ROOT = Path(__file__).resolve().parent.parent
SMOKE_SCRIPT = REPO_ROOT / "scripts" / "wheel_smoke.py"


def _uv_bin() -> str:
    uv = shutil.which("uv")
    assert uv is not None, "uv executable not found on PATH"
    return uv


def _clean_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment without ambient venv or git hook overrides."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
        and k
        not in {
            "VIRTUAL_ENV",
            "PYTHONPATH",
            "COVERAGE_PROCESS_START",
            "COVERAGE_PROCESS_CONFIG",
            "COVERAGE_FILE",
        }
    }
    env["UV_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env


def _base_python() -> str:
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


async def _run_smoke(
    *args: str,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    return await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(sys.executable, str(SMOKE_SCRIPT), *args),
            cwd=REPO_ROOT,
            env=_clean_env(extra=extra_env),
        )
    )


def _repack_wheel(
    source_wheel: Path,
    dest_wheel: Path,
    *,
    replace: dict[str, bytes] | None = None,
    remove: set[str] | None = None,
    add: dict[str, bytes] | None = None,
) -> Path:
    """Copy a wheel while modifying entries and recomputing its RECORD hashes."""
    replace = replace or {}
    remove = remove or set()
    add = add or {}

    record_name: str | None = None
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(source_wheel, "r") as src:
        for info in src.infolist():
            if info.filename.endswith(".dist-info/RECORD"):
                record_name = info.filename
                continue
            if info.filename in remove:
                continue
            entries[info.filename] = replace.get(info.filename, src.read(info.filename))

    assert record_name is not None, f"no RECORD file in {source_wheel}"
    entries.update(add)

    record_lines: list[str] = []
    with zipfile.ZipFile(dest_wheel, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for name, data in sorted(entries.items()):
            dst.writestr(name, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record_lines.append(f"{name},sha256={digest},{len(data)}")
        record_lines.append(f"{record_name},,")
        dst.writestr(record_name, ("\n".join(record_lines) + "\n").encode("utf-8"))

    return dest_wheel


def _repack_sdist(source_sdist: Path, dest_sdist: Path, *, extra_files: dict[str, bytes]) -> Path:
    """Copy a source distribution tarball and inject extra archive members."""
    with (
        tarfile.open(source_sdist, "r:gz") as src,
        tarfile.open(dest_sdist, "w:gz") as dst,
    ):
        members = src.getmembers()
        assert members, f"empty sdist: {source_sdist}"
        root_prefix = members[0].name.split("/", 1)[0]
        for member in members:
            extracted = src.extractfile(member) if member.isfile() else None
            dst.addfile(member, extracted)
        for rel_path, content in sorted(extra_files.items()):
            info = tarfile.TarInfo(name=f"{root_prefix}/{rel_path}")
            info.size = len(content)
            info.mode = 0o644
            dst.addfile(info, io.BytesIO(content))
    return dest_sdist


@pytest.fixture(scope="module")
async def built_dist(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    """Build the wheel and sdist once offline into a temporary directory."""
    dist_dir = tmp_path_factory.mktemp("built-dist")
    proc = await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(
                _uv_bin(),
                "build",
                "--offline",
                "--no-python-downloads",
                "--no-create-gitignore",
                "--python",
                _base_python(),
                "--out-dir",
                str(dist_dir),
            ),
            cwd=REPO_ROOT,
            env=_clean_env(),
        )
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    assert len(wheels) == 1, wheels
    assert len(sdists) == 1, sdists
    return dist_dir, wheels[0], sdists[0]


@pytest.mark.anyio
async def test_smoke_builds_into_fresh_temp_dir_and_leaves_worktree_clean() -> None:
    """Default mode builds into a temp dir, runs offline checks, and writes nothing to repo."""
    dist_in_repo = REPO_ROOT / "dist"
    existed_before = dist_in_repo.exists()

    result = await _run_smoke(
        extra_env={
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "GITHUB_ACTIONS": "true",
            "FORCE_COLOR": "1",
            "PY_COLORS": "1",
            "CLICOLOR_FORCE": "1",
        }
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert dist_in_repo.exists() == existed_before


@pytest.mark.anyio
async def test_smoke_accepts_prebuilt_dist_dir(built_dist: tuple[Path, Path, Path]) -> None:
    """`--dist-dir` smoke-tests an already-built wheel and sdist without rebuilding."""
    dist_dir, wheel, sdist = built_dist
    before_mtimes = {wheel.name: wheel.stat().st_mtime_ns, sdist.name: sdist.stat().st_mtime_ns}

    result = await _run_smoke("--dist-dir", str(dist_dir))

    assert result.returncode == 0, result.stdout + result.stderr
    after_mtimes = {wheel.name: wheel.stat().st_mtime_ns, sdist.name: sdist.stat().st_mtime_ns}
    assert after_mtimes == before_mtimes


@pytest.mark.anyio
async def test_smoke_accepts_explicit_wheel_and_sdist(
    built_dist: tuple[Path, Path, Path],
) -> None:
    """`--wheel` works with or without `--sdist`."""
    _dist_dir, wheel, sdist = built_dist

    both = await _run_smoke("--wheel", str(wheel), "--sdist", str(sdist))
    assert both.returncode == 0, both.stdout + both.stderr

    wheel_only = await _run_smoke("--wheel", str(wheel))
    assert wheel_only.returncode == 0, wheel_only.stdout + wheel_only.stderr


@pytest.mark.anyio
async def test_smoke_rejects_multiple_wheels_or_sdists_in_dist_dir(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A pre-built directory with an extra stale wheel or sdist is rejected."""
    _dist_dir, wheel, sdist = built_dist

    two_wheels = tmp_path / "two-wheels"
    two_wheels.mkdir()
    shutil.copy2(wheel, two_wheels / wheel.name)
    shutil.copy2(wheel, two_wheels / "smolquint-0.0.0.dev0-py3-none-any.whl")
    shutil.copy2(sdist, two_wheels / sdist.name)
    res_wheels = await _run_smoke("--dist-dir", str(two_wheels))
    assert res_wheels.returncode != 0
    assert "wheel_smoke: expected one wheel" in res_wheels.stderr

    two_sdists = tmp_path / "two-sdists"
    two_sdists.mkdir()
    shutil.copy2(wheel, two_sdists / wheel.name)
    shutil.copy2(sdist, two_sdists / sdist.name)
    shutil.copy2(sdist, two_sdists / "smolquint-0.0.0.dev0.tar.gz")
    res_sdists = await _run_smoke("--dist-dir", str(two_sdists))
    assert res_sdists.returncode != 0
    assert "wheel_smoke: expected one sdist" in res_sdists.stderr

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    res_empty = await _run_smoke("--dist-dir", str(empty_dir))
    assert res_empty.returncode != 0
    assert "wheel_smoke: expected one wheel" in res_empty.stderr


@pytest.mark.anyio
async def test_sdist_excludes_tickets_ci_config_and_scratch_files(tmp_path: Path) -> None:
    """Building an sdist from a repo with tickets, .github, and .scratch excludes them all."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", "CHANGELOG.md"):
        shutil.copy2(REPO_ROOT / name, repo / name)
    shutil.copytree(REPO_ROOT / "src", repo / "src")
    shutil.copytree(REPO_ROOT / "tests", repo / "tests")

    # Add realistic tickets, CI config, and scratch files tracked in git.
    (repo / ".scratch" / "bootstrap" / "issues").mkdir(parents=True)
    (repo / ".scratch" / "bootstrap" / "issues" / "99-demo.md").write_text(
        "# demo\n", encoding="utf-8"
    )
    (repo / "tickets").mkdir()
    (repo / "tickets" / "01-demo.md").write_text("# ticket\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")

    await run_git(repo, "init")
    await run_git(repo, "add", ".")
    await run_git(repo, "commit", "-m", "initial")

    out_dir = tmp_path / "dist"
    build_proc = await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(
                _uv_bin(),
                "build",
                "--offline",
                "--no-python-downloads",
                "--sdist",
                "--python",
                _base_python(),
                "--out-dir",
                str(out_dir),
            ),
            cwd=repo,
            env=_clean_env(),
        )
    )
    assert build_proc.returncode == 0, build_proc.stdout + build_proc.stderr
    sdists = sorted(out_dir.glob("*.tar.gz"))
    assert len(sdists) == 1

    with tarfile.open(sdists[0], "r:gz") as archive:
        rel_names = [
            member.name.split("/", 1)[1] for member in archive.getmembers() if "/" in member.name
        ]

    assert "pyproject.toml" in rel_names
    assert "README.md" in rel_names
    assert "LICENSE" in rel_names
    assert "CHANGELOG.md" in rel_names
    assert "src/smolquint/__init__.py" in rel_names
    assert "src/smolquint/py.typed" in rel_names
    for forbidden in (".scratch", "tickets", ".github"):
        leaked = [name for name in rel_names if forbidden in Path(name).parts]
        assert leaked == [], f"sdist leaked {forbidden}: {leaked}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "leaked_path",
    [
        ".scratch/bootstrap/issues/03.md",
        "tickets/03-demo.md",
        ".github/workflows/ci.yml",
    ],
)
async def test_smoke_rejects_sdist_containing_forbidden_files(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
    leaked_path: str,
) -> None:
    """The smoke script fails if an sdist includes scratch files, tickets, or CI config."""
    _dist_dir, wheel, sdist = built_dist
    bad_sdist = _repack_sdist(
        sdist,
        tmp_path / sdist.name,
        extra_files={leaked_path: b"leaked\n"},
    )
    result = await _run_smoke("--wheel", str(wheel), "--sdist", str(bad_sdist))
    assert result.returncode != 0
    assert leaked_path in result.stderr or Path(leaked_path).parts[0] in result.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_broken_wheel_import(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A wheel whose package raises on import fails the smoke test."""
    _dist_dir, wheel, _sdist = built_dist
    broken = _repack_wheel(
        wheel,
        tmp_path / wheel.name,
        replace={"smolquint/__init__.py": b'raise RuntimeError("broken wheel")\n'},
    )
    result = await _run_smoke("--wheel", str(broken))
    assert result.returncode != 0
    assert "broken wheel" in result.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_eager_cli_import(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A wheel that imports typer at top level fails the no-deps API step."""
    _dist_dir, wheel, _sdist = built_dist
    broken = _repack_wheel(
        wheel,
        tmp_path / wheel.name,
        replace={
            "smolquint/__init__.py": (
                b"import typer\n"
                b"from importlib.metadata import version\n"
                b'__version__ = version("smolquint")\n'
                b'__all__ = ["__version__"]\n'
            )
        },
    )
    result = await _run_smoke("--wheel", str(broken))
    assert result.returncode != 0
    assert "typer" in result.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_missing_py_typed(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A wheel missing its py.typed marker fails the smoke test."""
    _dist_dir, wheel, _sdist = built_dist
    broken = _repack_wheel(
        wheel,
        tmp_path / wheel.name,
        remove={"smolquint/py.typed"},
    )
    result = await _run_smoke("--wheel", str(broken))
    assert result.returncode != 0
    assert "py.typed" in result.stderr


@pytest.mark.anyio
async def test_smoke_fails_on_broken_cli_even_with_source_tree_on_pythonpath(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    """A broken wheel CLI fails even when PYTHONPATH points at the healthy source tree."""
    _dist_dir, wheel, _sdist = built_dist
    broken = _repack_wheel(
        wheel,
        tmp_path / wheel.name,
        replace={
            "smolquint/cli.py": (
                b"import sys\n"
                b"def app(*args, **kwargs):\n"
                b'    sys.stderr.write("deliberately broken cli\\n")\n'
                b"    raise SystemExit(1)\n"
            )
        },
    )
    result = await _run_smoke(
        "--wheel",
        str(broken),
        extra_env={"PYTHONPATH": str(REPO_ROOT / "src")},
    )
    assert result.returncode != 0
    assert "deliberately broken cli" in result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("injected_req", "expected_name"),
    [
        ("respx>=0.23.1", "respx"),
        ("pytest-httpx2==1.0.0", "pytest-httpx2"),
    ],
)
async def test_smoke_fails_on_dev_only_requires_dist(
    built_dist: tuple[Path, Path, Path],
    tmp_path: Path,
    injected_req: str,
    expected_name: str,
) -> None:
    """A prebuilt wheel declaring a dev-only Requires-Dist fails wheel_smoke metadata checks."""
    _dist_dir, wheel, _sdist = built_dist
    with zipfile.ZipFile(wheel, "r") as zf:
        metadata_entries = [name for name in zf.namelist() if name.endswith(".dist-info/METADATA")]
        assert len(metadata_entries) == 1, metadata_entries
        metadata_name = metadata_entries[0]
        original_metadata = zf.read(metadata_name)

    header, sep, body = original_metadata.partition(b"\n\n")
    patched_header = header + f"\nRequires-Dist: {injected_req}".encode()
    patched_metadata = patched_header + sep + body

    bad_wheel = _repack_wheel(
        wheel,
        tmp_path / wheel.name,
        replace={metadata_name: patched_metadata},
    )
    result = await _run_smoke("--wheel", str(bad_wheel))
    assert result.returncode != 0, result.stdout + result.stderr
    assert expected_name in result.stderr
