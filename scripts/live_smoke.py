# Copyright 2026 Steven Cutting
"""Live end-to-end smoke check running a real pinned Quint binary against a fixture project.

This script downloads the pinned Quint release over HTTPS, verifies its SHA-256
digest into a per-user cache, confirms warm cache reuse with outbound network
blocked (with a negative control on an empty cache), and exercises
`smolquint init` and `smolquint check` (passing and failing specs). Because it
requires network access, it runs only via `just live` and the non-required
`.github/workflows/live.yml` job — never in `just check`.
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
PROXY_ENV_NAMES = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy"})
POISON_PROXY = "http://127.0.0.1:1"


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


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run live Quint download and typecheck verification on a fixture project.",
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
    except _LiveSmokeError as exc:
        sys.stderr.write(f"live_smoke: {exc}\n")
        return 1

    sys.stdout.write("live: all real-Quint checks passed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
