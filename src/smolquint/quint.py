# Copyright 2026 Steven Cutting
"""Quint invocation helpers following decision 0011's isolated child-environment contract."""

import json
import os
import signal
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from smolquint.command import CommandContext
from smolquint.config import SpecTestTarget
from smolquint.errors import ToolExecutionError
from smolquint.process import (
    ProcessRequest,
    ProcessResult,
    ProcessRunner,
    StdioMode,
)

DEFAULT_TYPECHECK_TIMEOUT_SECONDS = 120.0
DEFAULT_TEST_TIMEOUT_SECONDS = 120.0
MINIMAL_POSIX_PATH = ("/usr/bin", "/bin")
SIGNAL_EXIT_OFFSET = 128
PASSTHROUGH_ENV_EXACT = frozenset(
    {
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "FORCE_COLOR",
        "COLUMNS",
        "LINES",
        "LANG",
        "LC_ALL",
    }
)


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


@dataclass(frozen=True)
class TypecheckIrResult:
    """Outcome of running `quint typecheck --out=<json>` on one spec."""

    spec: Path
    passed: bool
    returncode: int | None
    stdout: str
    stderr: str
    data: dict[str, object] | None = None
    error: str | None = None
    tool_error: bool = False


@dataclass(frozen=True)
class SpecTestResult:
    """Outcome of running `quint test` on one configured `[[tests]]` target."""

    target: SpecTestTarget
    passed: bool
    returncode: int | None
    passed_tests: tuple[str, ...]
    failed_tests: tuple[str, ...]
    stdout: str
    stderr: str
    error: str | None = None
    tool_error: bool = False


def normalize_path(path: Path) -> str:
    """Return a normalized absolute path string with no interior `//` (decision 0011 E7)."""
    return os.path.normpath(str(path.resolve()))


def collect_passthrough_env(source_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return allow-listed terminal/locale variables from `source_env` (default `os.environ`)."""
    active_env = os.environ if source_env is None else source_env
    return {
        key: value
        for key, value in active_env.items()
        if key in PASSTHROUGH_ENV_EXACT or key.startswith("LC_")
    }


def build_quint_env(
    *,
    home_dir: Path,
    tmp_dir: Path,
    quint_home: Path,
    extra_path_entries: Sequence[Path] = (),
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a cleared child environment for Quint with normalized controlled paths."""
    path_parts = [*(normalize_path(entry) for entry in extra_path_entries), *MINIMAL_POSIX_PATH]
    env = {} if extra_env is None else dict(extra_env)
    env.update(
        {
            "PATH": os.pathsep.join(path_parts),
            "HOME": normalize_path(home_dir),
            "TMPDIR": normalize_path(tmp_dir),
            "QUINT_HOME": normalize_path(quint_home),
        }
    )
    return env


def describe_signal(signum: int) -> str:
    """Format a POSIX signal number with its symbolic name when known."""
    try:
        return f"{signal.Signals(signum).name} ({signum})"
    except ValueError:
        return f"signal {signum}"


def _parse_string_list(raw: object) -> tuple[str, ...] | None:
    """Parse a JSON array of non-empty strings, returning None if malformed."""
    if not isinstance(raw, list):
        return None
    items: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry:
            return None
        items.append(entry)
    return tuple(items)


def _read_out_json(out_json: Path) -> dict[str, object] | None:
    """Load Quint's `--out` JSON file as a dict, returning None if missing or invalid."""
    if not out_json.is_file():
        return None
    try:
        parsed = json.loads(out_json.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _interpret_test_report(
    *,
    target: SpecTestTarget,
    result: ProcessResult,
    out_json: Path,
) -> SpecTestResult:
    """Decide spec test pass/fail/tool-error from exit code plus `--out` JSON (decision 0011)."""
    report = _read_out_json(out_json)
    if report is None:
        return SpecTestResult(
            target=target,
            passed=False,
            returncode=result.returncode,
            passed_tests=(),
            failed_tests=(),
            stdout=result.stdout,
            stderr=result.stderr,
            error="tool error: quint test did not produce a valid --out JSON report",
            tool_error=True,
        )

    stage = report.get("stage")
    message = report.get("message")
    message_text = message.strip() if isinstance(message, str) and message.strip() else None
    passed_names = _parse_string_list(report.get("passed"))
    failed_names = _parse_string_list(report.get("failed"))

    if result.returncode == 0:
        if stage == "testing" and passed_names is not None and failed_names == ():
            return SpecTestResult(
                target=target,
                passed=True,
                returncode=0,
                passed_tests=passed_names,
                failed_tests=(),
                stdout=result.stdout,
                stderr=result.stderr,
            )
        return SpecTestResult(
            target=target,
            passed=False,
            returncode=0,
            passed_tests=(),
            failed_tests=(),
            stdout=result.stdout,
            stderr=result.stderr,
            error="tool error: quint test exited 0 with unexpected --out JSON report",
            tool_error=True,
        )

    if result.returncode == 1 and stage == "testing" and failed_names:
        return SpecTestResult(
            target=target,
            passed=False,
            returncode=result.returncode,
            passed_tests=passed_names or (),
            failed_tests=failed_names,
            stdout=result.stdout,
            stderr=result.stderr,
            error=None,
            tool_error=False,
        )

    stage_label = stage if isinstance(stage, str) and stage else "unknown"
    detail = message_text or f"quint test exited {result.returncode} in stage {stage_label!r}"
    return SpecTestResult(
        target=target,
        passed=False,
        returncode=result.returncode,
        passed_tests=passed_names or (),
        failed_tests=(),
        stdout=result.stdout,
        stderr=result.stderr,
        error=f"tool error ({stage_label}): {detail}",
        tool_error=True,
    )


def _extract_typecheck_errors(report: dict[str, object]) -> str | None:
    """Extract human-readable error text from Quint's `--out` JSON (`errors[].explanation`)."""
    raw_errors = report.get("errors")
    if isinstance(raw_errors, list):
        explanations = [
            text.strip()
            for entry in raw_errors
            if isinstance(entry, dict)
            and isinstance(text := entry.get("explanation"), str)
            and text.strip()
        ]
        if explanations:
            return "\n".join(explanations)
    message = report.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    return None


def _is_valid_typecheck_ir(report: dict[str, object]) -> bool:
    """Return True iff `report` has the Quint `typecheck --out` IR keys and no errors."""
    return (
        report.get("stage") == "typechecking"
        and isinstance(report.get("modules"), list)
        and isinstance(report.get("table"), dict)
        and not report.get("errors")
    )


def _interpret_typecheck_ir_report(
    *,
    spec: Path,
    result: ProcessResult,
    out_json: Path,
) -> TypecheckIrResult:
    """Decide `quint typecheck --out` pass/fail from exit code and `--out` JSON payload."""
    report = _read_out_json(out_json)
    if result.returncode == 0:
        if report is None:
            return TypecheckIrResult(
                spec=spec,
                passed=False,
                returncode=0,
                stdout=result.stdout,
                stderr=result.stderr,
                error="tool error: quint typecheck did not produce a valid --out JSON report",
                tool_error=True,
            )
        if _is_valid_typecheck_ir(report):
            return TypecheckIrResult(
                spec=spec,
                passed=True,
                returncode=0,
                stdout=result.stdout,
                stderr=result.stderr,
                data=report,
            )
        return TypecheckIrResult(
            spec=spec,
            passed=False,
            returncode=0,
            stdout=result.stdout,
            stderr=result.stderr,
            error="tool error: quint typecheck exited 0 with unexpected --out JSON report",
            tool_error=True,
        )

    if report is not None:
        stage = report.get("stage")
        stage_label = stage if isinstance(stage, str) and stage else "unknown"
        extracted = _extract_typecheck_errors(report)
        if extracted is not None:
            return TypecheckIrResult(
                spec=spec,
                passed=False,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                error=extracted,
                tool_error=result.returncode != 1,
            )
        return TypecheckIrResult(
            spec=spec,
            passed=False,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            error=f"quint typecheck exited {result.returncode} in stage {stage_label!r}",
            tool_error=True,
        )
    return TypecheckIrResult(
        spec=spec,
        passed=False,
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
        error=(
            f"tool error: quint typecheck exited {result.returncode} "
            "without a valid --out JSON report"
        ),
        tool_error=True,
    )


@dataclass(frozen=True)
class QuintToolchain:
    """Resolved pinned Quint binary and project-scoped `QUINT_HOME` directory."""

    binary: Path
    quint_home: Path


def _prepare_quint_scratch(scratch: str, *, quint_home: Path) -> tuple[Path, dict[str, str]]:
    """Create isolated `home` and `tmp` subdirectories inside `scratch` and build Quint env."""
    scratch_root = Path(scratch)
    home_dir = scratch_root / "home"
    tmp_dir = scratch_root / "tmp"
    home_dir.mkdir()
    tmp_dir.mkdir()
    env = build_quint_env(
        home_dir=home_dir,
        tmp_dir=tmp_dir,
        quint_home=quint_home,
    )
    return scratch_root, env


def _build_typecheck_request(
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    spec_relpath: Path,
    scratch: str,
    timeout_seconds: float,
) -> ProcessRequest:
    """Create isolated scratch dirs and build the `quint typecheck` ProcessRequest."""
    _, env = _prepare_quint_scratch(scratch, quint_home=toolchain.quint_home)
    return ProcessRequest(
        argv=(
            normalize_path(toolchain.binary),
            "typecheck",
            normalize_path(project_root / spec_relpath),
        ),
        cwd=project_root.resolve(),
        env=env,
        timeout_seconds=timeout_seconds,
    )


def _build_typecheck_ir_request(
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    spec_relpath: Path,
    scratch: str,
    timeout_seconds: float,
) -> tuple[ProcessRequest, Path]:
    """Create isolated scratch dirs and build `quint typecheck --out=<json>` request."""
    scratch_root, env = _prepare_quint_scratch(scratch, quint_home=toolchain.quint_home)
    out_json = scratch_root / "typecheck-out.json"
    request = ProcessRequest(
        argv=(
            normalize_path(toolchain.binary),
            "typecheck",
            f"--out={normalize_path(out_json)}",
            normalize_path(project_root / spec_relpath),
        ),
        cwd=project_root.resolve(),
        env=env,
        timeout_seconds=timeout_seconds,
    )
    return request, out_json


def _build_spec_test_request(
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    target: SpecTestTarget,
    scratch: str,
    timeout_seconds: float,
) -> tuple[ProcessRequest, Path]:
    """Create isolated scratch dirs and build the `quint test` ProcessRequest and `--out` path."""
    scratch_root, env = _prepare_quint_scratch(scratch, quint_home=toolchain.quint_home)
    out_json = scratch_root / "test-out.json"

    argv: list[str] = [
        normalize_path(toolchain.binary),
        "test",
        f"--out={normalize_path(out_json)}",
    ]
    if target.main is not None:
        argv.append(f"--main={target.main}")
    if target.match is not None:
        argv.append(f"--match={target.match}")
    if target.max_samples is not None:
        argv.append(f"--max-samples={target.max_samples}")
    argv.append(normalize_path(project_root / target.spec))

    request = ProcessRequest(
        argv=tuple(argv),
        cwd=project_root.resolve(),
        env=env,
        timeout_seconds=timeout_seconds,
    )
    return request, out_json


async def typecheck_spec(
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    spec_relpath: Path,
    runner: ProcessRunner,
    timeout_seconds: float = DEFAULT_TYPECHECK_TIMEOUT_SECONDS,
) -> TypecheckSpecResult:
    """Run `quint typecheck` on one spec inside an isolated temporary child environment."""
    with tempfile.TemporaryDirectory(prefix="smolquint-run-") as scratch:
        request = _build_typecheck_request(
            toolchain=toolchain,
            project_root=project_root,
            spec_relpath=spec_relpath,
            scratch=scratch,
            timeout_seconds=timeout_seconds,
        )
        try:
            result = await runner.run(request)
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
        sig_desc = describe_signal(-result.returncode)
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


async def typecheck_spec_ir(
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    spec_relpath: Path,
    runner: ProcessRunner,
    timeout_seconds: float = DEFAULT_TYPECHECK_TIMEOUT_SECONDS,
) -> TypecheckIrResult:
    """Run `quint typecheck --out=<json>` on one spec inside an isolated temporary child env."""
    try:
        with tempfile.TemporaryDirectory(prefix="smolquint-run-") as scratch:
            request, out_json = _build_typecheck_ir_request(
                toolchain=toolchain,
                project_root=project_root,
                spec_relpath=spec_relpath,
                scratch=scratch,
                timeout_seconds=timeout_seconds,
            )
            try:
                result = await runner.run(request)
            except ToolExecutionError as exc:
                return TypecheckIrResult(
                    spec=spec_relpath,
                    passed=False,
                    returncode=None,
                    stdout="",
                    stderr="",
                    error=f"tool error: {exc}",
                    tool_error=True,
                )

            if result.timed_out:
                return TypecheckIrResult(
                    spec=spec_relpath,
                    passed=False,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    error=f"tool error: quint typecheck timed out after {timeout_seconds:g}s",
                    tool_error=True,
                )

            if result.returncode < 0:
                sig_desc = describe_signal(-result.returncode)
                return TypecheckIrResult(
                    spec=spec_relpath,
                    passed=False,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    error=f"tool error: quint terminated by {sig_desc}",
                    tool_error=True,
                )

            return _interpret_typecheck_ir_report(
                spec=spec_relpath,
                result=result,
                out_json=out_json,
            )
    except OSError as exc:
        return TypecheckIrResult(
            spec=spec_relpath,
            passed=False,
            returncode=None,
            stdout="",
            stderr="",
            error=f"tool error: temporary scratch directory failed: {exc}",
            tool_error=True,
        )


async def run_spec_test(
    *,
    toolchain: QuintToolchain,
    project_root: Path,
    target: SpecTestTarget,
    runner: ProcessRunner,
    timeout_seconds: float = DEFAULT_TEST_TIMEOUT_SECONDS,
) -> SpecTestResult:
    """Run `quint test` for one configured `[[tests]]` target using `--out <file.json>`."""
    with tempfile.TemporaryDirectory(prefix="smolquint-run-") as scratch:
        request, out_json = _build_spec_test_request(
            toolchain=toolchain,
            project_root=project_root,
            target=target,
            scratch=scratch,
            timeout_seconds=timeout_seconds,
        )
        try:
            result = await runner.run(request)
        except ToolExecutionError as exc:
            return SpecTestResult(
                target=target,
                passed=False,
                returncode=None,
                passed_tests=(),
                failed_tests=(),
                stdout="",
                stderr="",
                error=f"tool error: {exc}",
                tool_error=True,
            )

        if result.timed_out:
            return SpecTestResult(
                target=target,
                passed=False,
                returncode=result.returncode,
                passed_tests=(),
                failed_tests=(),
                stdout=result.stdout,
                stderr=result.stderr,
                error=f"tool error: quint test timed out after {timeout_seconds:g}s",
                tool_error=True,
            )

        if result.returncode < 0:
            sig_desc = describe_signal(-result.returncode)
            return SpecTestResult(
                target=target,
                passed=False,
                returncode=result.returncode,
                passed_tests=(),
                failed_tests=(),
                stdout=result.stdout,
                stderr=result.stderr,
                error=f"tool error: quint terminated by {sig_desc}",
                tool_error=True,
            )

        return _interpret_test_report(target=target, result=result, out_json=out_json)


def _build_passthrough_request(
    *,
    toolchain: QuintToolchain,
    cwd: Path,
    args: Sequence[str],
    scratch: str,
) -> ProcessRequest:
    """Create isolated scratch dirs and build the inherited-stdio passthrough ProcessRequest."""
    scratch_root = Path(scratch)
    home_dir = scratch_root / "home"
    tmp_dir = scratch_root / "tmp"
    home_dir.mkdir()
    tmp_dir.mkdir()

    env = build_quint_env(
        home_dir=home_dir,
        tmp_dir=tmp_dir,
        quint_home=toolchain.quint_home,
        extra_env=collect_passthrough_env(),
    )
    return ProcessRequest(
        argv=(normalize_path(toolchain.binary), *args),
        cwd=cwd.resolve(),
        env=env,
        stdio=StdioMode.INHERIT,
    )


async def run_quint_passthrough(
    *,
    toolchain: QuintToolchain,
    cwd: Path,
    args: Sequence[str],
    runner: ProcessRunner,
    command_context: CommandContext | None = None,
) -> int:
    """Run the pinned Quint binary with inherited stdio, forwarding signals to it while it runs."""
    ctx = CommandContext() if command_context is None else command_context
    with tempfile.TemporaryDirectory(prefix="smolquint-run-") as scratch:
        request = _build_passthrough_request(
            toolchain=toolchain,
            cwd=cwd,
            args=args,
            scratch=scratch,
        )
        async with runner.start(request) as proc:
            with ctx.forward_signals_to(proc.send_signal):
                returncode = await proc.wait()

    return SIGNAL_EXIT_OFFSET - returncode if returncode < 0 else returncode
