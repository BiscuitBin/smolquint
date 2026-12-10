# Copyright 2026 Steven Cutting
"""Tests for smolquint.toml project initialization, loading, and validation."""

from pathlib import Path
from typing import IO

import pytest

from smolquint.config import (
    CONFIG_FILENAME,
    SCHEMA_VERSION,
    STARTER_SPEC_RELPATH,
    SpecTestTarget,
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

    spec_text = result.spec_path.read_text(encoding="utf-8")
    assert "module counter" in spec_text
    assert "run incrementTest" in spec_text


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


def test_find_project_root_walks_up_to_smolquint_toml_or_falls_back_to_cwd(
    tmp_path: Path,
) -> None:
    """`find_project_root` locates nearest ancestor `smolquint.toml`, or returns start dir."""
    project = tmp_path / "proj"
    nested = project / "specs" / "sub"
    nested.mkdir(parents=True)
    (project / CONFIG_FILENAME).write_text('specs = ["specs/a.qnt"]\n', encoding="utf-8")

    assert find_project_root(nested) == project.resolve()
    assert find_project_root(project) == project.resolve()

    standalone = tmp_path / "no-project"
    standalone.mkdir()
    assert find_project_root(standalone) == standalone.resolve()
