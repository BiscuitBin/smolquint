# Copyright 2026 Steven Cutting
"""High-level smolquint workflows wired through explicit downloader and process seams."""

from dataclasses import dataclass
from pathlib import Path

from smolquint.cache import ToolCache, resolve_cache_dir
from smolquint.config import load_config
from smolquint.download import Downloader, UrllibDownloader
from smolquint.errors import MissingSpecsError
from smolquint.pins import SHIPPED_PINS, PinSet, Platform, detect_platform
from smolquint.process import ProcessRunner, SubprocessRunner
from smolquint.quint import TypecheckSpecResult, typecheck_spec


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
    """Aggregated outcome of `smolquint check` across all configured specs."""

    specs: tuple[TypecheckSpecResult, ...]

    @property
    def passed(self) -> bool:
        """Return True only when every configured spec passed."""
        return all(item.passed for item in self.specs)

    @property
    def passed_count(self) -> int:
        """Return the number of specs that passed."""
        return sum(1 for item in self.specs if item.passed)

    @property
    def failed_count(self) -> int:
        """Return the number of specs that failed."""
        return sum(1 for item in self.specs if not item.passed)


def run_check(project_dir: Path, runtime: Runtime) -> CheckReport:
    """Validate config and specs, ensure pinned Quint is cached, and typecheck every spec."""
    config = load_config(project_dir)

    missing = tuple(spec for spec in config.specs if not (config.root / spec).is_file())
    if missing:
        raise MissingSpecsError(missing)

    pin = runtime.pins.quint_for(runtime.platform)
    cache = ToolCache(
        cache_dir=runtime.cache_dir,
        downloader=runtime.downloader,
        project_root=config.root,
    )
    quint_binary = cache.ensure_binary(pin)

    results = tuple(
        typecheck_spec(
            quint_binary=quint_binary,
            project_root=config.root,
            spec_relpath=spec,
            runner=runtime.process_runner,
        )
        for spec in config.specs
    )
    return CheckReport(specs=results)
