# Copyright 2026 Steven Cutting
"""smolquint: install, manage and configure Quint and Quint Studio inside a project."""

from importlib.metadata import version as _version

__version__: str = _version("smolquint")

__all__ = ["__version__"]
