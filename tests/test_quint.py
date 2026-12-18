# Copyright 2026 Steven Cutting
"""Offline tests for `smolquint quint` passthrough and `smolquint check` spec tests."""

import gzip
import hashlib
import io
import json
import os
import signal
import tarfile
from pathlib import Path

import pytest
from typer import rich_utils
from typer.testing import CliRunner

import smolquint.cli as cli_module
from smolquint.config import CONFIG_FILENAME
from smolquint.errors import (
    DownloadError,
    ToolExecutionError,
    UnsupportedPlatformError,
)
from smolquint.fakes import (
    FakeDownloader,
    FakeManagedProcess,
    FakeProcessRunner,
)
from smolquint.pins import ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest, ProcessResult, StdioMode
from smolquint.workflows import Runtime

FAKE_QUINT_BYTES = b"#!/bin/sh\n# fake quint binary\n"
FAKE_QUINT_SHA256 = hashlib.sha256(FAKE_QUINT_BYTES).hexdigest()
EXPECTED_TWO_DOWNLOADS = 2
EXPECTED_PASSTHROUGH_EXIT = 42
EXPECTED_SIGNAL_EXIT = 128 + signal.SIGTERM


def _build_fake_evaluator_tar(binary_bytes: bytes = b"#!/bin/sh\nexit 0\n") -> bytes:
    buf = io.BytesIO()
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


@pytest.fixture(autouse=True)
def plain_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Typer output plain text across all environments."""
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)


def _cli_runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"})


def _test_pin_set() -> PinSet:
    quint_linux = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url="https://example.invalid/v0.35.0/quint-linux-amd64",
        sha256=FAKE_QUINT_SHA256,
        filename="quint-linux-amd64",
    )
    quint_darwin = ArtifactPin(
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
        quint={Platform.LINUX_X86_64: quint_linux, Platform.DARWIN_ARM64: quint_darwin},
        evaluator_version="v0.8.0",
        evaluator={Platform.LINUX_X86_64: eval_linux, Platform.DARWIN_ARM64: eval_darwin},
    )


def _make_passthrough_fake_runner(
    *,
    returncode: int = 0,
) -> FakeProcessRunner:
    """Build a FakeProcessRunner whose `start()` yields an exited passthrough process."""
    return FakeProcessRunner(
        start_handler=lambda _req: FakeManagedProcess(
            exit_result=ProcessResult(returncode=returncode, stdout="", stderr="")
        )
    )


def _make_runtime(
    tmp_path: Path,
    *,
    download_errors: dict[str, Exception] | None = None,
    process_runner: FakeProcessRunner | None = None,
    platform: Platform = Platform.LINUX_X86_64,
) -> tuple[Runtime, FakeDownloader, FakeProcessRunner]:
    pins = _test_pin_set()
    quint_pin = pins.quint_for(platform)
    eval_pin = pins.evaluator_for(platform)
    downloader = FakeDownloader(
        payloads={quint_pin.url: FAKE_QUINT_BYTES, eval_pin.url: FAKE_EVALUATOR_TAR},
        errors=download_errors,
    )
    async_runner = process_runner or _make_passthrough_fake_runner()
    runtime = Runtime(
        platform=platform,
        cache_dir=tmp_path / "user-cache",
        downloader=downloader,
        process_runner=async_runner,
        pins=pins,
    )
    return runtime, downloader, async_runner


def _out_path_from_argv(argv: tuple[str, ...]) -> Path:
    for token in argv:
        if token.startswith("--out="):
            return Path(token.removeprefix("--out="))
    msg = f"missing --out= flag in argv: {argv!r}"
    raise AssertionError(msg)


def _write_out_json(request: ProcessRequest, payload: object) -> None:
    _out_path_from_argv(request.argv).write_text(json.dumps(payload), encoding="utf-8")


# ----------------------------------------------------------------- `quint` ---


def test_cli_help_lists_quint_subcommand() -> None:
    """`smolquint --help` documents the `quint` passthrough subcommand."""
    result = _cli_runner().invoke(cli_module.app, ["--help"], prog_name="smolquint")
    assert result.exit_code == 0, result.output
    assert "quint" in result.stdout


@pytest.mark.parametrize(
    "forwarded_args",
    [
        [],
        ["--version"],
        ["--help"],
        ["-h"],
        ["typecheck", "--help"],
        ["test", "--main=counter", "--match=passTest", "specs/counter.qnt"],
        ["--", "--raw-flag", "file.qnt"],
        ["run", "--", "--extra"],
    ],
)
def test_cli_quint_passes_all_arguments_verbatim_with_inherited_stdio_and_clean_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forwarded_args: list[str],
) -> None:
    """`smolquint quint …` forwards every argument unchanged via StdioMode.INHERIT."""
    project = tmp_path / "project"
    project.mkdir()
    (project / CONFIG_FILENAME).write_text('specs = ["specs/counter.qnt"]\n', encoding="utf-8")
    monkeypatch.chdir(project)
    monkeypatch.setenv("QUINT_HOME", "/leaked/user/quint-home")
    monkeypatch.setenv("AMBIENT_USER_VAR", "must-not-leak")

    runtime, downloader, async_runner = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(
        cli_module.app,
        ["quint", *forwarded_args],
        prog_name="smolquint",
    )

    assert result.exit_code == 0
    assert result.stdout == ""
    assert result.stderr == ""
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS
    assert len(async_runner.started_calls) == 1
    assert async_runner.calls == []

    call = async_runner.started_calls[0]
    assert call.stdio is StdioMode.INHERIT
    assert call.timeout_seconds is None
    assert call.cwd == project.resolve()
    assert call.argv[0].startswith(str(runtime.cache_dir))
    assert list(call.argv[1:]) == forwarded_args

    assert call.env is not None
    allowed_keys = {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}
    for key in call.env:
        assert (
            key in allowed_keys
            or key
            in {
                "TERM",
                "COLORTERM",
                "NO_COLOR",
                "FORCE_COLOR",
                "COLUMNS",
                "LINES",
                "LANG",
                "LC_ALL",
            }
            or key.startswith("LC_")
        )
    assert allowed_keys.issubset(call.env)
    assert "AMBIENT_USER_VAR" not in call.env
    assert "TERMINAL_WIDTH" not in call.env
    assert call.env["QUINT_HOME"] != "/leaked/user/quint-home"
    quint_home = Path(call.env["QUINT_HOME"])
    assert quint_home.is_relative_to(runtime.cache_dir.resolve())
    assert not quint_home.is_relative_to(project.resolve())
    evaluator_bin = quint_home / "rust-evaluator-v0.8.0" / "quint_evaluator"
    assert evaluator_bin.is_file()
    assert os.access(evaluator_bin, os.X_OK)


def test_passthrough_env_allowlist_and_controlled_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inherited passthrough forwards terminal/locale vars only; captured mode strips them."""
    from smolquint.quint import build_quint_env  # noqa: PLC0415  Direct unit verification.

    # `build_quint_env` accepts `extra_env` (for ticket 07 and passthrough) without letting it
    # override controlled keys.
    built = build_quint_env(
        home_dir=tmp_path / "h",
        tmp_dir=tmp_path / "t",
        quint_home=tmp_path / "qh",
        extra_env={
            "JAVA_HOME": "/opt/jre",
            "TERM": "xterm-256color",
            "PATH": "/evil",
            "HOME": "/evil-home",
            "TMPDIR": "/evil-tmp",
            "QUINT_HOME": "/evil-qh",
        },
    )
    assert built["JAVA_HOME"] == "/opt/jre"
    assert built["TERM"] == "xterm-256color"
    assert built["PATH"] == "/usr/bin:/bin"
    assert built["HOME"] == str((tmp_path / "h").resolve())
    assert built["TMPDIR"] == str((tmp_path / "t").resolve())
    assert built["QUINT_HOME"] == str((tmp_path / "qh").resolve())

    # Set every allow-listed variable plus sensitive ambient variables.
    project = tmp_path / "project"
    specs = project / "specs"
    specs.mkdir(parents=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text('specs = ["specs/counter.qnt"]\n', encoding="utf-8")
    monkeypatch.chdir(project)

    allowed_values = {
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "NO_COLOR": "1",
        "FORCE_COLOR": "0",
        "COLUMNS": "120",
        "LINES": "40",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "LC_CTYPE": "en_US.UTF-8",
        "LC_MESSAGES": "C",
    }
    forbidden_values = {
        "AMBIENT_SECRET": "top-secret",
        "NODE_OPTIONS": "--max-old-space-size=999",
        "JAVA_HOME": "/ambient/java",
        "QUINT_HOME": "/ambient/quint-home",
        "TERMINAL_WIDTH": "200",
    }
    for key, value in (*allowed_values.items(), *forbidden_values.items()):
        monkeypatch.setenv(key, value)

    runtime, _, async_runner = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res_quint = _cli_runner().invoke(cli_module.app, ["quint", "--version"], prog_name="smolquint")
    assert res_quint.exit_code == 0
    passthrough_env = async_runner.started_calls[0].env
    assert passthrough_env is not None
    for key, value in allowed_values.items():
        expected = "200" if key == "COLUMNS" else value
        assert passthrough_env.get(key) == expected
    for key in ("AMBIENT_SECRET", "NODE_OPTIONS", "JAVA_HOME", "TERMINAL_WIDTH"):
        assert key not in passthrough_env
    assert passthrough_env["QUINT_HOME"] != "/ambient/quint-home"
    assert passthrough_env["PATH"] == "/usr/bin:/bin"

    # Captured `smolquint check` must NOT inherit terminal/locale vars.
    res_check = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")
    assert res_check.exit_code == 0
    check_env = async_runner.calls[0].env
    assert check_env is not None
    assert set(check_env) == {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}


def test_cli_quint_forwards_exact_exit_code_and_signal_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint quint` preserves non-zero exit codes, maps signals, and reports timeouts."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    nonzero_runner = _make_passthrough_fake_runner(returncode=EXPECTED_PASSTHROUGH_EXIT)
    runtime, _, _ = _make_runtime(tmp_path, process_runner=nonzero_runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res_rc = _cli_runner().invoke(cli_module.app, ["quint", "typecheck"], prog_name="smolquint")
    assert res_rc.exit_code == EXPECTED_PASSTHROUGH_EXIT
    assert res_rc.stdout == ""
    assert res_rc.stderr == ""

    sig_runner = _make_passthrough_fake_runner(returncode=-signal.SIGTERM)
    sig_runtime, _, _ = _make_runtime(tmp_path, process_runner=sig_runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: sig_runtime)

    res_sig = _cli_runner().invoke(cli_module.app, ["quint", "run"], prog_name="smolquint")
    assert res_sig.exit_code == EXPECTED_SIGNAL_EXIT
    assert res_sig.stdout == ""
    assert res_sig.stderr == ""


def test_cli_quint_from_subdirectory_shares_project_quint_home_and_preserves_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running `smolquint quint` in a subdirectory keeps cwd while sharing project QUINT_HOME."""
    project = tmp_path / "project"
    sub = project / "specs"
    sub.mkdir(parents=True)
    (project / CONFIG_FILENAME).write_text('specs = ["specs/counter.qnt"]\n', encoding="utf-8")

    runtime, _, async_runner = _make_runtime(tmp_path)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["quint", "--version"]).exit_code == 0

    monkeypatch.chdir(sub)
    sub_res = _cli_runner().invoke(cli_module.app, ["quint", "typecheck", "counter.qnt"])
    assert sub_res.exit_code == 0

    assert async_runner.started_calls[0].cwd == project.resolve()
    assert async_runner.started_calls[1].cwd == sub.resolve()
    assert async_runner.started_calls[0].env is not None
    assert async_runner.started_calls[1].env is not None
    assert (
        async_runner.started_calls[0].env["QUINT_HOME"]
        == async_runner.started_calls[1].env["QUINT_HOME"]
    )


def test_cli_quint_outside_project_uses_global_quint_home_even_from_cache_ancestor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside any project (e.g. $HOME or /), `smolquint quint` uses a global QUINT_HOME key."""
    fake_home = tmp_path / "fake-home"
    cache_dir = fake_home / ".cache" / "smolquint"
    fake_home.mkdir()
    monkeypatch.chdir(fake_home)

    pins = _test_pin_set()
    quint_pin = pins.quint_for(Platform.LINUX_X86_64)
    eval_pin = pins.evaluator_for(Platform.LINUX_X86_64)
    async_runner = _make_passthrough_fake_runner()
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=cache_dir,
        downloader=FakeDownloader(
            {quint_pin.url: FAKE_QUINT_BYTES, eval_pin.url: FAKE_EVALUATOR_TAR}
        ),
        process_runner=async_runner,
        pins=pins,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    res = _cli_runner().invoke(cli_module.app, ["quint", "--version"], prog_name="smolquint")
    assert res.exit_code == 0, res.stderr
    assert len(async_runner.started_calls) == 1
    env = async_runner.started_calls[0].env
    assert env is not None
    expected_global_qh = (cache_dir / "global" / "quint-home").resolve()
    assert Path(env["QUINT_HOME"]) == expected_global_qh
    assert (expected_global_qh / "rust-evaluator-v0.8.0" / "quint_evaluator").is_file()


def test_cli_quint_reports_runtime_and_launch_errors_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Platform, cache-location, download, archive, and launch errors fail cleanly with exit 1."""
    project = tmp_path / "project"
    project.mkdir()
    (project / CONFIG_FILENAME).write_text('specs = ["specs/counter.qnt"]\n', encoding="utf-8")
    monkeypatch.chdir(project)

    def raise_platform() -> Runtime:
        msg = "Unsupported platform: Windows/AMD64"
        raise UnsupportedPlatformError(msg)

    monkeypatch.setattr(cli_module, "_build_runtime", raise_platform)
    plat_res = _cli_runner().invoke(cli_module.app, ["quint", "--version"], prog_name="smolquint")
    assert plat_res.exit_code == 1
    assert "Unsupported platform" in plat_res.stderr

    # Cache inside project (when smolquint.toml actually defines a project root).
    pins = _test_pin_set()
    bad_cache_runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=project / ".cache",
        downloader=FakeDownloader(),
        process_runner=_make_passthrough_fake_runner(),
        pins=pins,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: bad_cache_runtime)
    cache_res = _cli_runner().invoke(cli_module.app, ["quint", "--version"], prog_name="smolquint")
    assert cache_res.exit_code == 1
    assert "inside project" in cache_res.stderr

    # Download failure.
    dl_runtime, _, _ = _make_runtime(
        tmp_path,
        download_errors={pins.quint_for(Platform.LINUX_X86_64).url: DownloadError("offline")},
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: dl_runtime)
    dl_res = _cli_runner().invoke(cli_module.app, ["quint", "--version"], prog_name="smolquint")
    assert dl_res.exit_code == 1
    assert "offline" in dl_res.stderr

    # Launch failure.
    def fail_launch(_req: ProcessRequest) -> FakeManagedProcess:
        msg = "Failed to start quint"
        raise ToolExecutionError(msg)

    launch_runtime, _, _ = _make_runtime(
        tmp_path,
        process_runner=FakeProcessRunner(start_handler=fail_launch),
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: launch_runtime)
    launch_res = _cli_runner().invoke(
        cli_module.app,
        ["quint", "--version"],
        prog_name="smolquint",
    )
    assert launch_res.exit_code == 1
    assert "Failed to start quint" in launch_res.stderr


# ----------------------------------------------------------- `check` tests ---


def test_cli_check_runs_configured_quint_tests_after_typechecking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`smolquint check` typechecks all specs first, then runs all configured `[[tests]]`."""
    project = tmp_path / "project"
    specs = project / "specs"
    specs.mkdir(parents=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[tests]]\n"
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'match = "incrementTest"\n'
        "max_samples = 10\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        if request.argv[1] == "test":
            _write_out_json(
                request,
                {"stage": "testing", "passed": ["incrementTest"], "failed": [], "ignored": []},
            )
        return ProcessResult(returncode=0, stdout="", stderr="")

    async_runner = FakeProcessRunner(handle)
    runtime, downloader, _proc_runner = _make_runtime(
        tmp_path,
        process_runner=async_runner,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 0, result.output
    assert "PASS specs/counter.qnt" in result.stdout
    assert "PASS test specs/counter.qnt (main=counter, match=incrementTest) (1 passed)" in (
        result.stdout
    )
    assert "1 test target(s): 1 passed, 0 failed" in result.stdout
    assert result.stderr == ""
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS

    expected_calls = 2
    assert len(async_runner.calls) == expected_calls
    tc_call, test_call = async_runner.calls
    assert tc_call.argv[1] == "typecheck"
    assert test_call.argv[1] == "test"
    assert "--main=counter" in test_call.argv
    assert "--match=incrementTest" in test_call.argv
    assert "--max-samples=10" in test_call.argv
    assert any(tok.startswith("--out=") for tok in test_call.argv)
    assert test_call.argv[-1] == str((specs / "counter.qnt").resolve())
    assert tc_call.env is not None
    assert test_call.env is not None
    assert tc_call.env["QUINT_HOME"] == test_call.env["QUINT_HOME"]
    eval_path = Path(test_call.env["QUINT_HOME"]) / "rust-evaluator-v0.8.0" / "quint_evaluator"
    assert eval_path.is_file()

    # Second run reuses both cached Quint binary and cached Rust evaluator with 0 downloads.
    second = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")
    assert second.exit_code == 0, second.output
    assert len(downloader.calls) == EXPECTED_TWO_DOWNLOADS


def test_cli_check_names_every_failing_spec_test_and_continues_across_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing spec test fails `check`, names the test(s), and runs remaining targets."""
    project = tmp_path / "project"
    specs = project / "specs"
    specs.mkdir(parents=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[tests]]\n"
        'name = "failing-suite"\n'
        'spec = "specs/counter.qnt"\n'
        'match = "bad"\n'
        "\n"
        "[[tests]]\n"
        'name = "passing-suite"\n'
        'spec = "specs/counter.qnt"\n'
        'match = "good"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    def handle(request: ProcessRequest) -> ProcessResult:
        if request.argv[1] == "typecheck":
            return ProcessResult(returncode=0, stdout="", stderr="")
        if "--match=bad" in request.argv:
            _write_out_json(
                request,
                {
                    "stage": "testing",
                    "message": "Tests failed",
                    "passed": ["okOne"],
                    "failed": ["badFirstTest", "badSecondTest"],
                    "ignored": [],
                },
            )
            return ProcessResult(returncode=1, stdout="", stderr="")
        _write_out_json(
            request,
            {"stage": "testing", "passed": ["goodTest"], "failed": [], "ignored": []},
        )
        return ProcessResult(returncode=0, stdout="", stderr="")

    async_runner = FakeProcessRunner(handle)
    runtime, _, _ = _make_runtime(tmp_path, process_runner=async_runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    expected_calls = 3
    assert result.exit_code == 1
    assert len(async_runner.calls) == expected_calls
    assert "PASS specs/counter.qnt" in result.stdout
    assert "PASS test passing-suite (1 passed)" in result.stdout
    assert "FAIL test failing-suite" in result.stderr
    assert "FAIL badFirstTest" in result.stderr
    assert "FAIL badSecondTest" in result.stderr
    assert "2 test target(s): 1 passed, 1 failed" in result.stderr


def test_cli_check_skips_tests_when_typechecking_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When any spec fails typechecking, `check` skips the `quint test` phase."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    assert _cli_runner().invoke(cli_module.app, ["init"], prog_name="smolquint").exit_code == 0

    def handle(_request: ProcessRequest) -> ProcessResult:
        return ProcessResult(returncode=1, stdout="", stderr="Error [QNT000]: type error")

    async_runner = FakeProcessRunner(handle)
    runtime, _, _ = _make_runtime(tmp_path, process_runner=async_runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert len(async_runner.calls) == 1
    assert async_runner.calls[0].argv[1] == "typecheck"


def test_cli_check_fails_before_downloading_when_test_spec_file_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing spec referenced only in `[[tests]]` fails before any download."""
    project = tmp_path / "project"
    specs = project / "specs"
    specs.mkdir(parents=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / CONFIG_FILENAME).write_text(
        'specs = ["specs/counter.qnt"]\n[[tests]]\nspec = "specs/missing_test.qnt"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    async_runner = FakeProcessRunner()
    runtime, downloader, _ = _make_runtime(tmp_path, process_runner=async_runner)
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert "specs/missing_test.qnt" in result.stderr
    assert downloader.calls == []
    assert async_runner.calls == []


def _contract_error_response(request: ProcessRequest) -> ProcessResult:
    """Scripted responses for `quint test` tool/contract error cases."""
    if request.argv[1] == "typecheck":
        return ProcessResult(returncode=0, stdout="", stderr="")
    match_name = next(
        tok.removeprefix("--match=") for tok in request.argv if tok.startswith("--match=")
    )
    json_cases: dict[str, tuple[object, int]] = {
        "no_match": (
            {
                "stage": "testing",
                "message": "no tests matched --match 'no_match'",
                "passed": [],
                "failed": [],
            },
            1,
        ),
        "wrong_stage": ({"stage": "typechecking", "message": "typechecking failed"}, 1),
        "rc2_with_failed": (
            {"stage": "testing", "passed": [], "failed": ["flakyTest"], "ignored": []},
            2,
        ),
        "bad_schema_ok": ({"stage": "testing", "passed": [123], "failed": []}, 0),
    }
    if match_name in json_cases:
        payload, rc = json_cases[match_name]
        _write_out_json(request, payload)
        return ProcessResult(returncode=rc, stdout="", stderr="")
    if match_name == "bad_json":
        _out_path_from_argv(request.argv).write_text("{not-json", encoding="utf-8")
        return ProcessResult(returncode=0, stdout="", stderr="")

    direct_cases: dict[str, ProcessResult] = {
        "missing_out_fail": ProcessResult(returncode=1, stdout="", stderr="crash before --out"),
        "missing_out_ok": ProcessResult(returncode=0, stdout="", stderr=""),
        "timeout": ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True),
        "signal_kill": ProcessResult(returncode=-signal.SIGKILL, stdout="", stderr=""),
    }
    if match_name in direct_cases:
        return direct_cases[match_name]

    msg = "Failed to start quint"
    raise ToolExecutionError(msg)


def test_cli_check_reports_test_tool_and_out_json_contract_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing/bad `--out`, no-match, wrong stage, rc!=1, timeout, signal, and launch fail."""
    project = tmp_path / "project"
    specs = project / "specs"
    specs.mkdir(parents=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    cases = [
        "no_match",
        "wrong_stage",
        "rc2_with_failed",
        "missing_out_fail",
        "missing_out_ok",
        "bad_json",
        "bad_schema_ok",
        "timeout",
        "signal_kill",
        "launch_error",
    ]
    toml_lines = ["schema_version = 1", 'specs = ["specs/counter.qnt"]']
    for name in cases:
        toml_lines.extend(
            [
                "[[tests]]",
                f'name = "{name}"',
                'spec = "specs/counter.qnt"',
                f'match = "{name}"',
            ]
        )
    (project / CONFIG_FILENAME).write_text("\n".join(toml_lines) + "\n", encoding="utf-8")
    monkeypatch.chdir(project)

    async_runner = FakeProcessRunner(_contract_error_response)
    runtime, _, _ = _make_runtime(
        tmp_path,
        process_runner=async_runner,
    )
    monkeypatch.setattr(cli_module, "_build_runtime", lambda: runtime)

    result = _cli_runner().invoke(cli_module.app, ["check"], prog_name="smolquint")

    assert result.exit_code == 1
    assert len(async_runner.calls) == 1 + len(cases)
    for name in cases:
        assert f"FAIL test {name}" in result.stderr
    assert "no tests matched" in result.stderr
    assert "typechecking failed" in result.stderr
    assert "tool error (testing): quint test exited 2" in result.stderr
    assert "FAIL flakyTest" not in result.stderr
    assert "crash before --out" in result.stderr
    assert "valid --out JSON" in result.stderr
    assert "timed out" in result.stderr
    assert "SIGKILL" in result.stderr
    assert "Failed to start quint" in result.stderr


# ------------------------------------------------ `typecheck_spec_ir` tests ---


def test_quint_module_does_not_expose_removed_parse_spec_helpers() -> None:
    """R3 removed separate `quint parse --out` helpers in favour of `quint typecheck --out`."""
    import smolquint.quint as quint_module  # noqa: PLC0415  Direct module contract check.

    for removed in (
        "parse_spec",
        "ParseSpecResult",
        "_build_parse_request",
        "_interpret_parse_report",
    ):
        assert not hasattr(quint_module, removed), f"{removed} should be removed per R3"


@pytest.mark.anyio
async def test_typecheck_spec_ir_builds_isolated_request_and_returns_ir(tmp_path: Path) -> None:
    """`typecheck_spec_ir` runs `quint typecheck --out=<tmp>` cleanly and returns IR JSON."""
    from smolquint.quint import (  # noqa: PLC0415  Direct unit test.
        QuintToolchain,
        typecheck_spec_ir,
    )

    project = tmp_path / "project"
    specs = project / "specs"
    specs.mkdir(parents=True)
    spec_file = specs / "counter.qnt"
    spec_file.write_text("module counter { var count: int }\n", encoding="utf-8")
    quint_bin = tmp_path / "cache" / "quint"
    quint_home = tmp_path / "cache" / "quint-home"
    quint_bin.parent.mkdir(parents=True)
    quint_home.mkdir(parents=True)
    quint_bin.write_bytes(FAKE_QUINT_BYTES)

    expected_payload: dict[str, object] = {
        "stage": "typechecking",
        "warnings": [],
        "modules": [{"id": 1, "name": "counter", "declarations": []}],
        "table": {},
        "types": {},
        "effects": {},
        "errors": [],
    }
    observed_out_paths: list[Path] = []

    def handle(request: ProcessRequest) -> ProcessResult:
        out_path = _out_path_from_argv(request.argv)
        observed_out_paths.append(out_path)
        _write_out_json(request, expected_payload)
        return ProcessResult(returncode=0, stdout="", stderr="")

    runner = FakeProcessRunner(handle)
    before_entries = sorted(p.relative_to(project) for p in project.rglob("*"))
    expected_timeout = 45.0
    result = await typecheck_spec_ir(
        toolchain=QuintToolchain(binary=quint_bin, quint_home=quint_home),
        project_root=project,
        spec_relpath=Path("specs/counter.qnt"),
        runner=runner,
        timeout_seconds=expected_timeout,
    )

    assert result.passed is True
    assert result.tool_error is False
    assert result.error is None
    assert result.returncode == 0
    assert result.spec == Path("specs/counter.qnt")
    assert result.data == expected_payload

    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call.argv[0] == str(quint_bin.resolve())
    assert call.argv[1] == "typecheck"
    assert call.argv[2].startswith("--out=")
    assert call.argv[3] == str(spec_file.resolve())
    assert call.cwd == project.resolve()
    assert call.timeout_seconds == expected_timeout
    assert call.env is not None
    assert set(call.env) == {"PATH", "HOME", "TMPDIR", "QUINT_HOME"}
    for key in ("HOME", "TMPDIR", "QUINT_HOME"):
        assert "//" not in call.env[key]
        assert Path(call.env[key]).is_absolute()

    assert len(observed_out_paths) == 1
    assert not observed_out_paths[0].resolve().is_relative_to(project.resolve())
    assert not observed_out_paths[0].exists()
    assert sorted(p.relative_to(project) for p in project.rglob("*")) == before_entries


def _typecheck_ir_error_response(case: str, request: ProcessRequest) -> ProcessResult:
    """Scripted responses for `quint typecheck --out` error cases."""
    json_cases: dict[str, tuple[object, int]] = {
        "wrong_stage_ok": ({"stage": "parsing", "modules": [], "table": {}}, 0),
        "missing_modules_ok": ({"stage": "typechecking", "table": {}}, 0),
        "bad_module_entry_ok": (
            {"stage": "typechecking", "modules": ["not-a-dict"], "table": {}},
            0,
        ),
        "missing_table_ok": ({"stage": "typechecking", "modules": []}, 0),
        "nonempty_errors_ok": (
            {
                "stage": "typechecking",
                "modules": [],
                "table": {},
                "errors": [{"explanation": "unexpected"}],
            },
            0,
        ),
        "exit1_explanation": (
            {
                "stage": "typechecking",
                "errors": [{"explanation": "Couldn't unify int and str", "locs": []}],
            },
            1,
        ),
        "exit1_multi_explanation": (
            {
                "stage": "typechecking",
                "errors": [
                    {"explanation": "First type error"},
                    {"explanation": "Second type error"},
                ],
            },
            1,
        ),
        "exit1_message_fallback": (
            {"stage": "parsing", "errors": [], "message": "unexpected token"},
            1,
        ),
        "exit1_entry_message": (
            {"stage": "typechecking", "errors": ["ignored", {"message": "from entry message"}]},
            1,
        ),
        "exit1_non_list_errors": (
            {"stage": "typechecking", "errors": "malformed"},
            1,
        ),
        "exit1_no_detail": ({"stage": "typechecking", "errors": []}, 1),
        "exit2_with_explanation": (
            {"stage": "typechecking", "errors": [{"explanation": "fatal flag error"}]},
            2,
        ),
    }
    if case in json_cases:
        payload, rc = json_cases[case]
        _write_out_json(request, payload)
        return ProcessResult(returncode=rc, stdout="", stderr="")
    if case == "bad_json_ok":
        _out_path_from_argv(request.argv).write_text("{not-json", encoding="utf-8")
        return ProcessResult(returncode=0, stdout="", stderr="")
    direct_cases: dict[str, ProcessResult] = {
        "missing_out_ok": ProcessResult(returncode=0, stdout="", stderr=""),
        "exit1_missing_out": ProcessResult(returncode=1, stdout="", stderr="crash"),
        "timeout": ProcessResult(returncode=-15, stdout="", stderr="", timed_out=True),
        "signal_kill": ProcessResult(returncode=-signal.SIGKILL, stdout="", stderr=""),
    }
    if case in direct_cases:
        return direct_cases[case]
    msg = "Failed to start quint"
    raise ToolExecutionError(msg)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected_error", "expected_tool_error"),
    [
        ("missing_out_ok", "valid --out JSON", True),
        ("bad_json_ok", "valid --out JSON", True),
        ("wrong_stage_ok", "unexpected --out JSON", True),
        ("missing_modules_ok", "unexpected --out JSON", True),
        ("bad_module_entry_ok", "unexpected --out JSON", True),
        ("missing_table_ok", "unexpected --out JSON", True),
        ("nonempty_errors_ok", "unexpected --out JSON", True),
        ("exit1_explanation", "Couldn't unify int and str", False),
        ("exit1_multi_explanation", "First type error\nSecond type error", False),
        ("exit1_message_fallback", "unexpected token", False),
        ("exit1_entry_message", "from entry message", False),
        ("exit1_non_list_errors", "quint typecheck exited 1 in stage 'typechecking'", True),
        ("exit1_no_detail", "quint typecheck exited 1 in stage 'typechecking'", True),
        ("exit2_with_explanation", "fatal flag error", True),
        ("exit1_missing_out", "without a valid --out JSON", True),
        ("timeout", "timed out", True),
        ("signal_kill", "SIGKILL", True),
        ("launch_error", "Failed to start quint", True),
    ],
)
async def test_typecheck_spec_ir_reports_errors_explanations_and_tool_failures(
    tmp_path: Path,
    case: str,
    expected_error: str,
    *,
    expected_tool_error: bool,
) -> None:
    """`typecheck_spec_ir` extracts `errors[].explanation` and surfaces contract/tool failures."""
    from smolquint.quint import (  # noqa: PLC0415  Direct unit test.
        QuintToolchain,
        typecheck_spec_ir,
    )

    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    toolchain = QuintToolchain(binary=tmp_path / "quint", quint_home=tmp_path / "quint-home")

    result = await typecheck_spec_ir(
        toolchain=toolchain,
        project_root=project,
        spec_relpath=Path("specs/counter.qnt"),
        runner=FakeProcessRunner(lambda req: _typecheck_ir_error_response(case, req)),
        timeout_seconds=30.0,
    )

    assert result.passed is False
    assert result.tool_error is expected_tool_error
    assert result.data is None
    assert result.error is not None
    assert expected_error in result.error
