"""Shared status model (SRS.md section 2.6).

Every check returns one of these statuses. Partial-evidence statuses
(`METADATA_OK`, `SAMPLE_PASSED`) must never be reported as `VERIFIED`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Healthy
VERIFIED = "VERIFIED"

# Partial evidence
METADATA_OK = "METADATA_OK"
SAMPLE_PASSED = "SAMPLE_PASSED"

# Damaged or incomplete
CORRUPTED = "CORRUPTED"
CONTENT_MISMATCH = "CONTENT_MISMATCH"
MISSING = "MISSING"
STALE = "STALE"
UNPROTECTED = "UNPROTECTED"
OUTDATED = "OUTDATED"
RESTORE_FAILED = "RESTORE_FAILED"

# Trust failure
MANIFEST_INVALID = "MANIFEST_INVALID"
MANIFEST_ROLLBACK = "MANIFEST_ROLLBACK"

# Could not check
UNREACHABLE = "UNREACHABLE"
PERMISSION_DENIED = "PERMISSION_DENIED"
UNSTABLE_FILE = "UNSTABLE_FILE"
NOT_VERIFIED = "NOT_VERIFIED"

# Information
SOURCE_DELETED = "SOURCE_DELETED"
ORPHANED = "ORPHANED"

# Job state (AC-14), not a check result: a Finding cannot carry it.
INTERRUPTED = "INTERRUPTED"


HEALTHY = {VERIFIED}
PARTIAL_EVIDENCE = {METADATA_OK, SAMPLE_PASSED}
DAMAGED_OR_INCOMPLETE = {
    CORRUPTED,
    CONTENT_MISMATCH,
    MISSING,
    STALE,
    UNPROTECTED,
    OUTDATED,
    RESTORE_FAILED,
}
TRUST_FAILURE = {MANIFEST_INVALID, MANIFEST_ROLLBACK}
COULD_NOT_CHECK = {UNREACHABLE, PERMISSION_DENIED, UNSTABLE_FILE, NOT_VERIFIED}
INFORMATION = {SOURCE_DELETED, ORPHANED}

ALL_STATUSES = (
    HEALTHY | PARTIAL_EVIDENCE | DAMAGED_OR_INCOMPLETE | TRUST_FAILURE | COULD_NOT_CHECK | INFORMATION
)


@dataclass(frozen=True)
class Finding:
    """A single verification result for one file or one dataset."""

    status: str
    file: Optional[str] = None
    reason: Optional[str] = None
    last_verified: Optional[str] = None
    suggested_action: Optional[str] = None
    chunk_id: Optional[str] = None
    byte_range: Optional[str] = None
    bytes_read: int = 0
    # Which stored copy was checked
    key: Optional[str] = None
    expected_version_id: Optional[str] = None
    observed_version_id: Optional[str] = None

    def __post_init__(self) -> None:
        # A misspelled status would belong to no group and look like no problem.
        if self.status not in ALL_STATUSES:
            raise ValueError(f"unknown status: {self.status!r}")

    def is_healthy(self) -> bool:
        return self.status in HEALTHY

    def is_partial(self) -> bool:
        return self.status in PARTIAL_EVIDENCE

    def is_damaged(self) -> bool:
        return self.status in DAMAGED_OR_INCOMPLETE

    def is_trust_failure(self) -> bool:
        return self.status in TRUST_FAILURE

    def is_could_not_check(self) -> bool:
        return self.status in COULD_NOT_CHECK

    def is_information(self) -> bool:
        return self.status in INFORMATION
