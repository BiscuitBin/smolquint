# Copyright 2026 Steven Cutting
"""Live end-to-end smoke check running pinned Quint, evaluator, JRE, and Apalache on fixtures.

This script downloads the pinned Quint binary, Rust evaluator, Eclipse Temurin
21 JRE, and Apalache archives over HTTPS, verifies their SHA-256 digests into a
per-user cache, confirms warm cache reuse with outbound network blocked (with
negative controls on empty caches), exercises `smolquint init`, `smolquint quint …`
passthrough, `smolquint check` (passing and failing typechecks and spec tests),
`smolquint verify` (holding, violated, and tool-error instances), `smolquint
doctor --json` across all cached pins, and runs both committed fixture
installation routes (`fixtures/non-python` via `uvx` and `fixtures/python-dev`
as a Python dev dependency) against a locally built wheel. Because it requires
network access, it runs only via `just live` and the non-required
`.github/workflows/live.yml` job — never in `just check`.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "fixtures" / "basic"
VERIFY_FIXTURE_DIR = REPO_ROOT / "fixtures" / "verify"
NON_PYTHON_FIXTURE_DIR = REPO_ROOT / "fixtures" / "non-python"
PYTHON_DEV_FIXTURE_DIR = REPO_ROOT / "fixtures" / "python-dev"
PROXY_ENV_NAMES = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy"})
STRIPPED_SUBPROJECT_ENV_VARS = frozenset(
    {
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
    }
)
POISON_PROXY = "http://127.0.0.1:1"
TYPE_ERR_SPEC = 'module type_err {\n  val bad: int = "not an int"\n}\n'
VERIFY_EXIT_OK = 0
VERIFY_EXIT_VIOLATION = 1
VERIFY_EXIT_TOOL_ERROR = 3


class _LiveSmokeError(Exception):
    """Raised when a live smoke assertion fails."""


def _smolquint_bin() -> str:
    """Locate the installed `smolquint` console script beside the active interpreter."""
    candidate = shutil.which("smolquint", path=str(Path(sys.executable).parent))
    if candidate is None:
        msg = f"smolquint console script not found beside {sys.executable}"
        raise _LiveSmokeError(msg)
    return candidate


def _tool_bin(name: str) -> str:
    """Locate an external CLI executable (`uv` or `uvx`) on PATH."""
    resolved = shutil.which(name)
    if resolved is None:
        msg = f"{name} executable not found on PATH"
        raise _LiveSmokeError(msg)
    return resolved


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


def _run_cmd(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell and return captured output."""
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_smolquint(
    smolquint_bin: str,
    args: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run `smolquint` without a shell and return captured output."""
    return _run_cmd([smolquint_bin, *args], cwd=cwd, env=env)


def _base_env(cache_dir: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Construct an isolated environment pointing the per-user cache at `cache_dir`."""
    env = os.environ.copy()
    env["SMOLQUINT_CACHE_DIR"] = str(cache_dir)
    if extra:
        env.update(extra)
    return env


def _clean_subproject_env(
    cache_dir: Path,
    *,
    offline: bool = False,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct an env for `uv`/`uvx` subprojects free of the repo's active `.venv`."""
    base = _offline_env(cache_dir) if offline else _base_env(cache_dir)
    env = {k: v for k, v in base.items() if k not in STRIPPED_SUBPROJECT_ENV_VARS}
    if offline:
        env["UV_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env


def _offline_env(cache_dir: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Construct an environment blocking outbound HTTP/HTTPS regardless of inherited proxies."""
    env = {k: v for k, v in os.environ.items() if k.lower() not in PROXY_ENV_NAMES}
    env["SMOLQUINT_CACHE_DIR"] = str(cache_dir)
    proxy_vars = (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    )
    for var in proxy_vars:
        env[var] = POISON_PROXY
    if extra:
        env.update(extra)
    return env


def _assert_no_leftover_server(cache_dir: Path) -> None:
    """Confirm no background Java/Apalache process referencing `cache_dir` remains alive."""
    pgrep = shutil.which("pgrep")
    if pgrep is None:
        return
    probe = subprocess.run(
        [pgrep, "-u", str(os.getuid()), "-f", str(cache_dir.resolve())],
        capture_output=True,
        text=True,
        check=False,
    )
    pids = [
        int(line)
        for line in probe.stdout.splitlines()
        if line.strip().isdigit() and int(line) != os.getpid()
    ]
    if pids:
        msg = f"leftover processes referencing {cache_dir}: {pids}"
        raise _LiveSmokeError(msg)


def _check_init_and_cold_then_warm_cache(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
) -> None:
    """Exercise `init`, refusal on overwrite, cold download, TMPDIR normalization, and reuse."""
    init_project = work_root / "init-project"
    init_project.mkdir()

    env = _base_env(cache_dir)
    first_init = _run_smolquint(smolquint_bin, ["init"], cwd=init_project, env=env)
    if first_init.returncode != 0:
        msg = f"smolquint init failed: {first_init.stdout}{first_init.stderr}"
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: smolquint init created smolquint.toml and specs/counter.qnt\n")

    second_init = _run_smolquint(smolquint_bin, ["init"], cwd=init_project, env=env)
    if second_init.returncode == 0:
        msg = "smolquint init unexpectedly overwrote existing smolquint.toml"
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: smolquint init refused to overwrite existing smolquint.toml\n")

    # Exercise decision 0011 E7: ambient TMPDIR with interior `//` and trailing `/`.
    tricky_tmp = work_root / "tricky-tmp"
    tricky_tmp.mkdir()
    cold_env = _base_env(cache_dir, extra={"TMPDIR": f"{work_root}//tricky-tmp/"})
    before_files = sorted(p.relative_to(init_project) for p in init_project.rglob("*"))

    cold_check = _run_smolquint(smolquint_bin, ["check"], cwd=init_project, env=cold_env)
    if (
        cold_check.returncode != 0
        or "PASS specs/counter.qnt" not in cold_check.stdout
        or "PASS test specs/counter.qnt (1 passed)" not in cold_check.stdout
    ):
        msg = (
            f"cold smolquint check failed (rc={cold_check.returncode}):\n"
            f"stdout:\n{cold_check.stdout}\nstderr:\n{cold_check.stderr}"
        )
        raise _LiveSmokeError(msg)

    after_files = sorted(p.relative_to(init_project) for p in init_project.rglob("*"))
    if after_files != before_files:
        msg = f"smolquint check wrote into project directory: {after_files}"
        raise _LiveSmokeError(msg)

    cached_bins = [p for p in cache_dir.rglob("quint") if p.is_file()]
    if len(cached_bins) != 1:
        msg = f"expected one cached quint binary under {cache_dir}, found: {cached_bins}"
        raise _LiveSmokeError(msg)
    cached_evals = [
        p for p in cache_dir.rglob("quint_evaluator") if p.is_file() and not p.is_symlink()
    ]
    if len(cached_evals) != 1:
        msg = f"expected one cached quint_evaluator under {cache_dir}, found: {cached_evals}"
        raise _LiveSmokeError(msg)
    sys.stdout.write(
        f"live: cold check passed and cached quint ({cached_bins[0]}) "
        f"and evaluator ({cached_evals[0]})\n"
    )

    _check_offline_and_warm_cache(smolquint_bin, init_project, work_root, cache_dir)


def _check_offline_and_warm_cache(
    smolquint_bin: str,
    project_dir: Path,
    work_root: Path,
    cache_dir: Path,
) -> None:
    """Prove offline negative control, warm cache reuse, and `smolquint quint` passthrough."""
    empty_offline_cache = work_root / "empty-offline-cache"
    empty_offline_cache.mkdir()
    miss_proc = _run_smolquint(
        smolquint_bin,
        ["check"],
        cwd=project_dir,
        env=_offline_env(empty_offline_cache),
    )
    if miss_proc.returncode == 0:
        msg = "offline negative control unexpectedly succeeded against an empty cache"
        raise _LiveSmokeError(msg)
    stray_bins = [p for p in empty_offline_cache.rglob("quint") if p.is_file()]
    if stray_bins:
        msg = f"offline negative control left cached binaries behind: {stray_bins}"
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: offline negative control failed as expected on empty cache\n")

    # Warm run under the proven-offline environment must reuse both cached tools.
    warm_env = _offline_env(cache_dir, extra={"QUINT_HOME": "/nonexistent-user-quint-home"})
    warm_check = _run_smolquint(smolquint_bin, ["check"], cwd=project_dir, env=warm_env)
    if (
        warm_check.returncode != 0
        or "PASS specs/counter.qnt" not in warm_check.stdout
        or "PASS test specs/counter.qnt (1 passed)" not in warm_check.stdout
    ):
        msg = (
            f"warm offline smolquint check failed (rc={warm_check.returncode}):\n"
            f"stdout:\n{warm_check.stdout}\nstderr:\n{warm_check.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: warm check reused quint + evaluator offline with zero downloads\n")

    _check_passthrough_offline(smolquint_bin, project_dir, warm_env)


def _check_passthrough_offline(
    smolquint_bin: str,
    project_dir: Path,
    warm_env: dict[str, str],
) -> None:
    """Exercise `smolquint quint …` passthrough offline with poisoned ambient QUINT_HOME."""
    version_proc = _run_smolquint(
        smolquint_bin,
        ["quint", "--version"],
        cwd=project_dir,
        env=warm_env,
    )
    if version_proc.returncode != 0 or version_proc.stdout.strip() != "0.35.0":
        msg = (
            f"smolquint quint --version failed (rc={version_proc.returncode}): "
            f"stdout={version_proc.stdout!r}, stderr={version_proc.stderr!r}"
        )
        raise _LiveSmokeError(msg)

    test_pass_proc = _run_smolquint(
        smolquint_bin,
        ["quint", "test", "--main=counter", "specs/counter.qnt"],
        cwd=project_dir,
        env=warm_env,
    )
    if test_pass_proc.returncode != 0 or "incrementTest" not in test_pass_proc.stdout:
        msg = (
            f"smolquint quint test failed (rc={test_pass_proc.returncode}): "
            f"stdout={test_pass_proc.stdout!r}, stderr={test_pass_proc.stderr!r}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: smolquint quint passthrough forwarded args/output/exit code offline\n")


def _check_fixture_project_pass_and_fail(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
) -> None:
    """Exercise `smolquint check` on fixtures/basic: passing test, failing test, and type error."""
    fixture_copy = work_root / "fixture-basic"
    shutil.copytree(FIXTURE_DIR, fixture_copy)

    offline_env = _offline_env(cache_dir)
    ok_proc = _run_smolquint(smolquint_bin, ["check"], cwd=fixture_copy, env=offline_env)
    if (
        ok_proc.returncode != 0
        or "PASS specs/counter.qnt" not in ok_proc.stdout
        or "PASS test specs/counter.qnt (1 passed)" not in ok_proc.stdout
    ):
        msg = (
            f"fixture check failed (rc={ok_proc.returncode}):\n"
            f"stdout:\n{ok_proc.stdout}\nstderr:\n{ok_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: fixtures/basic typechecked and passed spec test cleanly\n")

    # Add a failing spec test and confirm `smolquint check` fails and names it.
    counter_path = fixture_copy / "specs" / "counter.qnt"
    original_counter = counter_path.read_text(encoding="utf-8")
    head, _sep, tail = original_counter.rpartition("}")
    counter_with_fail = f"{head}\n  run brokenTest = init.then(step).expect(count == 99)\n}}{tail}"
    counter_path.write_text(counter_with_fail, encoding="utf-8")

    fail_test_proc = _run_smolquint(smolquint_bin, ["check"], cwd=fixture_copy, env=offline_env)
    if fail_test_proc.returncode == 0:
        msg = "expected brokenTest to fail smolquint check, but check exited 0"
        raise _LiveSmokeError(msg)
    if "PASS specs/counter.qnt" not in fail_test_proc.stdout:
        msg = f"expected PASS specs/counter.qnt in stdout, got: {fail_test_proc.stdout!r}"
        raise _LiveSmokeError(msg)
    if (
        "FAIL test specs/counter.qnt" not in fail_test_proc.stderr
        or "FAIL brokenTest" not in fail_test_proc.stderr
    ):
        msg = f"expected FAIL brokenTest in stderr, got: {fail_test_proc.stderr!r}"
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: failing spec test reported accurately naming brokenTest\n")

    # Restore passing counter.qnt and add a type-error spec.
    counter_path.write_text(original_counter, encoding="utf-8")
    bad_spec = fixture_copy / "specs" / "type_err.qnt"
    bad_spec.write_text(TYPE_ERR_SPEC, encoding="utf-8")
    (fixture_copy / "smolquint.toml").write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt", "specs/type_err.qnt"]\n',
        encoding="utf-8",
    )

    fail_proc = _run_smolquint(smolquint_bin, ["check"], cwd=fixture_copy, env=offline_env)
    if fail_proc.returncode == 0:
        msg = "expected type_err.qnt to fail typecheck, but smolquint check exited 0"
        raise _LiveSmokeError(msg)
    if "PASS specs/counter.qnt" not in fail_proc.stdout:
        msg = f"expected PASS specs/counter.qnt in stdout, got: {fail_proc.stdout!r}"
        raise _LiveSmokeError(msg)
    if "FAIL specs/type_err.qnt" not in fail_proc.stderr:
        msg = f"expected FAIL specs/type_err.qnt in stderr, got: {fail_proc.stderr!r}"
        raise _LiveSmokeError(msg)

    passthrough_fail = _run_smolquint(
        smolquint_bin,
        ["quint", "typecheck", "specs/type_err.qnt"],
        cwd=fixture_copy,
        env=offline_env,
    )
    if passthrough_fail.returncode != 1:
        msg = (
            "expected smolquint quint typecheck on bad spec to exit 1, "
            f"got {passthrough_fail.returncode}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: failing spec reported accurately against specs/type_err.qnt\n")


def _assert_verify_mixed_output(proc: subprocess.CompletedProcess[str], label: str) -> None:
    """Assert `fixtures/verify` reported held instance/canary/witness and one violated instance."""
    if proc.returncode != VERIFY_EXIT_VIOLATION:
        msg = (
            f"{label}: expected exit {VERIFY_EXIT_VIOLATION}, got {proc.returncode}:\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    for expected_stdout in (
        "HELD instance:counter_holds",
        "HELD canary:counter_holds:canary_reaches_one",
        "HELD witness:counter_holds:reached_cap",
        "HELD canary:counter_violated:canary_reaches_one",
    ):
        if expected_stdout not in proc.stdout:
            msg = f"{label}: missing {expected_stdout!r} in stdout: {proc.stdout!r}"
            raise _LiveSmokeError(msg)
    if "VIOLATED instance:counter_violated" not in proc.stderr:
        msg = f"{label}: missing VIOLATED instance:counter_violated in stderr: {proc.stderr!r}"
        raise _LiveSmokeError(msg)
    if "found a counterexample" not in proc.stderr:
        msg = f"{label}: missing counterexample detail in stderr: {proc.stderr!r}"
        raise _LiveSmokeError(msg)
    if "4 held, 1 violated, 0 tool error(s)" not in proc.stderr:
        msg = f"{label}: unexpected verify summary in stderr: {proc.stderr!r}"
        raise _LiveSmokeError(msg)


def _check_doctor_reports_all_cached_tools_valid(
    smolquint_bin: str,
    cwd: Path,
    cache_dir: Path,
) -> None:
    """Confirm `smolquint doctor --json` validates quint, rust-evaluator, jre, and apalache."""
    doctor_proc = _run_smolquint(
        smolquint_bin,
        ["doctor", "--json"],
        cwd=cwd,
        env=_offline_env(cache_dir),
    )
    if doctor_proc.returncode != 0:
        msg = f"smolquint doctor --json failed: {doctor_proc.stdout}{doctor_proc.stderr}"
        raise _LiveSmokeError(msg)
    payload = json.loads(doctor_proc.stdout)
    by_name = {item["name"]: item for item in payload["tools"]}
    for tool_name in ("quint", "rust-evaluator", "jre", "apalache"):
        entry = by_name.get(tool_name)
        if entry is None or entry.get("state") != "valid" or entry.get("matches_pin") is not True:
            msg = f"doctor did not report {tool_name!r} valid in live cache: {entry!r}"
            raise _LiveSmokeError(msg)
    sys.stdout.write(
        "live: smolquint doctor --json validated quint, rust-evaluator, jre, and apalache\n"
    )


def _check_verify_fixture(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
) -> None:
    """Exercise cold/warm `smolquint verify` on fixtures/verify (held, violated, tool error)."""
    verify_copy = work_root / "fixture-verify"
    shutil.copytree(VERIFY_FIXTURE_DIR, verify_copy)
    before_files = sorted(p.relative_to(verify_copy) for p in verify_copy.rglob("*"))

    # Cold verify downloads pinned Temurin 21 JRE and Apalache into cache_dir.
    cold_verify = _run_smolquint(
        smolquint_bin,
        ["verify"],
        cwd=verify_copy,
        env=_base_env(cache_dir),
    )
    _assert_verify_mixed_output(cold_verify, "cold verify")

    after_files = sorted(p.relative_to(verify_copy) for p in verify_copy.rglob("*"))
    if after_files != before_files:
        msg = f"smolquint verify wrote into project directory: {after_files}"
        raise _LiveSmokeError(msg)

    jre_bins = [p for p in (cache_dir / "tools" / "jre").rglob("java") if p.is_file()]
    apalache_bins = [
        p for p in (cache_dir / "tools" / "apalache").rglob("apalache-mc") if p.is_file()
    ]
    if len(jre_bins) != 1 or len(apalache_bins) != 1:
        msg = (
            f"expected cached JRE and Apalache under {cache_dir}, got {jre_bins}, {apalache_bins}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write(
        "live: cold verify cached JRE and Apalache and reported "
        "counter_holds (+canary+witness)=HELD, counter_violated=VIOLATED (exit 1)\n"
    )

    _check_doctor_reports_all_cached_tools_valid(smolquint_bin, verify_copy, cache_dir)

    # Offline negative control on an empty cache must fail with exit 3 (tool error).
    empty_verify_cache = work_root / "empty-verify-offline-cache"
    empty_verify_cache.mkdir()
    miss_verify = _run_smolquint(
        smolquint_bin,
        ["verify"],
        cwd=verify_copy,
        env=_offline_env(empty_verify_cache),
    )
    if miss_verify.returncode != VERIFY_EXIT_TOOL_ERROR:
        msg = (
            f"offline verify negative control expected exit {VERIFY_EXIT_TOOL_ERROR}, "
            f"got {miss_verify.returncode}: {miss_verify.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: offline verify negative control failed with exit 3 on empty cache\n")

    # Warm offline verify reuses cached Quint, JRE, and Apalache on holding + violated fixture.
    offline_env = _offline_env(cache_dir)
    warm_verify = _run_smolquint(smolquint_bin, ["verify"], cwd=verify_copy, env=offline_env)
    _assert_verify_mixed_output(warm_verify, "warm offline verify")
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write("live: warm offline verify reused Quint/JRE/Apalache cache cleanly\n")

    # Holding-only project (instance + canary + witness) must exit 0.
    ok_only = work_root / "fixture-verify-ok"
    shutil.copytree(VERIFY_FIXTURE_DIR, ok_only)
    (ok_only / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\nwitnesses = ["reached_cap"]\n',
        encoding="utf-8",
    )
    ok_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=ok_only, env=offline_env)
    if (
        ok_proc.returncode != VERIFY_EXIT_OK
        or "HELD instance:counter_holds" not in ok_proc.stdout
        or "HELD canary:counter_holds:canary_reaches_one" not in ok_proc.stdout
        or "HELD witness:counter_holds:reached_cap" not in ok_proc.stdout
    ):
        msg = (
            f"holding-only verify expected exit 0, got {ok_proc.returncode}:\n"
            f"stdout:\n{ok_proc.stdout}\nstderr:\n{ok_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: holding-only verify (instance + canary + witness) exited 0\n")

    _check_starter_init_verify(smolquint_bin, work_root / "init-project", cache_dir, offline_env)
    _check_canary_and_witness_live(smolquint_bin, work_root, cache_dir, offline_env)
    _check_verify_tool_error(smolquint_bin, work_root, cache_dir, offline_env)
    _check_verify_mutants(smolquint_bin, work_root, cache_dir, offline_env)
    _check_verify_split(smolquint_bin, work_root, cache_dir, offline_env)


def _check_verify_tool_error(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
    offline_env: dict[str, str],
) -> None:
    """Confirm spec/argument tool errors in `smolquint verify` exit 3 distinctly from exit 1."""
    err_copy = work_root / "fixture-verify-err"
    shutil.copytree(VERIFY_FIXTURE_DIR, err_copy)
    (err_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_missing_inv"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["no_such_invariant"]\n'
        'canary = "canary_reaches_one"\n',
        encoding="utf-8",
    )
    err_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=err_copy, env=offline_env)
    if (
        err_proc.returncode != VERIFY_EXIT_TOOL_ERROR
        or "TOOL_ERROR instance:counter_missing_inv" not in err_proc.stderr
    ):
        msg = (
            f"tool-error verify expected exit {VERIFY_EXIT_TOOL_ERROR}, "
            f"got {err_proc.returncode}:\n"
            f"stdout:\n{err_proc.stdout}\nstderr:\n{err_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write("live: tool-error verify exited 3 distinctly from violation exit 1\n")


def _check_verify_split(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
    offline_env: dict[str, str],
) -> None:
    """Exercise split `smolquint verify --part N/M --receipt` and offline `verify join`."""
    split_copy = work_root / "fixture-verify-split"
    shutil.copytree(VERIFY_FIXTURE_DIR, split_copy)
    (split_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        'witnesses = ["reached_cap"]\n'
        "[[verify.mutants]]\n"
        'name = "exceed_bound"\n'
        'instance = "counter_holds"\n'
        'patch = "mutants/exceed_bound.patch"\n',
        encoding="utf-8",
    )
    receipts_dir = work_root / "split-receipts"
    receipt_1 = receipts_dir / "part-1.json"
    receipt_2 = receipts_dir / "part-2.json"

    for part_label, receipt_path in (("1/2", receipt_1), ("2/2", receipt_2)):
        part_proc = _run_smolquint(
            smolquint_bin,
            ["verify", "--part", part_label, "--receipt", str(receipt_path)],
            cwd=split_copy,
            env=offline_env,
        )
        if part_proc.returncode != VERIFY_EXIT_OK or not receipt_path.is_file():
            msg = (
                f"split verify part {part_label} expected exit {VERIFY_EXIT_OK} and receipt, "
                f"got rc={part_proc.returncode}:\n"
                f"stdout:\n{part_proc.stdout}\nstderr:\n{part_proc.stderr}"
            )
            raise _LiveSmokeError(msg)

    _assert_no_leftover_server(cache_dir)

    join_ok = _run_smolquint(
        smolquint_bin,
        ["verify", "join", str(receipt_1), str(receipt_2)],
        cwd=split_copy,
        env=offline_env,
    )
    if (
        join_ok.returncode != VERIFY_EXIT_OK
        or "Joined 2 receipt(s), 4/4 check(s): 4 held" not in join_ok.stdout
    ):
        msg = (
            f"split verify join expected exit {VERIFY_EXIT_OK}, got {join_ok.returncode}:\n"
            f"stdout:\n{join_ok.stdout}\nstderr:\n{join_ok.stderr}"
        )
        raise _LiveSmokeError(msg)

    join_missing = _run_smolquint(
        smolquint_bin,
        ["verify", "join", str(receipt_1)],
        cwd=split_copy,
        env=offline_env,
    )
    if (
        join_missing.returncode != VERIFY_EXIT_TOOL_ERROR
        or "Missing receipt(s) for part(s): 2/2" not in join_missing.stderr
    ):
        msg = (
            f"split verify join (missing part) expected exit {VERIFY_EXIT_TOOL_ERROR}, "
            f"got {join_missing.returncode}:\n"
            f"stdout:\n{join_missing.stdout}\nstderr:\n{join_missing.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write(
        "live: split verify (1/2 + 2/2 across instance/canary/witness/mutant) "
        "joined cleanly (exit 0) and rejected missing part (exit 3)\n"
    )


def _check_verify_mutants(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
    offline_env: dict[str, str],
) -> None:
    """Exercise live `smolquint verify` on a caught mutant (0) and wrong-property survivor (1)."""
    # 1. Caught mutant: `exceed_bound.patch` breaks `bounded_ok` (while `non_negative` holds).
    caught_copy = work_root / "fixture-verify-mutant-caught"
    shutil.copytree(VERIFY_FIXTURE_DIR, caught_copy)
    spec_path = caught_copy / "specs" / "counter.qnt"
    original_spec = spec_path.read_text(encoding="utf-8")
    (caught_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "[[verify.mutants]]\n"
        'name = "exceed_bound"\n'
        'instance = "counter_holds"\n'
        'patch = "mutants/exceed_bound.patch"\n',
        encoding="utf-8",
    )
    caught_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=caught_copy, env=offline_env)
    if (
        caught_proc.returncode != VERIFY_EXIT_OK
        or "HELD instance:counter_holds" not in caught_proc.stdout
        or "HELD mutant:counter_holds:exceed_bound" not in caught_proc.stdout
    ):
        msg = (
            f"caught-mutant verify expected exit {VERIFY_EXIT_OK}, "
            f"got {caught_proc.returncode}:\n"
            f"stdout:\n{caught_proc.stdout}\nstderr:\n{caught_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    if spec_path.read_text(encoding="utf-8") != original_spec:
        msg = "caught-mutant verify modified project spec specs/counter.qnt"
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write(
        "live: caught mutant (exceed_bound) verified HELD (exit 0), specs untouched\n"
    )

    # 2. Surviving wrong-property mutant: same mutation violates `bounded_ok`, but header names
    # `non_negative` (which still holds), so verify must fail with exit 1 as surviving.
    surv_copy = work_root / "fixture-verify-mutant-surviving"
    shutil.copytree(VERIFY_FIXTURE_DIR, surv_copy)
    surv_spec_path = surv_copy / "specs" / "counter.qnt"
    (surv_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["non_negative", "bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        "[[verify.mutants]]\n"
        'name = "surviving_wrong_property"\n'
        'instance = "counter_holds"\n'
        'patch = "mutants/surviving_wrong_property.patch"\n',
        encoding="utf-8",
    )
    surv_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=surv_copy, env=offline_env)
    if (
        surv_proc.returncode != VERIFY_EXIT_VIOLATION
        or "HELD instance:counter_holds" not in surv_proc.stdout
        or "VIOLATED mutant:counter_holds:surviving_wrong_property" not in surv_proc.stderr
        or "mutant survived: property 'non_negative' was not violated" not in surv_proc.stderr
    ):
        msg = (
            f"surviving-mutant verify expected exit {VERIFY_EXIT_VIOLATION}, "
            f"got {surv_proc.returncode}:\n"
            f"stdout:\n{surv_proc.stdout}\nstderr:\n{surv_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    if surv_spec_path.read_text(encoding="utf-8") != original_spec:
        msg = "surviving-mutant verify modified project spec specs/counter.qnt"
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write(
        "live: surviving wrong-property mutant (surviving_wrong_property) failed verify "
        "VIOLATED (exit 1)\n"
    )


def _check_canary_and_witness_live(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
    offline_env: dict[str, str],
) -> None:
    """Cover vacuous canary, deadlock canary, unreachable witness, and canary/witness errors."""
    # 1. Vacuous instance: `stutter_step` leaves count at 0, so `too_small` holds vacuously and
    #    only `canary_reaches_one` catches it by holding instead of producing a counterexample.
    vacuous_copy = work_root / "fixture-verify-vacuous"
    shutil.copytree(VERIFY_FIXTURE_DIR, vacuous_copy)
    (vacuous_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "vacuous_counter"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "stutter_step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok", "too_small"]\n'
        'canary = "canary_reaches_one"\n',
        encoding="utf-8",
    )
    vacuous_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=vacuous_copy, env=offline_env)
    if (
        vacuous_proc.returncode != VERIFY_EXIT_VIOLATION
        or "SKIPPED instance:vacuous_counter" not in vacuous_proc.stderr
        or "VIOLATED canary:vacuous_counter:canary_reaches_one" not in vacuous_proc.stderr
        or "held instead of failing" not in vacuous_proc.stderr
    ):
        msg = (
            f"vacuous canary check failed (rc={vacuous_proc.returncode}):\n"
            f"stdout:\n{vacuous_proc.stdout}\nstderr:\n{vacuous_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write("live: vacuous instance caught by canary_reaches_one (exit 1)\n")

    # 1b. Deadlock canary: unsatisfiable `deadlock_init` deadlocks and must NOT pass the canary.
    deadlock_copy = work_root / "fixture-verify-deadlock"
    shutil.copytree(VERIFY_FIXTURE_DIR, deadlock_copy)
    (deadlock_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "deadlock_counter"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "deadlock_init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n',
        encoding="utf-8",
    )
    deadlock_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=deadlock_copy, env=offline_env)
    if (
        deadlock_proc.returncode != VERIFY_EXIT_VIOLATION
        or "VIOLATED canary:deadlock_counter:canary_reaches_one" not in deadlock_proc.stderr
        or "reached a deadlock instead of a counterexample" not in deadlock_proc.stderr
    ):
        msg = (
            f"deadlock canary check failed (rc={deadlock_proc.returncode}):\n"
            f"stdout:\n{deadlock_proc.stdout}\nstderr:\n{deadlock_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write("live: deadlock in canary rejected (never counted as counterexample)\n")

    # 2. Unreachable witness: instance and canary pass, unreachable witness fails verify (exit 1).
    witness_copy = work_root / "fixture-verify-unreachable-witness"
    shutil.copytree(VERIFY_FIXTURE_DIR, witness_copy)
    (witness_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_unreachable_witness"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "canary_reaches_one"\n'
        'witnesses = ["reached_cap", "unreachable_ten"]\n',
        encoding="utf-8",
    )
    witness_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=witness_copy, env=offline_env)
    expected_witness_err = "VIOLATED witness:counter_unreachable_witness:unreachable_ten"
    if (
        witness_proc.returncode != VERIFY_EXIT_VIOLATION
        or "HELD instance:counter_unreachable_witness" not in witness_proc.stdout
        or "HELD canary:counter_unreachable_witness:canary_reaches_one" not in witness_proc.stdout
        or "HELD witness:counter_unreachable_witness:reached_cap" not in witness_proc.stdout
        or expected_witness_err not in witness_proc.stderr
        or "was not observed" not in witness_proc.stderr
    ):
        msg = (
            f"unreachable witness check failed (rc={witness_proc.returncode}):\n"
            f"stdout:\n{witness_proc.stdout}\nstderr:\n{witness_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write("live: unreachable witness unreachable_ten caught cleanly (exit 1)\n")

    # 3. Missing canary / witness symbols produce TOOL_ERROR (exit 3), never passing.
    cw_err_copy = work_root / "fixture-verify-cw-err"
    shutil.copytree(VERIFY_FIXTURE_DIR, cw_err_copy)
    (cw_err_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_bad_cw"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n'
        'canary = "no_such_canary"\n'
        'witnesses = ["no_such_witness"]\n',
        encoding="utf-8",
    )
    cw_err_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=cw_err_copy, env=offline_env)
    if (
        cw_err_proc.returncode != VERIFY_EXIT_TOOL_ERROR
        or "TOOL_ERROR canary:counter_bad_cw:no_such_canary" not in cw_err_proc.stderr
        or "TOOL_ERROR witness:counter_bad_cw:no_such_witness" not in cw_err_proc.stderr
    ):
        msg = (
            f"canary/witness tool-error check expected exit {VERIFY_EXIT_TOOL_ERROR}, "
            f"got {cw_err_proc.returncode}:\n"
            f"stdout:\n{cw_err_proc.stdout}\nstderr:\n{cw_err_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write(
        "live: missing canary/witness symbols reported as TOOL_ERROR (exit 3), never passing\n"
    )


def _check_starter_init_verify(
    smolquint_bin: str,
    init_project: Path,
    cache_dir: Path,
    offline_env: dict[str, str],
) -> None:
    """Verify that the fresh `smolquint init` project verifies out of the box."""
    init_verify = _run_smolquint(smolquint_bin, ["verify"], cwd=init_project, env=offline_env)
    if (
        init_verify.returncode != VERIFY_EXIT_OK
        or "HELD instance:counter_non_negative" not in init_verify.stdout
        or "HELD canary:counter_non_negative:canary_counter_moves" not in init_verify.stdout
        or "HELD witness:counter_non_negative:reached_three" not in init_verify.stdout
    ):
        msg = (
            f"starter init project verify expected exit 0, got {init_verify.returncode}:\n"
            f"stdout:\n{init_verify.stdout}\nstderr:\n{init_verify.stderr}"
        )
        raise _LiveSmokeError(msg)
    _assert_no_leftover_server(cache_dir)
    sys.stdout.write(
        "live: starter init project verified instance, canary, and witness as HELD (exit 0)\n"
    )


def _build_local_wheel(work_root: Path, cache_dir: Path) -> Path:
    """Build a fresh local wheel of smolquint outside the repository worktree."""
    dist_dir = work_root / "dist"
    dist_dir.mkdir()
    build_proc = _run_cmd(
        [
            _tool_bin("uv"),
            "build",
            "--no-python-downloads",
            "--no-create-gitignore",
            "--wheel",
            "--python",
            _base_python(),
            "--out-dir",
            str(dist_dir),
        ],
        cwd=REPO_ROOT,
        env=_clean_subproject_env(cache_dir),
    )
    if build_proc.returncode != 0:
        msg = f"uv build --wheel failed: {build_proc.stdout}{build_proc.stderr}"
        raise _LiveSmokeError(msg)
    wheels = sorted(dist_dir.glob("*.whl"))
    if len(wheels) != 1:
        msg = f"expected one built wheel in {dist_dir}, found: {wheels}"
        raise _LiveSmokeError(msg)
    wheel = wheels[0].resolve()
    sys.stdout.write(f"live: built local wheel {wheel.name}\n")
    return wheel


def _pin_local_wheel_source(project: Path, wheel_path: Path) -> None:
    """Pin `[tool.uv.sources]` in a temporary fixture copy to the exact local wheel."""
    wheel_str = json.dumps(str(wheel_path.resolve()))
    with (project / "pyproject.toml").open("a", encoding="utf-8") as fh:
        fh.write(f"\n[tool.uv.sources]\nsmolquint = {{ path = {wheel_str} }}\n")


def _verify_installed_direct_url(project_venv: Path, expected_wheel: Path) -> None:
    """Confirm the installed `smolquint` distribution's `direct_url.json` points at the wheel."""
    venv_python = project_venv / "bin" / "python"
    probe = _run_cmd(
        [
            str(venv_python),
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
    if probe.returncode != 0:
        msg = f"failed to read direct_url.json from {project_venv}: {probe.stdout}{probe.stderr}"
        raise _LiveSmokeError(msg)
    raw_text = probe.stdout.strip()
    if not raw_text or raw_text == "None":
        msg = f"installed smolquint in {project_venv} has no direct_url.json"
        raise _LiveSmokeError(msg)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        msg = f"invalid direct_url.json in {project_venv}: {raw_text!r}"
        raise _LiveSmokeError(msg) from exc
    url = payload.get("url")
    if not isinstance(url, str):
        msg = f"direct_url.json missing url string: {payload!r}"
        raise _LiveSmokeError(msg)
    parsed = urlparse(url)
    if parsed.scheme != "file":
        msg = f"direct_url.json url is not a file URI: {url!r}"
        raise _LiveSmokeError(msg)
    installed_path = Path(url2pathname(parsed.path)).resolve()
    expected_resolved = expected_wheel.resolve()
    if installed_path != expected_resolved:
        msg = (
            f"direct_url.json points to {installed_path}, expected built wheel {expected_resolved}"
        )
        raise _LiveSmokeError(msg)


def _check_non_python_uvx_route(wheel_path: Path, work_root: Path, cache_dir: Path) -> None:
    """Run real `init` and `check` on `fixtures/non-python` via `uvx` and the local wheel."""
    project = work_root / "fixture-non-python"
    shutil.copytree(NON_PYTHON_FIXTURE_DIR, project)

    uvx_bin = _tool_bin("uvx")
    base_py = _base_python()
    uvx_base = [
        uvx_bin,
        "--no-python-downloads",
        "--isolated",
        "--no-config",
        "--python",
        base_py,
        "--from",
        str(wheel_path),
        "smolquint",
    ]

    init_proc = _run_cmd(
        [*uvx_base, "init"],
        cwd=project,
        env=_clean_subproject_env(cache_dir),
    )
    if init_proc.returncode != 0 or not (project / "smolquint.toml").is_file():
        msg = f"uvx smolquint init failed: {init_proc.stdout}{init_proc.stderr}"
        raise _LiveSmokeError(msg)
    for absent in ("pyproject.toml", ".venv", "uv.lock"):
        if (project / absent).exists():
            msg = f"uvx route unexpectedly created {absent} in non-Python fixture"
            raise _LiveSmokeError(msg)

    offline_env = _clean_subproject_env(cache_dir, offline=True)
    uvx_offline = [uvx_bin, "--offline", *uvx_base[1:]]

    before_files = sorted(p.relative_to(project) for p in project.rglob("*"))
    check_proc = _run_cmd([*uvx_offline, "check"], cwd=project, env=offline_env)
    if (
        check_proc.returncode != 0
        or "PASS specs/counter.qnt" not in check_proc.stdout
        or "PASS test specs/counter.qnt (1 passed)" not in check_proc.stdout
    ):
        msg = (
            f"uvx smolquint check failed (rc={check_proc.returncode}):\n"
            f"stdout:\n{check_proc.stdout}\nstderr:\n{check_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    after_files = sorted(p.relative_to(project) for p in project.rglob("*"))
    if after_files != before_files:
        msg = f"uvx smolquint check wrote into non-Python project: {after_files}"
        raise _LiveSmokeError(msg)

    (project / "specs" / "type_err.qnt").write_text(TYPE_ERR_SPEC, encoding="utf-8")
    (project / "smolquint.toml").write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt", "specs/type_err.qnt"]\n',
        encoding="utf-8",
    )
    fail_proc = _run_cmd([*uvx_offline, "check"], cwd=project, env=offline_env)
    if (
        fail_proc.returncode == 0
        or "PASS specs/counter.qnt" not in fail_proc.stdout
        or "FAIL specs/type_err.qnt" not in fail_proc.stderr
    ):
        msg = (
            f"uvx failing-spec check gave unexpected result (rc={fail_proc.returncode}):\n"
            f"stdout:\n{fail_proc.stdout}\nstderr:\n{fail_proc.stderr}"
        )
        raise _LiveSmokeError(msg)

    sys.stdout.write(
        "live: fixtures/non-python ran init and real Quint check through uvx (local wheel)\n"
    )


def _check_python_dev_route(wheel_path: Path, work_root: Path, cache_dir: Path) -> None:
    """Run real `init` and `check` on `fixtures/python-dev` with smolquint as a dev dependency."""
    project = work_root / "fixture-python-dev"
    shutil.copytree(PYTHON_DEV_FIXTURE_DIR, project)
    _pin_local_wheel_source(project, wheel_path)

    project_venv = project / ".venv"
    project_env_extra = {
        "UV_PROJECT": str(project),
        "UV_PROJECT_ENVIRONMENT": str(project_venv),
    }

    uv_bin = _tool_bin("uv")
    sync_proc = _run_cmd(
        [
            uv_bin,
            "sync",
            "--no-python-downloads",
            "--project",
            str(project),
            "--python",
            _base_python(),
        ],
        cwd=project,
        env=_clean_subproject_env(cache_dir, extra=project_env_extra),
    )
    if sync_proc.returncode != 0:
        msg = f"fixtures/python-dev uv sync failed: {sync_proc.stdout}{sync_proc.stderr}"
        raise _LiveSmokeError(msg)

    _verify_installed_direct_url(project_venv, wheel_path)

    offline_env = _clean_subproject_env(cache_dir, offline=True, extra=project_env_extra)
    uv_run_base = [
        uv_bin,
        "run",
        "--offline",
        "--no-python-downloads",
        "--no-sync",
        "--project",
        str(project),
        "smolquint",
    ]

    init_proc = _run_cmd([*uv_run_base, "init"], cwd=project, env=offline_env)
    if init_proc.returncode != 0 or not (project / "smolquint.toml").is_file():
        msg = f"fixtures/python-dev smolquint init failed: {init_proc.stdout}{init_proc.stderr}"
        raise _LiveSmokeError(msg)

    before_non_venv = sorted(
        p.relative_to(project)
        for p in project.rglob("*")
        if ".venv" not in p.relative_to(project).parts
    )
    check_proc = _run_cmd([*uv_run_base, "check"], cwd=project, env=offline_env)
    if (
        check_proc.returncode != 0
        or "PASS specs/counter.qnt" not in check_proc.stdout
        or "PASS test specs/counter.qnt (1 passed)" not in check_proc.stdout
    ):
        msg = (
            f"fixtures/python-dev smolquint check failed (rc={check_proc.returncode}):\n"
            f"stdout:\n{check_proc.stdout}\nstderr:\n{check_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    after_non_venv = sorted(
        p.relative_to(project)
        for p in project.rglob("*")
        if ".venv" not in p.relative_to(project).parts
    )
    if after_non_venv != before_non_venv:
        msg = f"fixtures/python-dev smolquint check wrote into project: {after_non_venv}"
        raise _LiveSmokeError(msg)

    (project / "specs" / "type_err.qnt").write_text(TYPE_ERR_SPEC, encoding="utf-8")
    (project / "smolquint.toml").write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt", "specs/type_err.qnt"]\n',
        encoding="utf-8",
    )
    fail_proc = _run_cmd([*uv_run_base, "check"], cwd=project, env=offline_env)
    if (
        fail_proc.returncode == 0
        or "PASS specs/counter.qnt" not in fail_proc.stdout
        or "FAIL specs/type_err.qnt" not in fail_proc.stderr
    ):
        msg = (
            f"fixtures/python-dev failing-spec check gave unexpected result "
            f"(rc={fail_proc.returncode}):\n"
            f"stdout:\n{fail_proc.stdout}\nstderr:\n{fail_proc.stderr}"
        )
        raise _LiveSmokeError(msg)

    sys.stdout.write(
        "live: fixtures/python-dev ran init and real Quint check as a Python dev dependency\n"
    )


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run live Quint, Rust evaluator, JRE, and Apalache passthrough, typecheck, "
            "spec test, verify, doctor, and fixture install-route checks."
        ),
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Optional parent directory for the fresh cold-run cache subdirectory.",
    )
    return parser.parse_args(list(argv))


def main(argv: Sequence[str] | None = None) -> int:
    """Run all live smoke checks outside the repository worktree."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        smolquint_bin = _smolquint_bin()
        with tempfile.TemporaryDirectory(prefix="smolquint-live-") as tmp:
            work_root = Path(tmp)
            if args.cache_dir is None:
                cache_parent = work_root
            else:
                cache_parent = args.cache_dir.resolve()
                cache_parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="cold-cache-",
                dir=cache_parent,
            ) as cold_cache_raw:
                cold_cache = Path(cold_cache_raw)
                _check_init_and_cold_then_warm_cache(smolquint_bin, work_root, cold_cache)
                _check_fixture_project_pass_and_fail(smolquint_bin, work_root, cold_cache)
                _check_verify_fixture(smolquint_bin, work_root, cold_cache)
                wheel_path = _build_local_wheel(work_root, cold_cache)
                _check_non_python_uvx_route(wheel_path, work_root, cold_cache)
                _check_python_dev_route(wheel_path, work_root, cold_cache)
    except _LiveSmokeError as exc:
        sys.stderr.write(f"live_smoke: {exc}\n")
        return 1

    sys.stdout.write("live: all real-Quint and Apalache checks passed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
