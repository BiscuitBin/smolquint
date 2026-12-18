# Copyright 2026 Steven Cutting
"""Offline validation tests for the committed pachinko acceptance example config."""

import shutil
from pathlib import Path

from smolquint.config import CONFIG_FILENAME, load_config
from smolquint.split import plan_verify_checks
from smolquint.verify import VerifyCheckKind, partition_instance_invariants

REPO_ROOT = Path(__file__).resolve().parent.parent
PACHINKO_EXAMPLE_DIR = REPO_ROOT / "docs" / "examples" / "pachinko"
PACHINKO_EXAMPLE_CONFIG = PACHINKO_EXAMPLE_DIR / CONFIG_FILENAME

EXPECTED_MAX_STEPS = 5
EXPECTED_PASS_SHARDS = 10
EXPECTED_TIMEOUT_SECONDS = 7200.0
EXPECTED_SHARD_ONE_INVARIANTS = (
    "LeasedHasOneActiveLease",
    "UniquePocketPosition",
    "effect_HoldRecord",
    "ShedVersionIsQueued",
)

# Pachinko's property list at quint-spec fe3f5d3, in model order (as its
# scripts/verify-quint-model.py builds it): upper-case vals then effect_ vals by
# declaration id, Canary excluded.
EXPECTED_INVARIANTS = (
    "LeasedHasOneActiveLease",
    "UnleasedHasNoActiveLease",
    "HeldVersionNotNewer",
    "HeldCopiesAgree",
    "PullBatchPositive",
    "OnePocketPerKey",
    "OneRecordPerKeyPerPocket",
    "OneActiveLeasePerPocket",
    "OneActiveLeasePerConsumer",
    "OutstandingOnlyWhileLeased",
    "UniquePocketPosition",
    "UniqueRecordPosition",
    "PocketPositionsBelowNext",
    "RecordPositionsBelowNext",
    "effect_PublishIntoNewPocket",
    "effect_PublishNewKey",
    "effect_Supersede",
    "effect_DropStalePublish",
    "effect_PullWithinLease",
    "effect_PullClaimsFrontPocket",
    "effect_HoldRecord",
    "effect_PullFindsNoPocket",
    "effect_ReleaseRequeuesPocket",
    "effect_RequeueUnsettledRecord",
    "FiredMatchesGuards",
    "UnansweredStepChangesNothing",
    "ActionsNameTheirLease_release",
    "LeaseHolderPullsWithinLease",
    "PublishAnsweredByOneRule",
    "QueuedRecordKeepsPosition",
    "ShedVersionIsQueued",
    "ConsumerIdAcceptedOnFirstUse",
    "ExclusivePocket",
    "OldestFirst",
    "OneVisitPerKeyPerLease",
    "HeldSetStableUntilLeaseEnds",
)

EXPECTED_WITNESSES = (
    "witness_PublishIntoNewPocket",
    "witness_PublishNewKey",
    "witness_Supersede",
    "witness_DropStalePublish",
    "witness_PullWithinLease",
    "witness_PullClaimsFrontPocket",
    "witness_HoldRecord",
    "witness_PullFindsNoPocket",
    "witness_ReleaseRequeuesPocket",
    "witness_RequeueUnsettledRecord",
)

# One mutant per quint/mutants/*.patch at quint-spec fe3f5d3.
EXPECTED_MUTANTS = (
    "qm03-claim-ignores-held-lease",
    "qm03-claim-leaves-pocket-queued",
    "qm04-equal-rank-publish-replaces-payload",
    "qm04-higher-rank-on-leased-pocket-shed-as-stale",
    "qm04-identical-stale-publish-lost",
    "qm04-new-key-reuses-position",
    "qm04-new-pocket-counter-short",
    "qm04-stale-publish-dropped-silently",
    "qm04-supersede-moves-position",
    "qm05-batch-exceeds-cap",
    "qm05-batch-skips-oldest",
    "qm05-empty-batch-not-answered",
    "qm05-held-key-handed-again",
    "qm05-lease-holder-told-no-pocket",
    "qm05-release-leaves-record-held",
    "qm05-second-consumer-handed-leased-pocket",
    "qm05-stale-publish-requeues-held-record",
    "qm05-zero-pull-batch",
)


def test_pachinko_example_config_loads_and_covers_all_targets(tmp_path: Path) -> None:
    """Committed pachinko example config validates and declares exactly pachinko's targets."""
    shutil.copyfile(PACHINKO_EXAMPLE_CONFIG, tmp_path / CONFIG_FILENAME)

    config = load_config(tmp_path)
    assert config.schema_version == 1
    assert config.specs == (Path("quint/pachinko.qnt"),)
    assert len(config.verify.instances) == 1

    instance = config.verify.instances[0]
    assert instance.name == "pachinko_walk"
    assert instance.spec == Path("quint/pachinko.qnt")
    assert instance.main == "pachinko_walk"
    assert instance.init == "init"
    assert instance.step == "step"
    assert instance.max_steps == EXPECTED_MAX_STEPS
    assert instance.invariants == EXPECTED_INVARIANTS
    assert instance.pass_shards == EXPECTED_PASS_SHARDS
    assert instance.canary == "Canary"
    assert instance.witnesses == EXPECTED_WITNESSES
    assert instance.timeout_seconds == EXPECTED_TIMEOUT_SECONDS

    shards = partition_instance_invariants(instance.invariants, instance.pass_shards)
    assert len(shards) == EXPECTED_PASS_SHARDS
    assert shards[0] == EXPECTED_SHARD_ONE_INVARIANTS
    assert tuple(len(shard) for shard in shards) == (4, 4, 4, 4, 4, 4, 3, 3, 3, 3)

    planned_shards = [
        check for check in plan_verify_checks(config) if check.kind is VerifyCheckKind.INSTANCE
    ]
    assert [check.check_id for check in planned_shards] == [
        f"instance:pachinko_walk:shard-{idx:02d}-of-10"
        for idx in range(1, EXPECTED_PASS_SHARDS + 1)
    ]
    assert planned_shards[0].invariants == EXPECTED_SHARD_ONE_INVARIANTS

    assert tuple(mutant.name for mutant in config.verify.mutants) == EXPECTED_MUTANTS
    for mutant in config.verify.mutants:
        assert mutant.instance == "pachinko_walk"
        assert mutant.patch == Path("quint/mutants") / f"{mutant.name}.patch"
