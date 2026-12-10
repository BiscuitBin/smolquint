# Changelog

All notable changes to `smolquint` are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) using canonical [PEP 440](https://peps.python.org/pep-0440/) versions. While the major version is `0`, breaking changes may appear in minor releases. Nothing has been published yet, so there is no released version section.

## [Unreleased]

### Added

- Installable `smolquint` package skeleton (`smolquint.__version__` read from installed metadata) and placeholder Typer CLI supporting `--help`, `--version`, `version`, and `python -m smolquint`.
- Self-contained developer toolchain (`uv`, `just`, `just initialize`, offline read-only `just check`, and `just fix`) with `ruff`, strict `mypy`, `prek` commit hooks, 95% line-and-branch coverage floor, offline wheel and sdist smoke testing, and the `alliumpy` specification gate.
- GitHub Actions CI workflow on Linux (Python 3.11 and 3.14) and Apple Silicon macOS (Python 3.14) behind a single required `check` status job.
- PyPI release workflow using Trusted Publishing in a `release` environment, tag and `main`-ancestry verification, cache-free single-build artifact smoke testing, and the release guide (`docs/releasing.md`).
- `smolquint init` (writing `smolquint.toml` and starter spec `specs/counter.qnt` without overwriting existing files) and `smolquint check` (downloading and SHA-256-verifying the release-pinned Quint `0.35.0` binary for Linux x86_64 and macOS arm64 into a per-user cache, reusing the cache across runs, and typechecking every configured spec with failure attribution).
- Process-runner and HTTPS-only downloader seams with in-memory fakes for offline tests, plus a separate `just live` recipe, `fixtures/basic/` fixture project, non-required `.github/workflows/live.yml` workflow, and decision records 0012–0015.
- Dual installation route support and fixture tests covering both standalone `uvx`/`pipx` usage (`fixtures/non-python/` via a locally built wheel) and Python dev-dependency usage (`fixtures/python-dev/`), tested offline against the fake seams in `just check` and against real Quint in `just live`, plus documentation for both routes and decision record 0017.
- `smolquint doctor` (human-readable and `--json`) reporting host platform, virtualization availability behind a `VirtualizationProbe` seam (`sysctl kern.hv_support` on macOS, `/dev/kvm` on Linux, and `FakeVirtualizationProbe` for offline tests), pinned tool installation and SHA-256 pin-match status in the per-user cache, and feature availability (`check`, `verify`, `studio`), plus reusable `smolquint.capabilities` Studio capability checks (`check_studio_capability`, `require_studio_capability`) and decision record 0018.
