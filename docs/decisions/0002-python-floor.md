# 0002: Python 3.11 floor and 3.14 development default

## Status

Accepted

## Context

`smolquint` is a CLI installed into contributor and user environments across Linux and macOS. The floor must be low enough to cover widely deployed Python runtimes while keeping modern standard-library features available without backports. At the same time, local development should exercise the current stable CPython release.

## Decision

- Declare `requires-python = ">=3.11"` in `pyproject.toml`.
- Enforce Python 3.11 compatibility statically via `target-version = "py311"` in `ruff.toml` and `python_version = 3.11` in `mypy.ini`.
- Set `.python-version` to `3.14` so `uv` defaults local development to Python 3.14, while keeping `just check` green on both Python 3.11 and 3.14.
- Raise the floor only by hand when older versions reach end-of-life or a required dependency drops support.

## Consequences

- Code can rely on Python 3.11 standard-library features (such as `tomllib` and `hashlib.file_digest`) without compatibility shims.
- Syntax introduced in Python 3.12+ (such as PEP 695 `type` statements) cannot be used until the floor moves; `ruff` and `mypy` catch accidental use locally.
- Because all development tools support Python 3.11+, the same `just check` gate runs identically on both 3.11 and 3.14 without split dependency groups.
