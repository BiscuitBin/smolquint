# Copyright 2026 Steven Cutting
"""Offline tests for `smolquint init` and `smolquint check` through fake seams."""

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
from smolquint.async_process import AsyncProcessRunner
from smolquint.config import CONFIG_FILENAME, STARTER_SPEC_RELPATH
from smolquint.errors import DownloadError, ToolExecutionError, UnsupportedPlatformError
from smolquint.fakes import FakeAsyncProcessRunner, FakeDownloader, FakeProcessRunner
from smolquint.pins import ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest, ProcessResult
from smolquint.workflows import Runtime

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
FAKE_QUINT_SHA256 = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
EXPECTED_TWO_DOWNLOADS = 2
EXPECTED_TWO_CALLS = 2
EXPECTED_FOUR_CALLS = 4
EXPECTED_THREE_SPECS = 3


def _build_fake_evaluator_tar() -> bytes:
    buf = io.BytesIO()
    payload = b"#!/bin/sh\nexit 0\n"
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        info = tarfile.TarInfo(name="quint_evaluator")
        info.type = tarfile.REGTYPE
        info.mode = 0o755
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


FAKE_EVALUATOR_TAR = _build_fake_evaluator_tar()
FAKE_EVALUATOR_SHA256 = hashlib.sha256(FAKE_EVALUATOR_TAR).hexdigest()


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


def _test_pin_set() -> PinSet:
    linux_pin = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/v0.35.0/quint-linux-amd64",
        sha256=FAKE_QUINT_SHA256,
        filename="quint-linux-amd64",
    )
    darwin_pin = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/v0.35.0/quint-macos-arm64",
        sha256=FAKE_QUINT_SHA256,
        filename="quint-macos-arm64",
    )
    eval_linux = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-linux.tar.gz",
        sha256=FAKE_EVALUATOR_SHA256,
        filename="quint_evaluator-linux.tar.gz",
    )
    eval_darwin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.DARWIN_ARM64,
        url="https://example.invalid/evaluator/v0.8.0/quint_evaluator-darwin.tar.gz",
        sha256=FAKE_EVALUATOR_SHA256,
        filename="quint_evaluator-darwin.tar.gz",
    )
    return PinSet.create(
        quint_version="0.35.0",
        quint={Platform.LINUX_X86_64: linux_pin, Platform.DARWIN_ARM64: darwin_pin},
        evaluator_version="v0.8.0",
        evaluator={Platform.LINUX_X86_64: eval_linux, Platform.DARWIN_ARM64: eval_darwin},
    )


def _passing_quint_handler(request: ProcessRequest) -> ProcessResult:
    """Default handler that passes both `quint typecheck` and `quint test --out=...`."""
    if len(request.argv) > 1 and request.argv[1] == "test":
        for tok in request.argv:
            if tok.startswith("--out="):
                out_path = Path(tok.removeprefix("--out="))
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


def _make_runtime(
    tmp_path: Path,
    *,
    payload: bytes | None = FAKE_QUINT_BYTES,
    download_error: Exception | None = None,
    process_runner: FakeAsyncProcessRunner | None = None,
    platform: Platform = Platform.LINUX_X86_64,
) -> tuple[Runtime, FakeDownloader, FakeAsyncProcessRunner]:
    pins = _test_pin_set()
    pin = pins.quint_for(platform)
    eval_pin = pins.evaluator_for(platform)
    payloads: dict[str, bytes] = {eval_pin.url: FAKE_EVALUATOR_TAR}
    if payload is not None:
        payloads[pin.url] = payload
    downloader = FakeDownloader(
        payloads=payloads,
        errors={pin.url: download_error} if download_error is not None else {},
    )
    runner = process_runner or FakeAsyncProcessRunner(_passing_quint_handler)
    runtime = Runtime(
        platform=platform,
        cache_dir=tmp_path / "user-cache",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=runner,
        pins=pins,
    )
    return runtime, downloader, runner


def test_cli_help_lists_init_check_and_version() -> None:
    """`smolquint --help` documents `init`, `check`, `quint`, and `version`."""
    result = _cli_runner().invoke(cli_module.app, ["--help"], prog_name="smolquint")

    assert result.exit_code == 0, result.output
    assert "init" in result.stdout
    assert "check" in result.stdout
    assert "quint" in result.stdout
    assert "version" in result.stdout


def test_cli_init_creates_config_and_starter_spec_and_refuses_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint init` creates files on first run and refuses to overwrite on second run."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    first = _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint")

    assert first.exit_code == 0, first.output
    assert "smolquint.toml" in first.stdout
    assert "specs/counter.qnt" in first.stdout
    assert first.stderr == ""
    assert (project / CONFIG_FILENAME).is_file()
    assert (project / STARTER_SPEC_RELPATH).is_file()

    (project / CONFIG_FILENAME).write_text('specs = ["specs/counter.qnt"]\n', encoding="utf-8")

    second = _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint")

    assert second.exit_code == 1
    assert second.stdout == ""
    assert "already exists" in second.stderr
    assert (project / CONFIG_FILENAME).read_text(encoding="utf-8") == (
        'specs = ["specs/counter.qnt"]\n'
    )


def test_cli_check_downloads_once_reuses_cache_and_runs_clean_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint check` downloads to user cache, typechecks + tests with clean env, and reuses."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    init_res = _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint")
    assert init_res.exit_code == 0

    runtime, downloader, proc_runner = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    before_entries = sorted(p.relative_to(project) for p in project.rglob("*"))

    first = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert first.exit_code == 0, first.output
    assert "PASS specs/counter.qnt" in first.stdout
    assert "PASS test specs/counter.qnt (1 passed)" in first.stdout
    assert "1 passed, 0 failed" in first.stdout
    assert first.stderr == ""
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS
    assert len(proc_runner.calls) == EXPECTED_TWO_CALLS

    # Project directory must remain completely untouched by downloads or tool caches.
    after_entries = sorted(p.relative_to(project) for p in project.rglob("*"))
    assert after_entries == before_entries

    call = proc_runner.calls[0]
    assert call.argv[0].startswith(str(runtime.cache_dir))
    assert call.argv[1] == "typecheck"
    assert call.argv[2] == str((project / STARTER_SPEC_RELPATH).resolve())
    assert call.cwd == project.resolve()
    assert call.env is not None
    assert set(call.env) == {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}
    for key in ("HOME", "TMPDIR", "QUINT_HOME"):
        assert "//" not in call.env[key]
        assert Path(call.env[key]).is_absolute()

    second = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert second.exit_code == 0, second.output
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS
    assert len(proc_runner.calls) == EXPECTED_FOUR_CALLS


def test_cli_check_runs_every_configured_spec_and_reports_each_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint check` does not stop on the first failure and reports each failure by spec."""
    project = tmp_path / "project"
    specs_dir = project / "specs"
    specs_dir.mkdir(parents=True)
    (specs_dir / "good.qnt").write_text("module good {}\n", encoding="utf-8")
    (specs_dir / "bad_one.qnt").write_text("module bad_one {}\n", encoding="utf-8")
    (specs_dir / "bad_two.qnt").write_text("module bad_two {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/bad_one.qnt", "specs/good.qnt", "specs/bad_two.qnt"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        target = Path(request.argv[-1]).name
        if target == "bad_one.qnt":
            return ProcessResult(
                returncode=1,
                stdout="",
                stderr="Error [QNT000]: bad_one type err",
            )
        if target == "bad_two.qnt":
            return ProcessResult(returncode=1, stdout="bad_two stdout diagnostic", stderr="")
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _downloader, proc_runner = _make_runtime(
        tmp_path,
        process_runner=FakeAsyncProcessRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert len(proc_runner.calls) == EXPECTED_THREE_SPECS
    assert "PASS specs/good.qnt" in result.stdout
    assert "FAIL specs/bad_one.qnt" in result.stderr
    assert "Error [QNT000]: bad_one type err" in result.stderr
    assert "FAIL specs/bad_two.qnt" in result.stderr
    assert "bad_two stdout diagnostic" in result.stderr
    assert "1 passed, 2 failed" in result.stderr


def test_cli_check_reports_timeout_against_spec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out typecheck is reported as a failure against that spec."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint").exit_code == 0

    def timeout_handler(_request: ProcessRequest) -> ProcessResult:
        return ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True)

    runtime, _downloader, _runner = _make_runtime(
        tmp_path,
        process_runner=FakeAsyncProcessRunner(timeout_handler),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert "FAIL specs/counter.qnt" in result.stderr
    assert "timed out" in result.stderr


@pytest.mark.parametrize(
    ("config_content", "expected_error"),
    [
        (None, "smolquint.toml"),
        ("schema_version = 1\nspecs = []\n", "No specs configured"),
        ("schema_version = 1\n", "No specs configured"),
    ],
)
def test_cli_check_fails_on_missing_or_empty_config_without_downloading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_content: str | None,
    expected_error: str,
) -> None:
    """Missing config or empty specs fails before any download happens."""
    project = tmp_path / "project"
    project.mkdir()
    if config_content is not None:
        (project / CONFIG_FILENAME).write_text(config_content, encoding="utf-8")
    monkeypatch.chdir(project)

    runtime, downloader, proc_runner = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert result.stdout == ""
    assert expected_error in result.stderr
    assert downloader.calls == []
    assert proc_runner.calls == []


def test_cli_check_fails_when_configured_spec_is_missing_without_downloading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing configured spec fails clearly naming it and skips downloads."""
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "present.qnt").write_text("module present {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        'schema_version = 1\nspecs = ["specs/present.qnt", "specs/absent.qnt"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    runtime, downloader, proc_runner = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "specs/absent.qnt" in result.stderr
    assert downloader.calls == []
    assert proc_runner.calls == []


def test_cli_check_fails_on_checksum_mismatch_and_leaves_no_usable_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checksum mismatch during `check` exits 1 and leaves no usable binary in cache."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint").exit_code == 0

    runtime, _downloader, proc_runner = _make_runtime(tmp_path, payload=b"wrong-bytes")
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert "Checksum mismatch" in result.stderr
    assert proc_runner.calls == []
    cached_non_lock_files = [
        p
        for p in runtime.cache_dir.rglob("*")
        if p.is_file() and p.relative_to(runtime.cache_dir).parts[0] != "locks"
    ]
    assert cached_non_lock_files == []


def test_cli_check_reports_download_platform_and_tool_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Download errors, unsupported platforms, and tool launch errors exit 1 cleanly."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint").exit_code == 0

    dl_runtime, _, _ = _make_runtime(tmp_path, download_error=DownloadError("connection reset"))
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: dl_runtime)
    dl_res = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")
    assert dl_res.exit_code == 1
    assert "connection reset" in dl_res.stderr

    def raise_platform() -> Runtime:
        msg = "Unsupported platform: Windows/AMD64"
        raise UnsupportedPlatformError(msg)

    monkeypatch.setattr(cli_module, "_build_runtime", raise_platform)
    plat_res = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")
    assert plat_res.exit_code == 1
    assert "Unsupported platform" in plat_res.stderr

    def raise_tool(_request: ProcessRequest) -> ProcessResult:
        msg = "Failed to start quint"
        raise ToolExecutionError(msg)

    tool_runtime, _, _ = _make_runtime(
        tmp_path,
        process_runner=FakeAsyncProcessRunner(raise_tool),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: tool_runtime)
    tool_res = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")
    assert tool_res.exit_code == 1
    assert "Failed to start quint" in tool_res.stderr


def test_cli_check_handles_failure_without_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing typecheck with empty stdout and stderr still reports FAIL against its spec."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint").exit_code == 0

    silent_fail = FakeAsyncProcessRunner(
        lambda _req: ProcessResult(returncode=1, stdout="", stderr="")
    )
    runtime, _, _ = _make_runtime(tmp_path, process_runner=silent_fail)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert "FAIL specs/counter.qnt" in result.stderr
    assert "0 passed, 1 failed" in result.stderr


def test_default_runtime_uses_detected_platform_and_cache_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_build_runtime` wires the production seams and honours `SMOLQUINT_CACHE_DIR`."""
    override = tmp_path / "env-cache"
    monkeypatch.setenv("SMOLQUINT_CACHE_DIR", str(override))

    runtime = cli_module._build_runtime()  # noqa: SLF001  Direct check of CLI default factory.

    assert runtime.cache_dir == override.resolve()
    assert runtime.platform in {Platform.LINUX_X86_64, Platform.DARWIN_ARM64}
    assert isinstance(runtime.async_process_runner, AsyncProcessRunner)


def test_cli_check_refuses_cache_dir_inside_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint check` refuses a cache directory inside the project before downloading."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint").exit_code == 0

    pins = _test_pin_set()
    pin = pins.quint_for(Platform.LINUX_X86_64)
    downloader = FakeDownloader({pin.url: FAKE_QUINT_BYTES})
    proc_runner = FakeAsyncProcessRunner()
    bad_runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=project / ".cache",
        downloader=downloader,
        process_runner=FakeProcessRunner(),
        async_process_runner=proc_runner,
        pins=pins,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: bad_runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert "inside project" in result.stderr
    assert downloader.calls == []
    assert proc_runner.calls == []


def test_cli_check_records_launch_failure_and_signal_exits_per_spec_without_aborting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Launch errors and signal exits are reported per spec without hiding other spec results."""
    import signal  # noqa: PLC0415  Local import for signal constant.

    project = tmp_path / "project"
    specs_dir = project / "specs"
    specs_dir.mkdir(parents=True)
    spec_names = ("ok.qnt", "launch_fail.qnt", "sigkilled.qnt", "unknown_sig.qnt", "type_err.qnt")
    for name in spec_names:
        module_name = name.removesuffix(".qnt")
        (specs_dir / name).write_text(f"module {module_name} {{}}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/ok.qnt", "specs/launch_fail.qnt", "specs/sigkilled.qnt", '
        '"specs/unknown_sig.qnt", "specs/type_err.qnt"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        name = Path(request.argv[-1]).name
        if name == "launch_fail.qnt":
            msg = "Failed to start quint: permission denied"
            raise ToolExecutionError(msg)
        if name == "sigkilled.qnt":
            return ProcessResult(returncode=-signal.SIGKILL, stdout="", stderr="")
        if name == "unknown_sig.qnt":
            return ProcessResult(returncode=-999, stdout="", stderr="")
        if name == "type_err.qnt":
            return ProcessResult(returncode=1, stdout="", stderr="Error [QNT000]: mismatch")
        return ProcessResult(returncode=0, stdout="", stderr="")

    runtime, _downloader, proc_runner = _make_runtime(
        tmp_path,
        process_runner=FakeAsyncProcessRunner(handle),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    expected_spec_count = 5
    assert result.exit_code == 1
    assert len(proc_runner.calls) == expected_spec_count
    assert "PASS specs/ok.qnt" in result.stdout
    assert "FAIL specs/launch_fail.qnt" in result.stderr
    assert "permission denied" in result.stderr
    assert "FAIL specs/sigkilled.qnt" in result.stderr
    assert "SIGKILL" in result.stderr
    assert "FAIL specs/unknown_sig.qnt" in result.stderr
    assert "signal 999" in result.stderr
    assert "FAIL specs/type_err.qnt" in result.stderr
    assert "Error [QNT000]: mismatch" in result.stderr
    assert "1 passed, 4 failed" in result.stderr
