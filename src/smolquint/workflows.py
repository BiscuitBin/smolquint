# Copyright 2026 Steven Cutting
"""High-level smolquint workflows wired through explicit downloader and process seams."""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from smolquint.cache import ToolCache, ensure_cache_outside_project, resolve_cache_dir
from smolquint.command import CommandContext
from smolquint.config import ProjectConfig, find_project_root, load_config
from smolquint.download import Downloader, HttpxDownloader
from smolquint.errors import (
    ArchiveError,
    ConfigError,
    MissingMutantPatchesError,
    MissingSpecsError,
    MutantPreflightError,
    ReceiptError,
)
from smolquint.mutants import (
    PatchApplier,
    UnifiedDiffPatchApplier,
    preflight_mutants,
    verify_mutant,
)
from smolquint.pins import SHIPPED_PINS, PinSet, Platform, detect_platform
from smolquint.process import (
    AnyioProcessRunner,
    LoopbackPortAllocator,
    PortAllocator,
    ProcessRunner,
)
from smolquint.quint import (
    QuintToolchain,
    SpecTestResult,
    TypecheckSpecResult,
    run_quint_passthrough,
    run_spec_test,
    typecheck_spec,
)
from smolquint.split import (
    PlannedVerifyCheck,
    ReceiptIdentity,
    VerifyJoinReport,
    VerifyPart,
    build_verify_receipt,
    join_verify_receipts,
    plan_verify_checks,
    prepare_receipt_output_path,
    select_verify_part,
    write_verify_receipt,
)
from smolquint.verify import (
    VerifyCheckKind,
    VerifyCheckResult,
    VerifyOutcome,
    VerifyReport,
    VerifyToolchain,
    WitnessTarget,
    make_skipped_instance_result,
    verify_canary,
    verify_instance,
    verify_instance_checks,
    verify_witness,
)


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
    clock: Callable[[], float] = time.monotonic


def default_runtime() -> Runtime:
    """Build the production runtime for the current host platform."""
    return Runtime(
        platform=detect_platform(),
        cache_dir=resolve_cache_dir(),
        downloader=HttpxDownloader(),
        process_runner=AnyioProcessRunner(),
        pins=SHIPPED_PINS,
        port_allocator=LoopbackPortAllocator(),
        patch_applier=UnifiedDiffPatchApplier(),
        clock=time.monotonic,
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


async def _prepare_quint_toolchain(
    project_root: Path | None,
    runtime: Runtime,
) -> QuintToolchain:
    """Ensure the pinned Quint binary and managed `QUINT_HOME` with Rust evaluator are ready."""
    cache = ToolCache(
        cache_dir=runtime.cache_dir,
        downloader=runtime.downloader,
        project_root=project_root,
    )
    quint_binary = await cache.ensure_binary(runtime.pins.quint_for(runtime.platform))
    quint_home = await cache.ensure_project_quint_home(
        project_root,
        evaluator_pin=runtime.pins.evaluator_for(runtime.platform),
    )
    return QuintToolchain(binary=quint_binary, quint_home=quint_home)


def _preflight_check_config(project_dir: Path) -> ProjectConfig:
    """Load `smolquint.toml` and confirm all configured check and test specs exist."""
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
    return config


async def run_check(project_dir: Path, runtime: Runtime) -> CheckReport:
    """Validate config and specs, install Quint + evaluator, typecheck specs, and run tests."""
    config = _preflight_check_config(project_dir)
    toolchain = await _prepare_quint_toolchain(config.root, runtime)

    spec_results = tuple(
        [
            await typecheck_spec(
                toolchain=toolchain,
                project_root=config.root,
                spec_relpath=spec,
                runner=runtime.process_runner,
            )
            for spec in config.specs
        ]
    )

    if not all(item.passed for item in spec_results):
        return CheckReport(specs=spec_results)

    test_results = tuple(
        [
            await run_spec_test(
                toolchain=toolchain,
                project_root=config.root,
                target=target,
                runner=runtime.process_runner,
            )
            for target in config.tests
        ]
    )
    return CheckReport(specs=spec_results, tests=test_results)


async def run_quint(
    cwd: Path,
    args: Sequence[str],
    runtime: Runtime,
    *,
    command_context: CommandContext | None = None,
) -> int:
    """Prepare the pinned Quint toolchain and pass `args` through with inherited stdio."""
    project_root = find_project_root(cwd)
    toolchain = await _prepare_quint_toolchain(project_root, runtime)
    return await run_quint_passthrough(
        toolchain=toolchain,
        cwd=cwd,
        args=args,
        runner=runtime.process_runner,
        command_context=command_context,
    )


def _preflight_verify_config(project_dir: Path) -> ProjectConfig:
    """Load `smolquint.toml` and confirm verify instances, specs, and mutant patches exist."""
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
        if not (config.root / mutant.patch).is_file() and mutant.patch not in seen_missing_patches:
            seen_missing_patches.add(mutant.patch)
            missing_patches.append(mutant.patch)
    if missing_patches:
        raise MissingMutantPatchesError(tuple(missing_patches))
    return config


async def _prepare_verify_toolchain(project_root: Path, runtime: Runtime) -> VerifyToolchain:
    """Install/verify Quint, Rust evaluator, Temurin JRE, and Apalache into the per-user cache."""
    cache = ToolCache(
        cache_dir=runtime.cache_dir,
        downloader=runtime.downloader,
        project_root=project_root,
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

    quint_binary = await cache.ensure_binary(quint_pin)
    await cache.ensure_project_quint_home(project_root, evaluator_pin=evaluator_pin)
    jre_dir = await cache.ensure_archive(
        jre_pin,
        required_executables=jre_pin.required_executables,
    )
    apalache_dir = await cache.ensure_archive(
        apalache_pin,
        required_executables=apalache_pin.required_executables,
    )
    quint_home = cache.link_into_quint_home(
        project_root,
        entry_name=f"apalache-dist-{apalache_pin.version}",
        target_dir=apalache_dir,
    )
    java_bin_dir = (jre_dir / jre_pin.required_executables[0]).parent
    apalache_mc = apalache_dir / apalache_pin.required_executables[0]

    return VerifyToolchain(
        quint_binary=quint_binary,
        quint_home=quint_home,
        java_bin_dir=java_bin_dir,
        apalache_mc=apalache_mc,
        apalache_version=runtime.pins.apalache_version,
    )


async def _run_planned_verify_check(
    check: PlannedVerifyCheck,
    *,
    toolchain: VerifyToolchain,
    config: ProjectConfig,
    runtime: Runtime,
    command_ctx: CommandContext | None = None,
) -> VerifyCheckResult:
    """Execute one planned instance, canary, witness, or mutant check."""
    if check.kind is VerifyCheckKind.INSTANCE:
        return await verify_instance(
            toolchain=toolchain,
            project_root=config.root,
            instance=check.instance,
            runner=runtime.process_runner,
            port_allocator=runtime.port_allocator,
            check_id=check.check_id,
            invariants=check.invariants,
            command_ctx=command_ctx,
            clock=runtime.clock,
        )
    if check.kind is VerifyCheckKind.CANARY:
        return await verify_canary(
            toolchain=toolchain,
            project_root=config.root,
            instance=check.instance,
            runner=runtime.process_runner,
            port_allocator=runtime.port_allocator,
            command_ctx=command_ctx,
            clock=runtime.clock,
        )
    if check.kind is VerifyCheckKind.WITNESS:
        assert check.target is not None  # noqa: S101  Witness checks always carry a target name.
        return await verify_witness(
            toolchain=toolchain,
            project_root=config.root,
            target=WitnessTarget(instance=check.instance, witness=check.target),
            runner=runtime.process_runner,
            port_allocator=runtime.port_allocator,
            command_ctx=command_ctx,
            clock=runtime.clock,
        )
    assert check.mutant is not None  # noqa: S101  Mutant checks always carry a mutant config.
    return await verify_mutant(
        toolchain=toolchain,
        project_root=config.root,
        instance=check.instance,
        mutant=check.mutant,
        runner=runtime.process_runner,
        port_allocator=runtime.port_allocator,
        patch_applier=runtime.patch_applier,
        configured_specs=config.specs,
        command_ctx=command_ctx,
        clock=runtime.clock,
    )


_EXECUTION_KIND_RANK: dict[VerifyCheckKind, int] = {
    VerifyCheckKind.CANARY: 0,
    VerifyCheckKind.INSTANCE: 1,
    VerifyCheckKind.WITNESS: 2,
    VerifyCheckKind.MUTANT: 3,
}


def _order_part_checks_for_execution(
    selected: Sequence[PlannedVerifyCheck],
) -> tuple[PlannedVerifyCheck, ...]:
    """Run a part's selected canaries before passes while keeping witnesses/mutants in order."""
    return tuple(sorted(selected, key=lambda check: _EXECUTION_KIND_RANK[check.kind]))


async def _run_verify_part_checks(  # noqa: PLR0913  Explicit seams plus streaming callback.
    selected: Sequence[PlannedVerifyCheck],
    *,
    toolchain: VerifyToolchain,
    config: ProjectConfig,
    runtime: Runtime,
    command_ctx: CommandContext | None = None,
    on_check_complete: Callable[[VerifyCheckResult], None] | None = None,
) -> tuple[VerifyCheckResult, ...]:
    """Execute one part's checks canary-first, skipping same-part passes whose canary failed."""
    failed_canaries: dict[str, VerifyOutcome] = {}
    results: list[VerifyCheckResult] = []
    for check in _order_part_checks_for_execution(selected):
        if check.kind is VerifyCheckKind.INSTANCE and check.instance.name in failed_canaries:
            result = make_skipped_instance_result(
                instance=check.instance,
                check_id=check.check_id,
                invariants=check.invariants,
                canary_outcome=failed_canaries[check.instance.name],
            )
        else:
            result = await _run_planned_verify_check(
                check,
                toolchain=toolchain,
                config=config,
                runtime=runtime,
                command_ctx=command_ctx,
            )
            if check.kind is VerifyCheckKind.CANARY and result.outcome is not VerifyOutcome.HELD:
                failed_canaries[check.instance.name] = result.outcome
        results.append(result)
        if on_check_complete is not None:
            on_check_complete(result)
    return tuple(results)


async def _run_mutant_preflight(
    *,
    toolchain: VerifyToolchain,
    config: ProjectConfig,
    runtime: Runtime,
    on_check_complete: Callable[[VerifyCheckResult], None] | None = None,
) -> None:
    """Preflight all configured mutants before any Apalache check runs; raise on failure."""
    if not config.verify.mutants:
        return
    instances_by_name = {inst.name: inst for inst in config.verify.instances}
    results = await preflight_mutants(
        toolchain=toolchain,
        project_root=config.root,
        instances=instances_by_name,
        mutants=config.verify.mutants,
        runner=runtime.process_runner,
        patch_applier=runtime.patch_applier,
        configured_specs=config.specs,
        clock=runtime.clock,
    )
    failures = tuple(res.error for res in results if res.error is not None)
    if failures:
        if on_check_complete is not None:
            for failure in failures:
                on_check_complete(failure)
        raise MutantPreflightError(failures, total_mutants=len(config.verify.mutants))


async def run_verify(  # noqa: PLR0913  Explicit split, receipt, signal, and streaming hooks.
    project_dir: Path,
    runtime: Runtime,
    *,
    part: VerifyPart | None = None,
    receipt_path: Path | None = None,
    command_ctx: CommandContext | None = None,
    on_check_complete: Callable[[VerifyCheckResult], None] | None = None,
) -> VerifyReport:
    """Validate verify config, cache tools, preflight mutants, run checks, and emit a receipt."""
    started_at = runtime.clock()
    if part is not None and receipt_path is None:
        msg = "`--part` requires a receipt output path (`--receipt PATH`)."
        raise ReceiptError(msg)

    if receipt_path is not None:
        prepare_receipt_output_path(receipt_path)

    config = _preflight_verify_config(project_dir)
    receipt_target: tuple[Path, ReceiptIdentity] | None = None
    if receipt_path is not None:
        receipt_target = (
            receipt_path,
            ReceiptIdentity.capture(config, pins=runtime.pins),
        )

    if part is not None:
        planned = plan_verify_checks(config)
        selected = select_verify_part(planned, part)
        if not selected:
            ensure_cache_outside_project(runtime.cache_dir, config.root)
            report = VerifyReport(checks=())
        else:
            toolchain = await _prepare_verify_toolchain(config.root, runtime)
            await _run_mutant_preflight(
                toolchain=toolchain,
                config=config,
                runtime=runtime,
                on_check_complete=on_check_complete,
            )
            results = await _run_verify_part_checks(
                selected,
                toolchain=toolchain,
                config=config,
                runtime=runtime,
                command_ctx=command_ctx,
                on_check_complete=on_check_complete,
            )
            report = VerifyReport(checks=results)
        effective_part = part
    else:
        toolchain = await _prepare_verify_toolchain(config.root, runtime)
        await _run_mutant_preflight(
            toolchain=toolchain,
            config=config,
            runtime=runtime,
            on_check_complete=on_check_complete,
        )
        instances_by_name = {inst.name: inst for inst in config.verify.instances}
        instance_results: list[VerifyCheckResult] = []
        for inst in config.verify.instances:
            instance_results.extend(
                await verify_instance_checks(
                    toolchain=toolchain,
                    project_root=config.root,
                    instance=inst,
                    runner=runtime.process_runner,
                    port_allocator=runtime.port_allocator,
                    command_ctx=command_ctx,
                    clock=runtime.clock,
                    on_check_complete=on_check_complete,
                )
            )
        mutant_results: list[VerifyCheckResult] = []
        for mutant in config.verify.mutants:
            mutant_result = await verify_mutant(
                toolchain=toolchain,
                project_root=config.root,
                instance=instances_by_name[mutant.instance],
                mutant=mutant,
                runner=runtime.process_runner,
                port_allocator=runtime.port_allocator,
                patch_applier=runtime.patch_applier,
                configured_specs=config.specs,
                command_ctx=command_ctx,
                clock=runtime.clock,
            )
            mutant_results.append(mutant_result)
            if on_check_complete is not None:
                on_check_complete(mutant_result)
        report = VerifyReport(checks=(*instance_results, *mutant_results))
        effective_part = VerifyPart(index=1, total=1)

    # No await may follow this write: a cancelled run must not leave a receipt behind.
    if receipt_target is not None:
        target_path, identity = receipt_target
        write_verify_receipt(
            target_path,
            build_verify_receipt(
                identity=identity,
                platform=runtime.platform,
                part=effective_part,
                report=report,
            ),
        )
    return replace(report, duration_seconds=max(0.0, runtime.clock() - started_at))


async def run_verify_join(
    project_dir: Path,
    receipt_paths: Sequence[Path],
    *,
    pins: PinSet = SHIPPED_PINS,
) -> VerifyJoinReport:
    """Validate and join verification receipts against the current config and pin set offline."""
    return join_verify_receipts(project_dir, receipt_paths, pins=pins)
