# Copyright 2026 Steven Cutting
"""High-level smolquint workflows wired through explicit downloader and process seams."""

import contextlib
import functools
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import anyio

from smolquint.async_process import AsyncProcessRunner, AsyncProcessRunnerProtocol
from smolquint.cache import ToolCache, ensure_cache_outside_project, resolve_cache_dir
from smolquint.command import CommandContext
from smolquint.config import ProjectConfig, find_project_root, load_config
from smolquint.download import Downloader, UrllibDownloader
from smolquint.errors import (
    ArchiveError,
    ConfigError,
    MissingMutantPatchesError,
    MissingSpecsError,
    ReceiptError,
)
from smolquint.mutants import PatchApplier, UnifiedDiffPatchApplier, verify_mutant
from smolquint.pins import SHIPPED_PINS, PinSet, Platform, detect_platform
from smolquint.process import (
    LoopbackPortAllocator,
    PortAllocator,
    ProcessRunner,
    SubprocessRunner,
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
    VerifyReport,
    VerifyToolchain,
    WitnessTarget,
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
    async_process_runner: AsyncProcessRunnerProtocol = field(default_factory=AsyncProcessRunner)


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
        async_process_runner=AsyncProcessRunner(),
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


async def _prepare_quint_toolchain_async(
    project_root: Path | None,
    runtime: Runtime,
) -> QuintToolchain:
    """Prepare the Quint toolchain in a limited worker thread until ticket 07 makes cache async."""
    limiter = runtime.async_process_runner.thread_limiter()
    toolchain = await anyio.to_thread.run_sync(
        functools.partial(_prepare_quint_toolchain, project_root, runtime),
        limiter=limiter,
    )
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).
    return toolchain


async def run_check(project_dir: Path, runtime: Runtime) -> CheckReport:
    """Validate config and specs, install Quint + evaluator, typecheck specs, and run tests."""
    config = _preflight_check_config(project_dir)
    toolchain = await _prepare_quint_toolchain_async(config.root, runtime)

    spec_results = tuple(
        [
            await typecheck_spec(
                toolchain=toolchain,
                project_root=config.root,
                spec_relpath=spec,
                runner=runtime.async_process_runner,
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
                runner=runtime.async_process_runner,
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
    toolchain = await _prepare_quint_toolchain_async(project_root, runtime)
    return await run_quint_passthrough(
        toolchain=toolchain,
        cwd=cwd,
        args=args,
        runner=runtime.async_process_runner,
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


def _prepare_verify_toolchain(project_root: Path, runtime: Runtime) -> VerifyToolchain:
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

    quint_binary = cache.ensure_binary(quint_pin)
    cache.ensure_project_quint_home(project_root, evaluator_pin=evaluator_pin)
    jre_dir = cache.ensure_archive(jre_pin, required_executables=jre_pin.required_executables)
    apalache_dir = cache.ensure_archive(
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


async def _prepare_verify_toolchain_async(
    project_root: Path,
    runtime: Runtime,
) -> VerifyToolchain:
    """Prepare verify tools in a limited worker thread until ticket 07 makes cache async."""
    limiter = runtime.async_process_runner.thread_limiter()
    toolchain = await anyio.to_thread.run_sync(
        functools.partial(_prepare_verify_toolchain, project_root, runtime),
        limiter=limiter,
    )
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).
    return toolchain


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
            runner=runtime.async_process_runner,
            port_allocator=runtime.port_allocator,
            command_ctx=command_ctx,
        )
    if check.kind is VerifyCheckKind.CANARY:
        return await verify_canary(
            toolchain=toolchain,
            project_root=config.root,
            instance=check.instance,
            runner=runtime.async_process_runner,
            port_allocator=runtime.port_allocator,
            command_ctx=command_ctx,
        )
    if check.kind is VerifyCheckKind.WITNESS:
        assert check.target is not None  # noqa: S101  Witness checks always carry a target name.
        return await verify_witness(
            toolchain=toolchain,
            project_root=config.root,
            target=WitnessTarget(instance=check.instance, witness=check.target),
            runner=runtime.async_process_runner,
            port_allocator=runtime.port_allocator,
            command_ctx=command_ctx,
        )
    assert check.mutant is not None  # noqa: S101  Mutant checks always carry a mutant config.
    return await verify_mutant(
        toolchain=toolchain,
        project_root=config.root,
        instance=check.instance,
        mutant=check.mutant,
        runner=runtime.async_process_runner,
        port_allocator=runtime.port_allocator,
        patch_applier=runtime.patch_applier,
        configured_specs=config.specs,
        command_ctx=command_ctx,
    )


async def _emit_verify_receipt_if_requested(
    *,
    receipt_target: tuple[Path, ReceiptIdentity] | None,
    platform: Platform,
    effective_part: VerifyPart,
    report: VerifyReport,
    command_ctx: CommandContext | None,
) -> None:
    """Settle signals before writing the receipt and remove it if cancelled during write."""
    if receipt_target is None:
        return
    target_path, identity = receipt_target
    receipt = build_verify_receipt(
        identity=identity,
        platform=platform,
        part=effective_part,
        report=report,
    )
    if command_ctx is not None:
        await command_ctx.settle_signals()
    write_verify_receipt(target_path, receipt)
    if command_ctx is not None:
        try:
            await command_ctx.settle_signals()
        except BaseException:
            with contextlib.suppress(OSError):
                target_path.unlink(missing_ok=True)
            raise


async def run_verify(
    project_dir: Path,
    runtime: Runtime,
    *,
    part: VerifyPart | None = None,
    receipt_path: Path | None = None,
    command_ctx: CommandContext | None = None,
) -> VerifyReport:
    """Validate verify config, cache tools, run all (or one part's) checks, and emit a receipt."""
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

    if command_ctx is not None:
        await command_ctx.settle_signals()

    if part is not None:
        planned = plan_verify_checks(config)
        selected = select_verify_part(planned, part)
        if not selected:
            ensure_cache_outside_project(runtime.cache_dir, config.root)
            report = VerifyReport(checks=())
        else:
            toolchain = await _prepare_verify_toolchain_async(config.root, runtime)
            results = tuple(
                [
                    await _run_planned_verify_check(
                        check,
                        toolchain=toolchain,
                        config=config,
                        runtime=runtime,
                        command_ctx=command_ctx,
                    )
                    for check in selected
                ]
            )
            report = VerifyReport(checks=results)
        effective_part = part
    else:
        toolchain = await _prepare_verify_toolchain_async(config.root, runtime)
        instances_by_name = {inst.name: inst for inst in config.verify.instances}
        instance_results: list[VerifyCheckResult] = []
        for inst in config.verify.instances:
            instance_results.extend(
                await verify_instance_checks(
                    toolchain=toolchain,
                    project_root=config.root,
                    instance=inst,
                    runner=runtime.async_process_runner,
                    port_allocator=runtime.port_allocator,
                    command_ctx=command_ctx,
                )
            )
        mutant_results = tuple(
            [
                await verify_mutant(
                    toolchain=toolchain,
                    project_root=config.root,
                    instance=instances_by_name[mutant.instance],
                    mutant=mutant,
                    runner=runtime.async_process_runner,
                    port_allocator=runtime.port_allocator,
                    patch_applier=runtime.patch_applier,
                    configured_specs=config.specs,
                    command_ctx=command_ctx,
                )
                for mutant in config.verify.mutants
            ]
        )
        report = VerifyReport(checks=(*instance_results, *mutant_results))
        effective_part = VerifyPart(index=1, total=1)

    await _emit_verify_receipt_if_requested(
        receipt_target=receipt_target,
        platform=runtime.platform,
        effective_part=effective_part,
        report=report,
        command_ctx=command_ctx,
    )
    return report


async def run_verify_join(
    project_dir: Path,
    receipt_paths: Sequence[Path],
    *,
    pins: PinSet = SHIPPED_PINS,
) -> VerifyJoinReport:
    """Validate and join verification receipts against the current config and pin set offline."""
    await anyio.sleep(0)  # noqa: ASYNC115  anyio.lowlevel is forbidden (decision 0024).
    return join_verify_receipts(project_dir, receipt_paths, pins=pins)
