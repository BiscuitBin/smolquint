# Copyright 2026 Steven Cutting
"""High-level smolquint workflows wired through explicit downloader and process seams."""

from dataclasses import dataclass, field
from pathlib import Path

from smolquint.cache import ToolCache, resolve_cache_dir
from smolquint.config import load_config
from smolquint.download import Downloader, UrllibDownloader
from smolquint.errors import ArchiveError, ConfigError, MissingSpecsError
from smolquint.pins import SHIPPED_PINS, PinSet, Platform, detect_platform
from smolquint.process import (
    LoopbackPortAllocator,
    PortAllocator,
    ProcessRunner,
    SubprocessRunner,
    cancellation_scope,
)
from smolquint.quint import TypecheckSpecResult, typecheck_spec
from smolquint.verify import VerifyReport, VerifyToolchain, verify_instance


@dataclass(frozen=True)
class Runtime:
    """Injected platform, cache, pin set, port allocator, and process/download seams."""

    platform: Platform
    cache_dir: Path
    downloader: Downloader
    process_runner: ProcessRunner
    pins: PinSet = SHIPPED_PINS
    port_allocator: PortAllocator = field(default_factory=LoopbackPortAllocator)


def default_runtime() -> Runtime:
    """Build the production runtime for the current host platform."""
    return Runtime(
        platform=detect_platform(),
        cache_dir=resolve_cache_dir(),
        downloader=UrllibDownloader(),
        process_runner=SubprocessRunner(),
        pins=SHIPPED_PINS,
        port_allocator=LoopbackPortAllocator(),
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


def run_verify(project_dir: Path, runtime: Runtime) -> VerifyReport:
    """Validate verify config, cache Quint/JRE/Apalache, and verify every configured instance."""
    with cancellation_scope():
        config = load_config(project_dir)
        if not config.verify.instances:
            msg = (
                f"No verify instances configured in {config.config_path}: "
                "add one or more `[[verify.instances]]` tables."
            )
            raise ConfigError(msg)

        missing: list[Path] = []
        seen_missing: set[Path] = set()
        for inst in config.verify.instances:
            if not (config.root / inst.spec).is_file() and inst.spec not in seen_missing:
                seen_missing.add(inst.spec)
                missing.append(inst.spec)
        if missing:
            raise MissingSpecsError(tuple(missing))

        cache = ToolCache(
            cache_dir=runtime.cache_dir,
            downloader=runtime.downloader,
            project_root=config.root,
        )
        quint_pin = runtime.pins.quint_for(runtime.platform)
        jre_pin = runtime.pins.jre_for(runtime.platform)
        apalache_pin = runtime.pins.apalache

        quint_binary = cache.ensure_binary(quint_pin)
        jre_tree = cache.ensure_archive(jre_pin)
        apalache_tree = cache.ensure_archive(apalache_pin)

        if jre_pin.entrypoint is None:
            msg = f"Pinned JRE artifact {jre_pin.version!r} is missing its entrypoint path."
            raise ArchiveError(msg)
        if apalache_pin.entrypoint is None:
            msg = (
                f"Pinned Apalache artifact {apalache_pin.version!r} "
                "is missing its entrypoint path."
            )
            raise ArchiveError(msg)
        java_bin_dir = (jre_tree / jre_pin.entrypoint).parent

        toolchain = VerifyToolchain(
            quint_binary=quint_binary,
            java_bin_dir=java_bin_dir,
            apalache_tree=apalache_tree,
            apalache_version=runtime.pins.apalache_version,
            apalache_entrypoint=apalache_pin.entrypoint,
        )

        results = tuple(
            verify_instance(
                toolchain=toolchain,
                project_root=config.root,
                instance=inst,
                runner=runtime.process_runner,
                port_allocator=runtime.port_allocator,
            )
            for inst in config.verify.instances
        )
        return VerifyReport(checks=results)
