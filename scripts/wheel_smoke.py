# Copyright 2026 Steven Cutting
"""Build and smoke-test the smolquint wheel and source distribution offline.

By default, builds the sdist and wheel into a fresh temporary directory outside
the repository worktree so stale artifacts can never be picked up and nothing
is written to the worktree. Pre-built distributions can also be validated via
`--dist-dir DIR` or `--wheel PATH [--sdist PATH]` (for example in release
workflows that publish the exact files that were smoke-tested).
"""

import argparse
import importlib.abc
import importlib.metadata
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

REQUIRED_SDIST_FILES = frozenset(
    {
        "PKG-INFO",
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "CHANGELOG.md",
        "src/smolquint/__init__.py",
        "src/smolquint/__main__.py",
        "src/smolquint/cli.py",
        "src/smolquint/py.typed",
    }
)
ALLOWED_SDIST_TOP_LEVEL = frozenset(
    {
        ".gitignore",
        "PKG-INFO",
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "CHANGELOG.md",
        "src",
        "tests",
    }
)
FORBIDDEN_SDIST_PARTS = frozenset(
    {
        ".scratch",
        "ai_tmp",
        "tickets",
        ".github",
        ".git",
        ".venv",
        "__pycache__",
        ".DS_Store",
    }
)
REQUIRED_PACKAGE_FILES = frozenset(
    {
        "smolquint/__init__.py",
        "smolquint/__main__.py",
        "smolquint/cli.py",
        "smolquint/py.typed",
    }
)
DEV_ONLY_MODULES = (
    "alliumpy",
    "pytest",
    "mypy",
    "ruff",
    "coverage",
    "trio",
    "respx",
    "pytest_httpx2",
)
STRIPPED_ENV_VARS = frozenset(
    {
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "COVERAGE_FILE",
        "COVERAGE_PROCESS_START",
        "COVERAGE_PROCESS_CONFIG",
    }
)


class _SmokeError(Exception):
    """Raised when a packaging or clean-environment smoke assertion fails."""


@dataclass(frozen=True)
class _SmokeContext:
    """Shared offline runtime settings for one smoke-test run."""

    uv_bin: str
    base_python: str
    repo_root: Path
    tmp_dir: Path
    env: dict[str, str]


class _NonStdlibImportRecorder(importlib.abc.MetaPathFinder):
    """Record every import attempt outside `smolquint` and the Python standard library."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> None:
        del path, target
        top = fullname.partition(".")[0]
        if top != "smolquint" and top not in sys.stdlib_module_names:
            self.seen.append(fullname)


def _fail(message: str) -> int:
    sys.stderr.write(f"wheel_smoke: {message}\n")
    return 1


def _base_python() -> str:
    """Return the base Python interpreter matching the active environment."""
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


def _clean_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an offline subprocess environment free of ambient path overrides."""
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV_VARS}
    env["UV_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env


def _run(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _format_cmd_failure(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout).strip()
    return f"{label} failed (exit {proc.returncode}): {detail}"


def _read_sdist_members(sdist_path: Path) -> tuple[set[str], set[str]]:
    """Read an sdist archive and return its top-level prefixes and relative member paths."""
    if not sdist_path.is_file() or not sdist_path.name.endswith(".tar.gz"):
        msg = f"invalid sdist path: {sdist_path}"
        raise _SmokeError(msg)

    try:
        with tarfile.open(sdist_path, "r:gz") as archive:
            members = archive.getmembers()
    except (OSError, tarfile.TarError) as exc:
        msg = f"cannot read sdist {sdist_path}: {exc}"
        raise _SmokeError(msg) from exc

    if not members:
        msg = f"sdist is empty: {sdist_path}"
        raise _SmokeError(msg)

    prefixes: set[str] = set()
    rel_paths: set[str] = set()
    for member in members:
        raw = member.name.strip("/")
        if not raw:
            continue
        parts = Path(raw).parts
        if member.name.startswith("/") or ".." in parts:
            msg = f"sdist contains unsafe path: {member.name!r}"
            raise _SmokeError(msg)
        prefixes.add(parts[0])
        if len(parts) > 1:
            rel_paths.add("/".join(parts[1:]))
    return prefixes, rel_paths


def _validate_sdist(sdist_path: Path) -> None:
    """Validate that the sdist archive contains required files and omits forbidden ones."""
    prefixes, rel_paths = _read_sdist_members(sdist_path)
    if len(prefixes) != 1 or not next(iter(prefixes)).startswith("smolquint-"):
        msg = f"sdist top-level directory must be 'smolquint-<version>', found: {sorted(prefixes)}"
        raise _SmokeError(msg)

    missing = sorted(REQUIRED_SDIST_FILES - rel_paths)
    if missing:
        msg = f"sdist is missing required files: {missing}"
        raise _SmokeError(msg)

    unexpected: list[str] = []
    forbidden: list[str] = []
    for rel in sorted(rel_paths):
        parts = Path(rel).parts
        if parts[0] not in ALLOWED_SDIST_TOP_LEVEL:
            unexpected.append(rel)
        if (
            any(part in FORBIDDEN_SDIST_PARTS for part in parts)
            or any(part == ".coverage" or part.startswith(".coverage.") for part in parts)
            or rel.endswith((".pyc", ".pyo"))
        ):
            forbidden.append(rel)

    if forbidden:
        msg = f"sdist contains forbidden files: {forbidden}"
        raise _SmokeError(msg)
    if unexpected:
        msg = f"sdist contains unexpected files outside allowlist: {unexpected}"
        raise _SmokeError(msg)


def _check_package_location(package_file: str | None, venv_dir: Path, repo_root: Path) -> None:
    """Confirm `smolquint` was imported from the clean venv, not the source tree."""
    if package_file is None:
        msg = "smolquint.__file__ is None"
        raise _SmokeError(msg)
    resolved = Path(package_file).resolve()
    venv_resolved = venv_dir.resolve()
    repo_resolved = repo_root.resolve()
    if resolved.is_relative_to(repo_resolved):
        msg = f"smolquint imported from source tree: {resolved}"
        raise _SmokeError(msg)
    if not resolved.is_relative_to(venv_resolved):
        msg = f"smolquint imported from outside clean venv ({venv_resolved}): {resolved}"
        raise _SmokeError(msg)


def _classify_installed_files(
    version: str,
    expected_script: Path,
) -> tuple[bool, bool, set[str], list[str]]:
    """Partition installed distribution files into script, license, package, and stray entries."""
    recorded = importlib.metadata.files("smolquint")
    if not recorded:
        msg = "no installed files recorded for smolquint"
        raise _SmokeError(msg)

    dist_info = f"smolquint-{version}.dist-info/"
    script_found = False
    license_found = False
    package_files: set[str] = set()
    stray_files: list[str] = []

    for entry in recorded:
        posix = entry.as_posix()
        if Path(str(entry.locate())).resolve() == expected_script:
            script_found = True
        elif posix.startswith(dist_info):
            if posix == f"{dist_info}licenses/LICENSE":
                license_found = True
        elif posix.startswith("smolquint/"):
            package_files.add(posix)
        else:
            stray_files.append(posix)

    return script_found, license_found, package_files, stray_files


def _check_installed_files(version: str) -> None:
    """Verify the wheel installed the package files, license, and console script only."""
    expected_script = (Path(sys.executable).parent / "smolquint").resolve()
    script_found, license_found, package_files, stray_files = _classify_installed_files(
        version, expected_script
    )
    if not script_found:
        msg = f"console script {expected_script} is not recorded in distribution files"
        raise _SmokeError(msg)
    if not license_found:
        msg = f"missing license file smolquint-{version}.dist-info/licenses/LICENSE in wheel"
        raise _SmokeError(msg)
    missing_pkg = sorted(REQUIRED_PACKAGE_FILES - package_files)
    if missing_pkg:
        msg = f"wheel is missing required package files: {missing_pkg}"
        raise _SmokeError(msg)
    if stray_files:
        msg = f"wheel installed unexpected files outside smolquint/: {sorted(stray_files)}"
        raise _SmokeError(msg)


_REQ_DIST_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize_dist_name(name: str) -> str:
    """Normalize a Python distribution or module name according to PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _check_requires_dist(metadata: importlib.metadata.PackageMetadata) -> None:
    """Reject any wheel METADATA Requires-Dist naming a dev-only distribution."""
    forbidden = frozenset(_normalize_dist_name(mod) for mod in DEV_ONLY_MODULES)
    for req in metadata.get_all("Requires-Dist") or []:
        match = _REQ_DIST_NAME_RE.match(req)
        if match is None:
            msg = f"malformed Requires-Dist in wheel metadata: {req!r}"
            raise _SmokeError(msg)
        if _normalize_dist_name(match.group(1)) in forbidden:
            msg = f"wheel metadata declares dev-only Requires-Dist: {req!r}"
            raise _SmokeError(msg)


def _check_installed_metadata() -> None:
    """Verify core metadata, Requires-Dist, and console script entry point on the wheel."""
    metadata = importlib.metadata.metadata("smolquint")
    if metadata["Requires-Python"] != ">=3.11":
        msg = f"Requires-Python is {metadata['Requires-Python']!r}, expected '>=3.11'"
        raise _SmokeError(msg)
    if metadata["License-Expression"] != "Apache-2.0":
        msg = f"License-Expression is {metadata['License-Expression']!r}, expected 'Apache-2.0'"
        raise _SmokeError(msg)
    classifiers = metadata.get_all("Classifier") or []
    if "Typing :: Typed" not in classifiers:
        msg = "classifier 'Typing :: Typed' is missing from wheel metadata"
        raise _SmokeError(msg)
    _check_requires_dist(metadata)
    entry_points = sorted(
        (ep.group, ep.name, ep.value)
        for ep in importlib.metadata.distribution("smolquint").entry_points
    )
    if entry_points != [("console_scripts", "smolquint", "smolquint.cli:app")]:
        msg = f"unexpected entry points: {entry_points!r}"
        raise _SmokeError(msg)


def _run_api_checks(venv_dir: Path, repo_root: Path) -> str:
    """Run all no-deps API assertions and return the verified package version."""
    recorder = _NonStdlibImportRecorder()
    sys.meta_path.insert(0, recorder)
    try:
        import smolquint  # noqa: PLC0415  Import must happen after installing the recorder.
    except Exception as exc:
        msg = f"import smolquint failed ({exc}); attempted {sorted(set(recorder.seen))}"
        raise _SmokeError(msg) from exc
    finally:
        sys.meta_path.remove(recorder)

    if recorder.seen:
        attempted = sorted(set(recorder.seen))
        msg = f"import smolquint attempted non-stdlib imports: {attempted}"
        raise _SmokeError(msg)
    if importlib.util.find_spec("typer") is not None:
        msg = "typer is importable; wheel-only step must have no runtime dependencies"
        raise _SmokeError(msg)

    _check_package_location(smolquint.__file__, venv_dir, repo_root)

    expected_version = importlib.metadata.version("smolquint")
    if not expected_version or smolquint.__version__ != expected_version:
        msg = (
            f"smolquint.__version__ is {smolquint.__version__!r}, "
            f"metadata says {expected_version!r}"
        )
        raise _SmokeError(msg)
    if getattr(smolquint, "__all__", None) != ["__version__"]:
        msg = f"smolquint.__all__ is {getattr(smolquint, '__all__', None)!r}"
        raise _SmokeError(msg)

    _check_installed_files(expected_version)
    _check_installed_metadata()
    return expected_version


def _probe_api(venv_dir: Path, repo_root: Path) -> int:
    """Verify the wheel-only install imports cleanly without runtime dependencies."""
    try:
        version = _run_api_checks(venv_dir, repo_root)
    except _SmokeError as exc:
        return _fail(str(exc))

    sys.stdout.write(
        f"wheel_smoke api: smolquint {version} imported from clean venv "
        "with no CLI imports and valid metadata\n"
    )
    return 0


def _check_no_repo_pth(venv_dir: Path, repo_root: Path) -> None:
    """Ensure no .pth file in the clean venv points back into the repository."""
    repo_paths = {str(repo_root), str(repo_root.resolve())}
    for pth in venv_dir.rglob("*.pth"):
        content = pth.read_text(encoding="utf-8", errors="replace")
        if any(target in content for target in repo_paths):
            msg = f"clean venv .pth file {pth} references repository root {repo_root}"
            raise _SmokeError(msg)


def _assert_cli_exact(
    cmd: Sequence[str],
    *,
    label: str,
    expected_stdout: str,
    cwd: Path,
    env: dict[str, str],
) -> None:
    proc = _run(cmd, cwd=cwd, env=env)
    if proc.returncode != 0:
        raise _SmokeError(_format_cmd_failure(label, proc))
    if proc.stdout != expected_stdout or proc.stderr != "":
        msg = (
            f"{label} gave stdout={proc.stdout!r}, stderr={proc.stderr!r}, "
            f"expected {expected_stdout!r}"
        )
        raise _SmokeError(msg)


def _run_cli_checks(venv_dir: Path, repo_root: Path) -> str:
    """Run all CLI assertions in the clean runtime venv and return the version line."""
    try:
        import smolquint  # noqa: PLC0415  Probes the installed wheel in this clean venv.
    except Exception as exc:
        msg = f"import smolquint failed after runtime sync: {exc}"
        raise _SmokeError(msg) from exc

    _check_package_location(smolquint.__file__, venv_dir, repo_root)
    _check_no_repo_pth(venv_dir, repo_root)

    leaked_dev = [mod for mod in DEV_ONLY_MODULES if importlib.util.find_spec(mod) is not None]
    if leaked_dev:
        msg = f"dev-only modules leaked into clean runtime venv: {leaked_dev}"
        raise _SmokeError(msg)

    expected_line = f"smolquint {importlib.metadata.version('smolquint')}\n"
    cwd = Path.cwd()
    env = _clean_env(
        extra={
            "NO_COLOR": "1",
            "_TYPER_FORCE_DISABLE_TERMINAL": "1",
            "COLUMNS": "200",
            "TERMINAL_WIDTH": "200",
        }
    )
    for color_var in ("GITHUB_ACTIONS", "FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS"):
        env.pop(color_var, None)

    _assert_cli_exact(
        [sys.executable, "-I", "-m", "smolquint", "--version"],
        label="python -I -m smolquint --version",
        expected_stdout=expected_line,
        cwd=cwd,
        env=env,
    )

    script = Path(sys.executable).with_name("smolquint")
    if not script.is_file():
        msg = f"console script not found beside interpreter: {script}"
        raise _SmokeError(msg)

    for sub_args in (["--version"], ["version"]):
        _assert_cli_exact(
            [str(script), *sub_args],
            label=f"smolquint {' '.join(sub_args)}",
            expected_stdout=expected_line,
            cwd=cwd,
            env=env,
        )

    help_proc = _run([str(script), "--help"], cwd=cwd, env=env)
    if help_proc.returncode != 0:
        raise _SmokeError(_format_cmd_failure("smolquint --help", help_proc))
    if "--version" not in help_proc.stdout or help_proc.stderr != "":
        msg = f"smolquint --help output missing --version or had stderr: {help_proc.stderr!r}"
        raise _SmokeError(msg)

    return expected_line.strip()


def _probe_cli(venv_dir: Path, repo_root: Path) -> int:
    """Verify the installed console script and `python -m smolquint` after runtime sync."""
    try:
        version_text = _run_cli_checks(venv_dir, repo_root)
    except _SmokeError as exc:
        return _fail(str(exc))

    sys.stdout.write(
        f"wheel_smoke cli: {version_text} verified via console script and python -m\n"
    )
    return 0


def _resolve_single_artifact(directory: Path, pattern: str, kind: str) -> Path:
    matches = sorted(directory.glob(pattern))
    if len(matches) != 1:
        names = [path.name for path in matches]
        msg = f"expected one {kind} in {directory}, found {len(matches)}: {names}"
        raise _SmokeError(msg)
    return matches[0]


def _resolve_artifacts(
    args: argparse.Namespace,
    ctx: _SmokeContext,
) -> tuple[Path, Path | None]:
    """Build fresh artifacts into a temp dir or resolve already-built files."""
    if args.dist_dir is not None:
        dist_dir = Path(args.dist_dir).resolve()
        if not dist_dir.is_dir():
            msg = f"dist directory does not exist: {dist_dir}"
            raise _SmokeError(msg)
        wheel = _resolve_single_artifact(dist_dir, "*.whl", "wheel")
        sdist = _resolve_single_artifact(dist_dir, "*.tar.gz", "sdist")
        return wheel, sdist

    if args.wheel is not None:
        wheel = Path(args.wheel).resolve()
        if not wheel.is_file() or wheel.suffix != ".whl":
            msg = f"wheel file does not exist or is not a .whl: {wheel}"
            raise _SmokeError(msg)
        sdist_path = Path(args.sdist).resolve() if args.sdist is not None else None
        return wheel, sdist_path

    build_dir = ctx.tmp_dir / "dist"
    build_dir.mkdir()
    build_proc = _run(
        [
            ctx.uv_bin,
            "build",
            "--offline",
            "--no-python-downloads",
            "--no-create-gitignore",
            "--python",
            ctx.base_python,
            "--out-dir",
            str(build_dir),
        ],
        cwd=ctx.repo_root,
        env=ctx.env,
    )
    if build_proc.returncode != 0:
        raise _SmokeError(_format_cmd_failure("uv build --offline", build_proc))
    wheel = _resolve_single_artifact(build_dir, "*.whl", "wheel")
    sdist = _resolve_single_artifact(build_dir, "*.tar.gz", "sdist")
    return wheel, sdist


def _run_probe_step(
    probe: str,
    *,
    venv_dir: Path,
    work_dir: Path,
    ctx: _SmokeContext,
) -> int:
    """Execute one isolated in-venv probe and forward its output."""
    venv_python = venv_dir / "bin" / "python"
    proc = _run(
        [
            str(venv_python),
            "-I",
            str(Path(__file__).resolve()),
            "--probe",
            probe,
            "--venv",
            str(venv_dir),
            "--repo-root",
            str(ctx.repo_root),
        ],
        cwd=work_dir,
        env=ctx.env,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.returncode != 0 and proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


def _smoke_wheel(wheel_path: Path, ctx: _SmokeContext) -> int:
    """Install wheel + locked runtime deps into a fresh clean venv and run probes."""
    work_dir = ctx.tmp_dir / "work"
    work_dir.mkdir()
    venv_dir = ctx.tmp_dir / "venv"

    venv_proc = _run(
        [
            ctx.uv_bin,
            "venv",
            "--offline",
            "--no-python-downloads",
            "--quiet",
            "--python",
            ctx.base_python,
            str(venv_dir),
        ],
        cwd=work_dir,
        env=ctx.env,
    )
    if venv_proc.returncode != 0:
        return _fail(_format_cmd_failure("uv venv", venv_proc))

    install_proc = _run(
        [
            ctx.uv_bin,
            "pip",
            "install",
            "--python",
            str(venv_dir),
            "--offline",
            "--no-index",
            "--no-deps",
            "--quiet",
            str(wheel_path),
        ],
        cwd=work_dir,
        env=ctx.env,
    )
    if install_proc.returncode != 0:
        return _fail(_format_cmd_failure("uv pip install (wheel)", install_proc))

    api_rc = _run_probe_step("api", venv_dir=venv_dir, work_dir=work_dir, ctx=ctx)
    if api_rc != 0:
        return api_rc

    sync_env = ctx.env.copy()
    sync_env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)
    sync_proc = _run(
        [
            ctx.uv_bin,
            "sync",
            "--frozen",
            "--offline",
            "--no-python-downloads",
            "--no-default-groups",
            "--no-install-project",
            "--inexact",
            "--quiet",
            "--python",
            ctx.base_python,
        ],
        cwd=ctx.repo_root,
        env=sync_env,
    )
    if sync_proc.returncode != 0:
        return _fail(_format_cmd_failure("uv sync (locked runtime dependencies)", sync_proc))

    return _run_probe_step("cli", venv_dir=venv_dir, work_dir=work_dir, ctx=ctx)


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build wheel and sdist into a fresh temp dir and smoke-test them offline, "
            "or smoke-test already-built artifacts."
        ),
    )
    parser.add_argument(
        "--dist-dir",
        help="Directory containing one already-built .whl and one .tar.gz to smoke-test.",
    )
    parser.add_argument(
        "--wheel",
        help="Path to an already-built .whl file to smoke-test without rebuilding.",
    )
    parser.add_argument(
        "--sdist",
        help="Optional path to an already-built .tar.gz sdist to validate alongside --wheel.",
    )
    parser.add_argument("--probe", choices=("api", "cli"), help=argparse.SUPPRESS)
    parser.add_argument("--venv", help=argparse.SUPPRESS)
    parser.add_argument("--repo-root", help=argparse.SUPPRESS)

    args = parser.parse_args(list(argv))
    if args.probe is not None:
        if args.venv is None or args.repo_root is None:
            parser.error("--probe requires --venv and --repo-root")
        return args
    if args.dist_dir is not None and (args.wheel is not None or args.sdist is not None):
        parser.error("--dist-dir cannot be combined with --wheel or --sdist")
    if args.sdist is not None and args.wheel is None:
        parser.error("--sdist requires --wheel")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Run the wheel/sdist smoke test or an internal clean-venv probe."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if args.probe == "api":
        return _probe_api(Path(args.venv), Path(args.repo_root))
    if args.probe == "cli":
        return _probe_cli(Path(args.venv), Path(args.repo_root))

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return _fail("executable not found: uv")

    with tempfile.TemporaryDirectory(prefix="smolquint-smoke-") as tmp:
        ctx = _SmokeContext(
            uv_bin=uv_bin,
            base_python=_base_python(),
            repo_root=Path(__file__).resolve().parent.parent,
            tmp_dir=Path(tmp),
            env=_clean_env(),
        )
        try:
            wheel_path, sdist_path = _resolve_artifacts(args, ctx)
            if sdist_path is not None:
                _validate_sdist(sdist_path)
                sys.stdout.write(f"wheel_smoke sdist: {sdist_path.name} passed contents check\n")
        except _SmokeError as exc:
            return _fail(str(exc))

        return _smoke_wheel(wheel_path, ctx)


if __name__ == "__main__":
    raise SystemExit(main())
