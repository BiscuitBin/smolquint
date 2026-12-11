# Copyright 2026 Steven Cutting
"""Pytest configuration for running the suite across AnyIO backends."""

import os

import pytest

SUPPORTED_BACKENDS = frozenset({"asyncio", "trio"})
DEFAULT_BACKEND = "asyncio"
BACKEND_ENV_VAR = "SMOLQUINT_ANYIO_BACKEND"


def resolve_anyio_backend(config: pytest.Config) -> str:
    """Resolve and validate the AnyIO backend from `--backend` or `SMOLQUINT_ANYIO_BACKEND`."""
    cli_value = config.getoption("--backend")
    if cli_value is not None:
        selected = str(cli_value).strip()
        source = "--backend"
    else:
        env_value = os.environ.get(BACKEND_ENV_VAR)
        if env_value is not None and env_value.strip() != "":
            selected = env_value.strip()
            source = BACKEND_ENV_VAR
        else:
            return DEFAULT_BACKEND

    if selected not in SUPPORTED_BACKENDS:
        allowed = ", ".join(sorted(SUPPORTED_BACKENDS))
        msg = f"unsupported AnyIO backend {selected!r} from {source}; expected one of: {allowed}"
        raise pytest.UsageError(msg)
    return selected


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the `--backend` CLI option for selecting the AnyIO test backend."""
    parser.addoption(
        "--backend",
        action="store",
        default=None,
        help=(
            "AnyIO backend to run async tests on (asyncio or trio). "
            f"Overrides {BACKEND_ENV_VAR}; defaults to {DEFAULT_BACKEND!r}."
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    """Validate the selected AnyIO backend before test collection runs."""
    resolve_anyio_backend(config)


@pytest.fixture(scope="session")
def anyio_backend(request: pytest.FixtureRequest) -> str:
    """Select the single AnyIO backend for this pytest session."""
    return resolve_anyio_backend(request.config)
