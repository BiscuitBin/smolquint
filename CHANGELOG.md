# Changelog

All notable changes to `smolquint` are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) using canonical [PEP 440](https://peps.python.org/pep-0440/) versions. While the major version is `0`, breaking changes may appear in minor releases. Nothing has been published yet, so there is no released version section.

## [Unreleased]

### Added

- Installable `smolquint` package skeleton (`smolquint.__version__` read from installed metadata) and placeholder Typer CLI supporting `--help`, `--version`, `version`, and `python -m smolquint`.
- Self-contained developer toolchain (`uv`, `just`, `just initialize`, offline read-only `just check`, and `just fix`) with `ruff`, strict `mypy`, `prek` commit hooks, 95% line-and-branch coverage floor, offline wheel and sdist smoke testing, and the `alliumpy` specification gate.
- GitHub Actions CI workflow on Linux (Python 3.11 and 3.14) and Apple Silicon macOS (Python 3.14) behind a single required `check` status job.
- PyPI release workflow using Trusted Publishing in a `release` environment, tag and `main`-ancestry verification, cache-free single-build artifact smoke testing, and the release guide (`docs/releasing.md`).
