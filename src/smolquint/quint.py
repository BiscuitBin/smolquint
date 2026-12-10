# Copyright 2026 Steven Cutting
"""Quint invocation helpers following decision 0011's isolated child-environment contract."""

import os
import signal
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from smolquint.errors import ToolExecutionError
from smolquint.process import ProcessRequest, ProcessRunner

DEFAULT_TYPECHECK_TIMEOUT_SECONDS = 120.0
MINIMAL_POSIX_PATH = ("/usr/bin", "/bin")


@dataclass(frozen=True)
class TypecheckSpecResult:
    """Outcome of running `quint typecheck` on one configured spec."""

    spec: Path
    passed: bool
    returncode: int | None
    stdout: str
    stderr: str
    error: str | None = None
    tool_error: bool = False


def normalize_path(path: Path) -> str:
    """Return a normalized absolute path string with no interior `//` (decision 0011 E7)."""
    return os.path.normpath(str(path.resolve()))


def build_quint_env(
    *,
    home_dir: Path,
    tmp_dir: Path,
    quint_home: Path,
    extra_path_entries: Sequence[Path] = (),
) -> dict[str, str]:
    """Build a cleared child environment for Quint with normalized paths only."""
    path_parts = [*(normalize_path(entry) for entry in extra_path_entries), *MINIMAL_POSIX_PATH]
    return {
        "PATH": os.pathsep.join(path_parts),
        "HOME": normalize_path(home_dir),
        "TMPDIR": normalize_path(tmp_dir),
        "QUINT_HOME": normalize_path(quint_home),
    }


def _describe_signal(signum: int) -> str:
    """Format a POSIX signal number with its symbolic name when known."""
    try:
        return f"{signal.Signals(signum).name} ({signum})"
    except ValueError:
        return f"signal {signum}"


def typecheck_spec(
    *,
    quint_binary: Path,
    project_root: Path,
    spec_relpath: Path,
    runner: ProcessRunner,
    timeout_seconds: float = DEFAULT_TYPECHECK_TIMEOUT_SECONDS,
) -> TypecheckSpecResult:
    """Run `quint typecheck` on one spec inside an isolated temporary child environment."""
    spec_abs = normalize_path(project_root / spec_relpath)
    with tempfile.TemporaryDirectory(prefix="smolquint-run-") as scratch:
        scratch_root = Path(scratch)
        home_dir = scratch_root / "home"
        tmp_dir = scratch_root / "tmp"
        quint_home = scratch_root / "quint_home"
        home_dir.mkdir()
        tmp_dir.mkdir()
        quint_home.mkdir()

        env = build_quint_env(home_dir=home_dir, tmp_dir=tmp_dir, quint_home=quint_home)
        request = ProcessRequest(
            argv=(normalize_path(quint_binary), "typecheck", spec_abs),
            cwd=project_root.resolve(),
            env=env,
            timeout_seconds=timeout_seconds,
        )
        try:
            result = runner.run(request)
        except ToolExecutionError as exc:
            return TypecheckSpecResult(
                spec=spec_relpath,
                passed=False,
                returncode=None,
                stdout="",
                stderr="",
                error=f"tool error: {exc}",
                tool_error=True,
            )

    if result.timed_out:
        return TypecheckSpecResult(
            spec=spec_relpath,
            passed=False,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            error=f"tool error: quint typecheck timed out after {timeout_seconds:g}s",
            tool_error=True,
        )

    if result.returncode < 0:
        sig_desc = _describe_signal(-result.returncode)
        return TypecheckSpecResult(
            spec=spec_relpath,
            passed=False,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            error=f"tool error: quint terminated by {sig_desc}",
            tool_error=True,
        )

    return TypecheckSpecResult(
        spec=spec_relpath,
        passed=result.returncode == 0,
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
    )
