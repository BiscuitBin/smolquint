# Copyright 2026 Steven Cutting
"""Offline validation tests for the committed pachinko acceptance example config."""

import shutil
from pathlib import Path

from smolquint.config import CONFIG_FILENAME, load_config

REPO_ROOT = Path(__file__).resolve().parent.parent
PACHINKO_EXAMPLE_DIR = REPO_ROOT / "docs" / "examples" / "pachinko"
PACHINKO_EXAMPLE_CONFIG = PACHINKO_EXAMPLE_DIR / CONFIG_FILENAME

EXPECTED_MAX_STEPS = 5
EXPECTED_INVARIANT_COUNT = 36
EXPECTED_WITNESS_COUNT = 10
EXPECTED_MUTANT_COUNT = 18
EXPECTED_TIMEOUT_SECONDS = 7200.0


def test_pachinko_example_config_loads_and_covers_all_targets(tmp_path: Path) -> None:
    """Committed pachinko example config validates cleanly and declares every verify target."""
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
    assert len(instance.invariants) == EXPECTED_INVARIANT_COUNT
    assert instance.canary == "Canary"
    assert len(instance.witnesses) == EXPECTED_WITNESS_COUNT
    assert instance.timeout_seconds == EXPECTED_TIMEOUT_SECONDS

    assert len(config.verify.mutants) == EXPECTED_MUTANT_COUNT
    assert all(mutant.instance == "pachinko_walk" for mutant in config.verify.mutants)
    assert all(mutant.patch.parts[:2] == ("quint", "mutants") for mutant in config.verify.mutants)
