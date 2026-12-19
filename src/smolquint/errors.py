# Copyright 2026 Steven Cutting
"""Domain exception hierarchy for smolquint."""

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from smolquint.verify import VerifyCheckResult


class SmolquintError(Exception):
    """Base error for user-facing configuration, installation, and execution failures."""


class ConfigError(SmolquintError):
    """Raised when `smolquint.toml` is missing, unreadable, or invalid."""


class ConfigExistsError(ConfigError):
    """Raised when `smolquint init` would overwrite an existing config or starter spec."""


class MissingSpecsError(ConfigError):
    """Raised when one or more specs declared in `smolquint.toml` do not exist on disk."""

    def __init__(self, missing_specs: tuple[Path, ...]) -> None:
        """Record the missing relative spec paths and format a clear error message."""
        self.missing_specs = missing_specs
        joined = ", ".join(spec.as_posix() for spec in missing_specs)
        super().__init__(f"Configured spec(s) not found: {joined}")


class UnsupportedPlatformError(SmolquintError):
    """Raised when the host OS/architecture has no shipped tool pin."""


class CacheLocationError(SmolquintError):
    """Raised when the configured tool cache directory resolves inside the project root."""


class CacheError(SmolquintError):
    """Raised when locking, linking, or publishing an entry in the per-user tool cache fails."""


class DownloadError(SmolquintError):
    """Raised when downloading a pinned tool artifact fails."""


class ChecksumMismatchError(SmolquintError):
    """Raised when a downloaded or cached artifact's SHA-256 does not match its pin."""

    def __init__(
        self,
        *,
        artifact_name: str,
        expected_sha256: str,
        actual_sha256: str,
    ) -> None:
        """Record expected and observed digests and format a diagnostic message."""
        self.artifact_name = artifact_name
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        super().__init__(
            f"Checksum mismatch for {artifact_name}: "
            f"expected {expected_sha256}, got {actual_sha256}"
        )


class ArchiveError(SmolquintError):
    """Raised when a downloaded tool archive is malformed, unsafe, or missing expected entries."""


class ToolExecutionError(SmolquintError):
    """Raised when a managed external tool process cannot be started."""


class StudioUnavailableError(SmolquintError):
    """Raised when Quint Studio cannot run on the current host platform or virtualization setup."""


class MissingMutantPatchesError(ConfigError):
    """Raised when one or more mutant patch files declared in `smolquint.toml` are absent."""

    def __init__(self, missing_patches: tuple[Path, ...]) -> None:
        """Record the missing relative patch paths and format a clear error message."""
        self.missing_patches = missing_patches
        joined = ", ".join(patch.as_posix() for patch in missing_patches)
        super().__init__(f"Configured mutant patch(es) not found: {joined}")


class MutantHeaderError(SmolquintError):
    """Raised when a mutant patch header does not declare exactly one valid Quint property."""


class PatchApplyError(SmolquintError):
    """Raised when a mutant unified diff fails to apply cleanly to the temporary spec copy."""


class MutantPreflightError(SmolquintError):
    """Raised when one or more configured mutants fail static preflight before Apalache runs."""

    def __init__(
        self,
        failures: "tuple[VerifyCheckResult, ...]",
        *,
        total_mutants: int,
    ) -> None:
        """Record the failed mutant results in config order and format the summary error."""
        self.failures = failures
        self.total_mutants = total_mutants
        super().__init__(
            f"{len(failures)} of {total_mutants} mutant(s) failed preflight; no checks were run."
        )


class ReceiptError(SmolquintError):
    """Raised when a split-verify receipt cannot be validated, written, or loaded."""
