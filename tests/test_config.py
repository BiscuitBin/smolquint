# Copyright 2026 Steven Cutting
"""Tests for smolquint.toml project initialization, loading, and validation."""

from pathlib import Path
from typing import IO

import pytest

from smolquint.config import (
    CONFIG_FILENAME,
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    SCHEMA_VERSION,
    STARTER_SPEC_RELPATH,
    SpecTestTarget,
    VerifyInstanceConfig,
    find_project_root,
    init_project,
    load_config,
)
from smolquint.errors import ConfigError, ConfigExistsError


def test_init_project_writes_config_and_starter_spec(tmp_path: Path) -> None:
    """`init_project` creates a valid `smolquint.toml` with starter spec and test target."""
    result = init_project(tmp_path)

    assert result.config_path == tmp_path.resolve() / CONFIG_FILENAME
    assert result.spec_path == tmp_path.resolve() / STARTER_SPEC_RELPATH
    assert result.config_path.is_file()
    assert result.spec_path.is_file()

    cfg = load_config(tmp_path)
    assert cfg.root == tmp_path.resolve()
    assert cfg.config_path == tmp_path.resolve() / CONFIG_FILENAME
    assert cfg.schema_version == SCHEMA_VERSION
    assert cfg.specs == (STARTER_SPEC_RELPATH,)
    assert cfg.tests == (SpecTestTarget(spec=STARTER_SPEC_RELPATH),)
    assert cfg.verify.instances == (
        VerifyInstanceConfig(
            name="counter_non_negative",
            spec=STARTER_SPEC_RELPATH,
            main="counter",
            init="init",
            step="step",
            max_steps=5,
            invariants=("non_negative",),
            canary="canary_counter_moves",
            witnesses=("reached_three",),
            timeout_seconds=DEFAULT_VERIFY_TIMEOUT_SECONDS,
        ),
    )

    spec_text = result.spec_path.read_text(encoding="utf-8")
    assert "module counter" in spec_text
    assert "run incrementTest" in spec_text
    assert "val non_negative" in spec_text
    assert "val canary_counter_moves" in spec_text
    assert "val reached_three" in spec_text


def test_init_project_refuses_to_overwrite_existing_config(tmp_path: Path) -> None:
    """`init_project` refuses when `smolquint.toml` already exists and leaves it untouched."""
    existing = tmp_path / CONFIG_FILENAME
    original_content = 'schema_version = 1\nspecs = ["custom.qnt"]\n'
    existing.write_text(original_content, encoding="utf-8")

    with pytest.raises(ConfigExistsError, match=r"smolquint\.toml"):
        init_project(tmp_path)

    assert existing.read_text(encoding="utf-8") == original_content
    assert not (tmp_path / STARTER_SPEC_RELPATH).exists()


def test_init_project_refuses_to_overwrite_existing_starter_spec(tmp_path: Path) -> None:
    """`init_project` refuses if the starter spec already exists and leaves config uncreated."""
    starter = tmp_path / STARTER_SPEC_RELPATH
    starter.parent.mkdir(parents=True)
    original_spec = "module custom {}\n"
    starter.write_text(original_spec, encoding="utf-8")

    with pytest.raises(ConfigExistsError, match=r"counter\.qnt"):
        init_project(tmp_path)

    assert starter.read_text(encoding="utf-8") == original_spec
    assert not (tmp_path / CONFIG_FILENAME).exists()


def test_init_project_refuses_specs_symlink_escaping_project(tmp_path: Path) -> None:
    """A `specs` symlink pointing outside the project root is refused before writing."""
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "specs").symlink_to(outside)

    with pytest.raises(ConfigError, match="escapes"):
        init_project(project)

    assert list(outside.iterdir()) == []
    assert not (project / CONFIG_FILENAME).exists()


def test_init_project_refuses_when_specs_path_is_a_file(tmp_path: Path) -> None:
    """If `specs` is an existing regular file, `init_project` raises ConfigError."""
    (tmp_path / "specs").write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="not a directory"):
        init_project(tmp_path)

    assert not (tmp_path / CONFIG_FILENAME).exists()


def test_init_project_exclusive_create_does_not_truncate_and_rolls_back_own_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent creation of `smolquint.toml` is never truncated and starter spec rolls back."""
    project = tmp_path / "project"
    project.mkdir()
    config_path = (project / CONFIG_FILENAME).resolve()
    sentinel = 'schema_version = 1\nspecs = ["from_peer.qnt"]\n'
    real_open = Path.open

    def racing_open(
        self: Path,
        mode: str = "r",
        *,
        encoding: str | None = None,
    ) -> IO[str]:
        if self.resolve() == config_path and "x" in mode:
            # Simulate another process creating smolquint.toml right before our second write.
            with real_open(self, "w", encoding="utf-8") as peer:
                peer.write(sentinel)
        return real_open(self, mode, encoding=encoding)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", racing_open)
        with pytest.raises(ConfigExistsError, match=r"smolquint\.toml"):
            init_project(project)

    # Concurrent file was never truncated; files created by this run were rolled back.
    assert config_path.read_text(encoding="utf-8") == sentinel
    assert not (project / STARTER_SPEC_RELPATH).exists()
    assert not (project / "specs").exists()


def test_init_project_rollback_preserves_preexisting_specs_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback removes only files created by this run and keeps preexisting directories."""
    project = tmp_path / "project"
    specs_dir = project / "specs"
    specs_dir.mkdir(parents=True)
    other_spec = specs_dir / "existing.qnt"
    other_spec.write_text("module existing {}\n", encoding="utf-8")
    config_path = (project / CONFIG_FILENAME).resolve()
    real_open = Path.open

    def failing_open(
        self: Path,
        mode: str = "r",
        *,
        encoding: str | None = None,
    ) -> IO[str]:
        if self.resolve() == config_path and "x" in mode:
            msg = "simulated disk error"
            raise OSError(msg)
        return real_open(self, mode, encoding=encoding)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", failing_open)
        with pytest.raises(ConfigError, match="simulated disk error"):
            init_project(project)

    assert not (project / STARTER_SPEC_RELPATH).exists()
    assert not config_path.exists()
    assert other_spec.read_text(encoding="utf-8") == "module existing {}\n"


def test_init_project_rejects_missing_directory(tmp_path: Path) -> None:
    """`init_project` raises ConfigError when given a non-existent project directory."""
    with pytest.raises(ConfigError, match="does not exist"):
        init_project(tmp_path / "missing-dir")


def test_load_config_defaults_schema_version_and_preserves_spec_order(tmp_path: Path) -> None:
    """Omitted `schema_version` defaults to 1 and multiple specs preserve declared order."""
    (tmp_path / CONFIG_FILENAME).write_text(
        'specs = ["specs/b.qnt", "specs/a.qnt"]\n',
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)

    assert cfg.schema_version == SCHEMA_VERSION
    assert cfg.specs == (Path("specs/b.qnt"), Path("specs/a.qnt"))


def test_load_config_fails_when_missing(tmp_path: Path) -> None:
    """Loading from a directory without `smolquint.toml` raises ConfigError."""
    with pytest.raises(ConfigError, match=r"smolquint\.toml"):
        load_config(tmp_path)


def test_load_config_rejects_invalid_utf8(tmp_path: Path) -> None:
    """Invalid UTF-8 bytes in `smolquint.toml` raise ConfigError naming the file."""
    (tmp_path / CONFIG_FILENAME).write_bytes(b"\xff\xfe\x00invalid-utf8")

    with pytest.raises(ConfigError, match=r"Invalid UTF-8.*smolquint\.toml"):
        load_config(tmp_path)


def test_load_config_rejects_nul_character_in_spec_entry(tmp_path: Path) -> None:
    """Spec entries containing NUL raise ConfigError naming both config file and entry."""
    (tmp_path / CONFIG_FILENAME).write_text(
        'schema_version = 1\nspecs = ["specs/bad\\u0000.qnt"]\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"specs/bad\\x00\.qnt.*smolquint\.toml"):
        load_config(tmp_path)


def test_init_project_refuses_symlink_loop_at_specs(tmp_path: Path) -> None:
    """A symlink loop at `specs` raises ConfigError without crashing on any Python version."""
    (tmp_path / "specs").symlink_to(tmp_path / "specs")

    with pytest.raises(ConfigError):
        init_project(tmp_path)


@pytest.mark.parametrize(
    ("toml_text", "match"),
    [
        ("specs = [unclosed\n", "Invalid TOML"),
        ("schema_version = 2\nspecs = ['a.qnt']\n", "schema_version"),
        ("schema_version = true\nspecs = ['a.qnt']\n", "schema_version"),
        ("schema_version = '1'\nspecs = ['a.qnt']\n", "schema_version"),
        ("spec = ['a.qnt']\n", "Unknown"),
        ("schema_version = 1\n", "No specs configured"),
        ("schema_version = 1\nspecs = []\n", "No specs configured"),
        ("schema_version = 1\nspecs = 'a.qnt'\n", "list"),
        ("schema_version = 1\nspecs = [123]\n", "non-empty string"),
        ("schema_version = 1\nspecs = ['   ']\n", "non-empty string"),
        ("schema_version = 1\nspecs = ['/etc/passwd']\n", "relative"),
        ("schema_version = 1\nspecs = ['../outside.qnt']\n", "project directory"),
        ("schema_version = 1\nspecs = ['specs/a.qnt', './specs/a.qnt']\n", "Duplicate"),
    ],
)
def test_load_config_rejects_invalid_configs(
    tmp_path: Path,
    toml_text: str,
    match: str,
) -> None:
    """Malformed TOML, bad schema versions, unknown keys, and bad spec lists are rejected."""
    (tmp_path / CONFIG_FILENAME).write_text(toml_text, encoding="utf-8")

    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_load_config_without_verify_defaults_to_empty_verify_config(tmp_path: Path) -> None:
    """Omitting `[verify]` produces an empty VerifyConfig with the default timeout."""
    (tmp_path / CONFIG_FILENAME).write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt"]\n',
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)

    assert cfg.verify.instances == ()
    assert cfg.verify.timeout_seconds == DEFAULT_VERIFY_TIMEOUT_SECONDS

    (tmp_path / CONFIG_FILENAME).write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt"]\n[verify]\ntimeout_seconds = 90\n',
        encoding="utf-8",
    )
    cfg_timeout_only = load_config(tmp_path)
    expected_timeout = 90.0
    assert cfg_timeout_only.verify.instances == ()
    assert cfg_timeout_only.verify.timeout_seconds == expected_timeout


def test_load_config_parses_explicit_verify_instances_and_timeouts(tmp_path: Path) -> None:
    """Explicit `[[verify.instances]]` entries preserve order, canary, witnesses, and timeouts."""
    (tmp_path / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[verify]\n"
        "timeout_seconds = 180\n"
        "\n"
        "[[verify.instances]]\n"
        'name = "counter_safe"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 5\n"
        'invariants = ["non_negative", "bounded"]\n'
        'canary = "canary_moves"\n'
        'witnesses = ["reached_one", "M::reached_three"]\n'
        "\n"
        "[[verify.instances]]\n"
        'name = "counter.init-only"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "M::init"\n'
        'step = "M::step"\n'
        "max_steps = 0\n"
        'invariants = ["non_negative"]\n'
        'canary = "M::canary_init"\n'
        "timeout_seconds = 45.5\n"
        "\n"
        "[[verify.instances]]\n"
        'name = "counter_empty_witnesses"\n'
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'init = "init"\n'
        'step = "step"\n'
        "max_steps = 2\n"
        'invariants = ["non_negative"]\n'
        'canary = "canary_moves"\n'
        "witnesses = []\n",
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)
    expected_default_timeout = 180.0
    expected_override_timeout = 45.5
    assert cfg.verify.timeout_seconds == expected_default_timeout
    assert cfg.verify.instances == (
        VerifyInstanceConfig(
            name="counter_safe",
            spec=Path("specs/counter.qnt"),
            main="counter",
            init="init",
            step="step",
            max_steps=5,
            invariants=("non_negative", "bounded"),
            canary="canary_moves",
            witnesses=("reached_one", "M::reached_three"),
            timeout_seconds=expected_default_timeout,
        ),
        VerifyInstanceConfig(
            name="counter.init-only",
            spec=Path("specs/counter.qnt"),
            main="counter",
            init="M::init",
            step="M::step",
            max_steps=0,
            invariants=("non_negative",),
            canary="M::canary_init",
            witnesses=(),
            timeout_seconds=expected_override_timeout,
        ),
        VerifyInstanceConfig(
            name="counter_empty_witnesses",
            spec=Path("specs/counter.qnt"),
            main="counter",
            init="init",
            step="step",
            max_steps=2,
            invariants=("non_negative",),
            canary="canary_moves",
            witnesses=(),
            timeout_seconds=expected_default_timeout,
        ),
    )


def _instance_toml(**overrides: str | None) -> str:
    """Build one `[[verify.instances]]` TOML table with optional overrides or omitted keys."""
    fields: dict[str, str] = {
        "name": '"a"',
        "spec": '"specs/counter.qnt"',
        "main": '"m"',
        "init": '"i"',
        "step": '"s"',
        "max_steps": "1",
        "invariants": '["ok"]',
        "canary": '"canary_bad"',
    }
    for key, val in overrides.items():
        if val is None:
            fields.pop(key, None)
        else:
            fields[key] = val
    lines = ["[[verify.instances]]", *(f"{k} = {v}" for k, v in fields.items())]
    return "\n".join(lines) + "\n"


def _sharded_instance_toml(shards: str, **overrides: str | None) -> str:
    """Build one `[[verify.instances]]` TOML table with an explicit `pass_shards` entry."""
    return f"{_instance_toml(**overrides)}pass_shards = {shards}\n"


@pytest.mark.parametrize(
    "missing_key",
    ["name", "spec", "main", "init", "step", "max_steps", "invariants", "canary"],
)
def test_load_config_names_missing_required_verify_instance_key(
    tmp_path: Path,
    missing_key: str,
) -> None:
    """A missing required instance key is reported as missing, not as an invalid `None`."""
    (tmp_path / CONFIG_FILENAME).write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n'
        + _instance_toml(**{missing_key: None}),
        encoding="utf-8",
    )

    expected = rf"Missing required key\(s\) in .*: {missing_key}\."
    with pytest.raises(ConfigError, match=expected) as exc:
        load_config(tmp_path)
    assert "None" not in str(exc.value)


@pytest.mark.parametrize(
    ("verify_toml", "match"),
    [
        ('verify = "bad"\n', r"`verify`.*table"),
        ("[verify]\nunknown = 1\n", "Unknown key"),
        ("[verify]\ntimeout_seconds = 0\n", "timeout_seconds"),
        ("[verify]\ntimeout_seconds = -5\n", "timeout_seconds"),
        ("[verify]\ntimeout_seconds = true\n", "timeout_seconds"),
        ("[verify]\ntimeout_seconds = inf\n", "timeout_seconds"),
        ("[verify]\ntimeout_seconds = nan\n", "timeout_seconds"),
        ("[verify]\ninstances = []\n", "empty"),
        ('[verify]\ninstances = "bad"\n', "list"),
        ('[verify]\ninstances = ["not-a-table"]\n', "table"),
        (_instance_toml(extra="1"), "Unknown key"),
        (_instance_toml(name=None), "name"),
        (_instance_toml(name='"bad:name"'), "name"),
        (_instance_toml(name='"dup"') + _instance_toml(name='"dup"'), "Duplicate verify instance"),
        (_instance_toml(spec='"../escape.qnt"'), "project directory"),
        (_instance_toml(main='"--flag"'), "main"),
        (_instance_toml(main='"true"'), "main"),
        (_instance_toml(main='"1bad"'), "main"),
        (_instance_toml(init=None), "init"),
        (_instance_toml(init='"init()"'), "init"),
        (_instance_toml(init='"false"'), "init"),
        (_instance_toml(step=None), "step"),
        (_instance_toml(step='"x+1"'), "step"),
        (_instance_toml(step='"_"'), "step"),
        (_instance_toml(max_steps="-1"), "max_steps"),
        (_instance_toml(max_steps="true"), "max_steps"),
        (_instance_toml(invariants="[]"), "invariants"),
        (_instance_toml(invariants='["ok", "ok"]'), "Duplicate invariant"),
        (_instance_toml(invariants='["a,b"]'), "invariants"),
        (_instance_toml(invariants='["true"]'), "invariants"),
        (_instance_toml(invariants='["false"]'), "invariants"),
        (_instance_toml(invariants='["x >= 0"]'), "invariants"),
        (_instance_toml(invariants='["count==0"]'), "invariants"),
        (_instance_toml(invariants='["123"]'), "invariants"),
        (_instance_toml(invariants='["a.b"]'), "invariants"),
        (_instance_toml(invariants='["foo()"]'), "invariants"),
        (_instance_toml(invariants='["M::true"]'), "invariants"),
        (_instance_toml(invariants='["::ok"]'), "invariants"),
        (_instance_toml(invariants='["M::"]'), "invariants"),
        (_instance_toml(invariants='["M:ok"]'), "invariants"),
        (_instance_toml(invariants='["M::::ok"]'), "invariants"),
        (_instance_toml(invariants='["all"]'), "invariants"),
        (_instance_toml(canary=None), "canary"),
        (_instance_toml(canary='"false"'), "canary"),
        (_instance_toml(canary='"true"'), "canary"),
        (_instance_toml(canary='"count < 1"'), "canary"),
        (_instance_toml(canary='"a,b"'), "canary"),
        (_instance_toml(canary='"--invariant=x"'), "canary"),
        (_instance_toml(canary="123"), "canary"),
        (_instance_toml(canary='"ok"'), "must not also appear in `invariants`"),
        (_instance_toml(witnesses='"obs"'), "witnesses"),
        (_instance_toml(witnesses='["obs", "obs"]'), "Duplicate witness"),
        (_instance_toml(witnesses='["true"]'), "witnesses"),
        (_instance_toml(witnesses='["false"]'), "witnesses"),
        (_instance_toml(witnesses='["count == 1"]'), "witnesses"),
        (_instance_toml(witnesses='["a,b"]'), "witnesses"),
        (_instance_toml(witnesses='["--observation=x"]'), "witnesses"),
        (_instance_toml(witnesses="[123]"), "witnesses"),
        (_instance_toml(timeout_seconds='"fast"'), "timeout_seconds"),
        (_sharded_instance_toml("0"), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml("-1"), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml("2"), r"`pass_shards`.*invariants"),
        (
            _sharded_instance_toml("4", invariants='["a", "b", "c"]'),
            r"`pass_shards`.*invariants",
        ),
        (_sharded_instance_toml("1.0"), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml("1.5"), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml('"2"'), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml("true"), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml("false"), r"`pass_shards`.*positive integer"),
        (_sharded_instance_toml("[2]"), r"`pass_shards`.*positive integer"),
    ],
)
def test_load_config_rejects_invalid_verify_configs(
    tmp_path: Path,
    verify_toml: str,
    match: str,
) -> None:
    """Invalid `[verify]` tables and instance declarations raise ConfigError."""
    (tmp_path / CONFIG_FILENAME).write_text(
        f'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n{verify_toml}',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_load_config_parses_verify_instance_pass_shards(tmp_path: Path) -> None:
    """Optional `pass_shards` defaults to 1 and accepts integers from 1 up to len(invariants)."""
    (tmp_path / CONFIG_FILENAME).write_text(
        'schema_version = 1\nspecs = ["specs/counter.qnt"]\n\n'
        + _instance_toml(name='"omitted"', invariants='["a", "b", "c"]')
        + "\n"
        + _sharded_instance_toml("1", name='"explicit_one"', invariants='["a"]')
        + "\n"
        + _sharded_instance_toml("2", name='"sharded_subset"', invariants='["a", "b", "c"]')
        + "\n"
        + _sharded_instance_toml("3", name='"sharded_exact"', invariants='["a", "b", "c"]'),
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)

    expected_shards = {
        "omitted": 1,
        "explicit_one": 1,
        "sharded_subset": 2,
        "sharded_exact": 3,
    }
    assert {inst.name: inst.pass_shards for inst in cfg.verify.instances} == expected_shards


def test_load_config_parses_optional_test_targets_and_labels(tmp_path: Path) -> None:
    """`[[tests]]` targets are parsed in declared order with human-readable labels."""
    (tmp_path / CONFIG_FILENAME).write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "\n"
        "[[tests]]\n"
        'spec = "specs/counter.qnt"\n'
        "\n"
        "[[tests]]\n"
        'spec = "specs/counter.qnt"\n'
        'main = "counter"\n'
        'match = "passTest"\n'
        "max_samples = 25\n"
        "\n"
        "[[tests]]\n"
        'name = "smoke-suite"\n'
        'spec = "specs/counter.qnt"\n'
        'match = "smoke"\n',
        encoding="utf-8",
    )

    cfg = load_config(tmp_path)

    expected_max_samples = 25
    assert cfg.tests == (
        SpecTestTarget(spec=Path("specs/counter.qnt")),
        SpecTestTarget(
            spec=Path("specs/counter.qnt"),
            main="counter",
            match="passTest",
            max_samples=expected_max_samples,
        ),
        SpecTestTarget(
            spec=Path("specs/counter.qnt"),
            match="smoke",
            name="smoke-suite",
        ),
    )
    assert cfg.tests[0].label == "specs/counter.qnt"
    assert cfg.tests[1].label == "specs/counter.qnt (main=counter, match=passTest)"
    assert cfg.tests[2].label == "smoke-suite"


def test_load_config_allows_empty_or_omitted_tests(tmp_path: Path) -> None:
    """Configs without `tests` or with `tests = []` remain valid with empty test tuple."""
    (tmp_path / CONFIG_FILENAME).write_text('specs = ["specs/a.qnt"]\n', encoding="utf-8")
    assert load_config(tmp_path).tests == ()

    (tmp_path / CONFIG_FILENAME).write_text(
        'specs = ["specs/a.qnt"]\ntests = []\n',
        encoding="utf-8",
    )
    assert load_config(tmp_path).tests == ()


@pytest.mark.parametrize(
    ("toml_text", "match"),
    [
        ('specs = ["a.qnt"]\ntests = "nope"\n', "list"),
        ('specs = ["a.qnt"]\ntests = ["a.qnt"]\n', "table"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "a.qnt"\nextra = 1\n', "Unknown"),
        ('specs = ["a.qnt"]\n[[tests]]\nmain = "counter"\n', "spec"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "../escape.qnt"\n', "escapes"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "/abs.qnt"\n', "relative"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "a.qnt"\nmain = "  "\n', "main"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "a.qnt"\nmatch = "bad\\u0000"\n', "NUL"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "a.qnt"\nname = 42\n', "name"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "a.qnt"\nmax_samples = 0\n', "max_samples"),
        ('specs = ["a.qnt"]\n[[tests]]\nspec = "a.qnt"\nmax_samples = true\n', "max_samples"),
        (
            (
                'specs = ["a.qnt"]\n'
                '[[tests]]\nspec = "a.qnt"\nmatch = "t"\n'
                '[[tests]]\nspec = "./a.qnt"\nmatch = "t"\n'
            ),
            "Duplicate",
        ),
    ],
)
def test_load_config_rejects_invalid_test_targets(
    tmp_path: Path,
    toml_text: str,
    match: str,
) -> None:
    """Invalid `[[tests]]` entries fail with clear ConfigError diagnostics."""
    (tmp_path / CONFIG_FILENAME).write_text(toml_text, encoding="utf-8")

    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_find_project_root_walks_up_to_smolquint_toml_or_returns_none(
    tmp_path: Path,
) -> None:
    """`find_project_root` locates nearest ancestor `smolquint.toml`, or returns None."""
    project = tmp_path / "proj"
    nested = project / "specs" / "sub"
    nested.mkdir(parents=True)
    (project / CONFIG_FILENAME).write_text('specs = ["specs/a.qnt"]\n', encoding="utf-8")

    assert find_project_root(nested) == project.resolve()
    assert find_project_root(project) == project.resolve()

    standalone = tmp_path / "no-project"
    standalone.mkdir()
    assert find_project_root(standalone) is None
