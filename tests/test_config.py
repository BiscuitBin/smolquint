# Copyright 2026 Steven Cutting
"""Tests for smolquint.toml project initialization, loading, and validation."""

from pathlib import Path

import pytest

from smolquint.config import (
    CONFIG_FILENAME,
    SCHEMA_VERSION,
    STARTER_SPEC_RELPATH,
    init_project,
    load_config,
)
from smolquint.errors import ConfigError, ConfigExistsError


def test_init_project_writes_config_and_starter_spec(tmp_path: Path) -> None:
    """`init_project` creates a valid `smolquint.toml` and starter spec."""
    result = init_project(tmp_path)

    assert result.config_path == tmp_path / CONFIG_FILENAME
    assert result.spec_path == tmp_path / STARTER_SPEC_RELPATH
    assert result.config_path.is_file()
    assert result.spec_path.is_file()

    cfg = load_config(tmp_path)
    assert cfg.root == tmp_path.resolve()
    assert cfg.config_path == tmp_path.resolve() / CONFIG_FILENAME
    assert cfg.schema_version == SCHEMA_VERSION
    assert cfg.specs == (STARTER_SPEC_RELPATH,)

    spec_text = result.spec_path.read_text(encoding="utf-8")
    assert "module counter" in spec_text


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
