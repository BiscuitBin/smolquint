# Copyright 2026 Steven Cutting
"""High-level smolquint workflows wired through explicit downloader and process seams."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from smolquint.cache import ToolCache, resolve_cache_dir
from smolquint.config import find_project_root, load_config
from smolquint.download import Downloader, UrllibDownloader
from smolquint.errors import (
    ArchiveError,
    ConfigError,
    MissingMutantPatchesError,
    MissingSpecsError,
)
from smolquint.mutants import PatchApplier, UnifiedDiffPatchApplier, verify_mutant
from smolquint.pins import SHIPPED_PINS, PinSet, Platform, detect_platform
from smolquint.process import (
    LoopbackPortAllocator,
    PortAllocator,
    ProcessRunner,
    SubprocessRunner,
    cancellation_scope,
)
from smolquint.quint import (
    QuintToolchain,
    SpecTestResult,
    TypecheckSpecResult,
    run_quint_passthrough,
    run_spec_test,
    typecheck_spec,
)
from smolquint.verify import VerifyReport, VerifyToolchain, verify_instance_checks


@dataclass(frozen=True)
class Runtime:
    """Injected platform, cache, pin set, port allocator, patch applier, and tool seams."""

    platform: Platform
    cache_dir: Path
    downloader: Downloader
    process_runner: ProcessRunner
    pins: PinSet = SHIPPED_PINS
    port_allocator: PortAllocator = field(default_factory=LoopbackPortAllocator)
    patch_applier: PatchApplier = field(default_factory=UnifiedDiffPatchApplier)


def default_runtime() -> Runtime:
    """Build the production runtime for the current host platform."""
    return Runtime(
        platform=detect_platform(),
        cache_dir=resolve_cache_dir(),
        downloader=UrllibDownloader(),
        process_runner=SubprocessRunner(),
        pins=SHIPPED_PINS,
        port_allocator=LoopbackPortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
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


def run_verify(project_dir: Path, runtime: Runtime) -> VerifyReport:
    """Validate verify config, cache Quint/JRE/Apalache, and verify instances and mutants."""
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

        missing_patches: list[Path] = []
        seen_missing_patches: set[Path] = set()
        for mutant in config.verify.mutants:
            if (
                not (config.root / mutant.patch).is_file()
                and mutant.patch not in seen_missing_patches
            ):
                seen_missing_patches.add(mutant.patch)
                missing_patches.append(mutant.patch)
        if missing_patches:
            raise MissingMutantPatchesError(tuple(missing_patches))

        cache = ToolCache(
            cache_dir=runtime.cache_dir,
            downloader=runtime.downloader,
            project_root=config.root,
        )
        quint_pin = runtime.pins.quint_for(runtime.platform)
        evaluator_pin = runtime.pins.evaluator_for(runtime.platform)
        jre_pin = runtime.pins.jre_for(runtime.platform)
        apalache_pin = runtime.pins.apalache

        if not jre_pin.required_executables:
            msg = f"Pinned JRE artifact {jre_pin.version!r} is missing its required executable."
            raise ArchiveError(msg)
        if not apalache_pin.required_executables:
            msg = (
                f"Pinned Apalache artifact {apalache_pin.version!r} "
                "is missing its required executable."
            )
            raise ArchiveError(msg)

        quint_binary = cache.ensure_binary(quint_pin)
        cache.ensure_project_quint_home(config.root, evaluator_pin=evaluator_pin)
        jre_dir = cache.ensure_archive(jre_pin, required_executables=jre_pin.required_executables)
        apalache_dir = cache.ensure_archive(
            apalache_pin,
            required_executables=apalache_pin.required_executables,
        )
        quint_home = cache.link_into_quint_home(
            config.root,
            entry_name=f"apalache-dist-{apalache_pin.version}",
            target_dir=apalache_dir,
        )
        java_bin_dir = (jre_dir / jre_pin.required_executables[0]).parent
        apalache_mc = apalache_dir / apalache_pin.required_executables[0]

        toolchain = VerifyToolchain(
            quint_binary=quint_binary,
            quint_home=quint_home,
            java_bin_dir=java_bin_dir,
            apalache_mc=apalache_mc,
            apalache_version=runtime.pins.apalache_version,
        )

        instances_by_name = {inst.name: inst for inst in config.verify.instances}
        instance_results = tuple(
            result
            for inst in config.verify.instances
            for result in verify_instance_checks(
                toolchain=toolchain,
                project_root=config.root,
                instance=inst,
                runner=runtime.process_runner,
                port_allocator=runtime.port_allocator,
            )
        )
        mutant_results = tuple(
            verify_mutant(
                toolchain=toolchain,
                project_root=config.root,
                instance=instances_by_name[mutant.instance],
                mutant=mutant,
                runner=runtime.process_runner,
                port_allocator=runtime.port_allocator,
                patch_applier=runtime.patch_applier,
                configured_specs=config.specs,
            )
            for mutant in config.verify.mutants
        )
        return VerifyReport(checks=(*instance_results, *mutant_results))
