# Copyright 2026 Steven Cutting
"""Live end-to-end smoke check running pinned Quint, JRE, and Apalache against fixture projects.

This script downloads the pinned Quint binary, Eclipse Temurin 21 JRE, and
Apalache archives over HTTPS, verifies their SHA-256 digests into a per-user
cache, confirms warm cache reuse with outbound network blocked (with negative
controls on empty caches), and exercises `smolquint init`, `smolquint check`
(passing and failing specs), and `smolquint verify` (holding, violated, and
tool-error instances). Because it requires network access, it runs only via
`just live` and the non-required `.github/workflows/live.yml` job — never in
`just check`.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "fixtures" / "basic"
VERIFY_FIXTURE_DIR = REPO_ROOT / "fixtures" / "verify"
PROXY_ENV_NAMES = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy"})
POISON_PROXY = "http://127.0.0.1:1"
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


def _run_smolquint(
    smolquint_bin: str,
    args: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run `smolquint` without a shell and return captured output."""
    return subprocess.run(
        [smolquint_bin, *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def _base_env(cache_dir: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Construct an isolated environment pointing the per-user cache at `cache_dir`."""
    env = os.environ.copy()
    env["SMOLQUINT_CACHE_DIR"] = str(cache_dir)
    if extra:
        env.update(extra)
    return env


def _offline_env(cache_dir: Path) -> dict[str, str]:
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
    if cold_check.returncode != 0 or "PASS specs/counter.qnt" not in cold_check.stdout:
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
    sys.stdout.write(f"live: cold check passed and cached binary at {cached_bins[0]}\n")

    # Negative control: prove the offline environment fails on a cache miss.
    empty_offline_cache = work_root / "empty-offline-cache"
    empty_offline_cache.mkdir()
    miss_proc = _run_smolquint(
        smolquint_bin,
        ["check"],
        cwd=init_project,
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

    # Warm run under the proven-offline environment must reuse the cached binary.
    warm_check = _run_smolquint(
        smolquint_bin,
        ["check"],
        cwd=init_project,
        env=_offline_env(cache_dir),
    )
    if warm_check.returncode != 0 or "PASS specs/counter.qnt" not in warm_check.stdout:
        msg = (
            f"warm offline smolquint check failed (rc={warm_check.returncode}):\n"
            f"stdout:\n{warm_check.stdout}\nstderr:\n{warm_check.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: warm check reused cache offline with zero downloads\n")


def _check_fixture_project_pass_and_fail(
    smolquint_bin: str,
    work_root: Path,
    cache_dir: Path,
) -> None:
    """Exercise `smolquint check` on a copy of fixtures/basic and with a type-error spec."""
    fixture_copy = work_root / "fixture-basic"
    shutil.copytree(FIXTURE_DIR, fixture_copy)

    offline_env = _offline_env(cache_dir)
    ok_proc = _run_smolquint(smolquint_bin, ["check"], cwd=fixture_copy, env=offline_env)
    if ok_proc.returncode != 0 or "PASS specs/counter.qnt" not in ok_proc.stdout:
        msg = (
            f"fixture check failed (rc={ok_proc.returncode}):\n"
            f"stdout:\n{ok_proc.stdout}\nstderr:\n{ok_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: fixtures/basic typechecked cleanly\n")

    bad_spec = fixture_copy / "specs" / "type_err.qnt"
    bad_spec.write_text('module type_err {\n  val bad: int = "not an int"\n}\n', encoding="utf-8")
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
    sys.stdout.write("live: failing spec reported accurately against specs/type_err.qnt\n")


def _assert_verify_mixed_output(proc: subprocess.CompletedProcess[str], label: str) -> None:
    """Assert `fixtures/verify` reported one held, one violated, and zero tool errors (exit 1)."""
    if proc.returncode != VERIFY_EXIT_VIOLATION:
        msg = (
            f"{label}: expected exit {VERIFY_EXIT_VIOLATION}, got {proc.returncode}:\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    if "HELD instance:counter_holds" not in proc.stdout:
        msg = f"{label}: missing HELD instance:counter_holds in stdout: {proc.stdout!r}"
        raise _LiveSmokeError(msg)
    if "VIOLATED instance:counter_violated" not in proc.stderr:
        msg = f"{label}: missing VIOLATED instance:counter_violated in stderr: {proc.stderr!r}"
        raise _LiveSmokeError(msg)
    if "found a counterexample" not in proc.stderr:
        msg = f"{label}: missing counterexample detail in stderr: {proc.stderr!r}"
        raise _LiveSmokeError(msg)
    if "1 held, 1 violated, 0 tool error(s)" not in proc.stderr:
        msg = f"{label}: unexpected verify summary in stderr: {proc.stderr!r}"
        raise _LiveSmokeError(msg)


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
        "counter_holds=HELD, counter_violated=VIOLATED (exit 1)\n"
    )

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

    # Holding-only project must exit 0.
    ok_only = work_root / "fixture-verify-ok"
    shutil.copytree(VERIFY_FIXTURE_DIR, ok_only)
    (ok_only / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_holds"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["bounded_ok"]\n',
        encoding="utf-8",
    )
    ok_proc = _run_smolquint(smolquint_bin, ["verify"], cwd=ok_only, env=offline_env)
    if ok_proc.returncode != VERIFY_EXIT_OK or "HELD instance:counter_holds" not in ok_proc.stdout:
        msg = (
            f"holding-only verify expected exit 0, got {ok_proc.returncode}:\n"
            f"stdout:\n{ok_proc.stdout}\nstderr:\n{ok_proc.stderr}"
        )
        raise _LiveSmokeError(msg)
    sys.stdout.write("live: holding-only verify exited 0\n")

    # Spec/argument tool error must exit 3 (distinct from exit 1 violation).
    err_copy = work_root / "fixture-verify-err"
    shutil.copytree(VERIFY_FIXTURE_DIR, err_copy)
    (err_copy / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "counter_missing_inv"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\ninit = "init"\nstep = "step"\n'
        'max_steps = 5\ninvariants = ["no_such_invariant"]\n',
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


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run live Quint, JRE, and Apalache checks on fixture projects.",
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
    except _LiveSmokeError as exc:
        sys.stderr.write(f"live_smoke: {exc}\n")
        return 1

    sys.stdout.write("live: all real-Quint and Apalache checks passed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
