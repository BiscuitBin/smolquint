# Copyright 2026 Steven Cutting
"""High-level smolquint workflows wired through explicit downloader and process seams."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from smolquint.cache import ToolCache, resolve_cache_dir
from smolquint.config import find_project_root, load_config
from smolquint.download import Downloader, UrllibDownloader
from smolquint.errors import MissingSpecsError
from smolquint.pins import SHIPPED_PINS, PinSet, Platform, detect_platform
from smolquint.process import ProcessRunner, SubprocessRunner
from smolquint.quint import (
    QuintToolchain,
    SpecTestResult,
    TypecheckSpecResult,
    run_quint_passthrough,
    run_spec_test,
    typecheck_spec,
)


@dataclass(frozen=True)
class Runtime:
    """Injected platform, cache, pin set, and process/download seams."""

    platform: Platform
    cache_dir: Path
    downloader: Downloader
    process_runner: ProcessRunner
    pins: PinSet = SHIPPED_PINS


def default_runtime() -> Runtime:
    """Build the production runtime for the current host platform."""
    return Runtime(
        platform=detect_platform(),
        cache_dir=resolve_cache_dir(),
        downloader=UrllibDownloader(),
        process_runner=SubprocessRunner(),
        pins=SHIPPED_PINS,
    )


@dataclass(frozen=True)
class CheckReport:
    """Aggregated outcome of `smolquint check` across all configured specs and test targets."""

    specs: tuple[TypecheckSpecResult, ...]
    tests: tuple[SpecTestResult, ...] = ()

    @property
    def passed(self) -> bool:
        """Return True only when every configured spec and test target passed."""
        return all(item.passed for item in self.specs) and all(item.passed for item in self.tests)

    @property
    def passed_count(self) -> int:
        """Return the number of specs that passed typechecking."""
        return sum(1 for item in self.specs if item.passed)

    @property
    def failed_count(self) -> int:
        """Return the number of specs that failed typechecking."""
        return sum(1 for item in self.specs if not item.passed)

    @property
    def test_passed_count(self) -> int:
        """Return the number of configured test targets that passed."""
        return sum(1 for item in self.tests if item.passed)

    @property
    def test_failed_count(self) -> int:
        """Return the number of configured test targets that failed."""
        return sum(1 for item in self.tests if not item.passed)


def _prepare_quint_toolchain(project_root: Path | None, runtime: Runtime) -> QuintToolchain:
    """Ensure the pinned Quint binary and managed `QUINT_HOME` with Rust evaluator are ready."""
    cache = ToolCache(
        cache_dir=runtime.cache_dir,
        downloader=runtime.downloader,
        project_root=project_root,
    )
    quint_binary = cache.ensure_binary(runtime.pins.quint_for(runtime.platform))
    quint_home = cache.ensure_project_quint_home(
        project_root,
        evaluator_pin=runtime.pins.evaluator_for(runtime.platform),
    )
    return QuintToolchain(binary=quint_binary, quint_home=quint_home)


def run_check(project_dir: Path, runtime: Runtime) -> CheckReport:
    """Validate config and specs, install Quint + evaluator, typecheck specs, and run tests."""
    config = load_config(project_dir)

    missing_list: list[Path] = []
    seen_missing: set[Path] = set()
    for spec in (*config.specs, *(target.spec for target in config.tests)):
        resolved = (config.root / spec).resolve()
        if not (config.root / spec).is_file() and resolved not in seen_missing:
            seen_missing.add(resolved)
            missing_list.append(spec)
    if missing_list:
        raise MissingSpecsError(tuple(missing_list))

    toolchain = _prepare_quint_toolchain(config.root, runtime)

    spec_results = tuple(
        typecheck_spec(
            toolchain=toolchain,
            project_root=config.root,
            spec_relpath=spec,
            runner=runtime.process_runner,
        )
        for spec in config.specs
    )

    if not all(item.passed for item in spec_results):
        return CheckReport(specs=spec_results)

    test_results = tuple(
        run_spec_test(
            toolchain=toolchain,
            project_root=config.root,
            target=target,
            runner=runtime.process_runner,
        )
        for target in config.tests
    )
    return CheckReport(specs=spec_results, tests=test_results)


def run_quint(cwd: Path, args: Sequence[str], runtime: Runtime) -> int:
    """Prepare the pinned Quint toolchain and pass `args` through with inherited stdio."""
    project_root = find_project_root(cwd)
    toolchain = _prepare_quint_toolchain(project_root, runtime)
    return run_quint_passthrough(
        toolchain=toolchain,
        cwd=cwd,
        args=args,
        runner=runtime.process_runner,
    )
