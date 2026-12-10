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
- `smolquint verify` with explicit `[[verify.instances]]` configuration in `smolquint.toml` (name, spec, Quint identifier validation for main/init/step/invariants, max steps, and optional timeouts), SHA-256-verified Eclipse Temurin 21 JRE and Apalache archive caching with safe extraction and integrity manifests, directly owned pinned Apalache server startup with TCP listener ownership checks and single-deadline bounded port retries, whole-command deferred `SIGINT`/`SIGTERM` cancellation and process-group teardown, strict `--out` JSON classification requiring non-empty counterexample traces and per-instance setup resilience with distinct exit codes (`0` held, `1` violated, `3` tool/config/install error), extensible `VerifyCheckResult` / `VerifyReport` result model, `fixtures/verify/` live fixture, and decision records 0019–0020.
