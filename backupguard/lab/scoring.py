"""Compares what a check reported with what was really damaged.

This runs only after the check has ended. The expected statuses come from
ARCHITECTURE.md section 6.2 and are never given to the verifier.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..manifest import Manifest
from ..status import (
    CONTENT_MISMATCH,
    CORRUPTED,
    COULD_NOT_CHECK,
    INTERRUPTED,
    MANIFEST_INVALID,
    MANIFEST_ROLLBACK,
    MISSING,
    ORPHANED,
    OUTDATED,
    PERMISSION_DENIED,
    SOURCE_DELETED,
    STALE,
    UNPROTECTED,
    UNREACHABLE,
    UNSTABLE_FILE,
    VERIFIED,
)
from . import baseline
from .cloud_store import STORED_FAULT
from .fault_injector import HEALTHY_COPY, SILENT

EXPECTED = {
    **dict.fromkeys(SILENT, CORRUPTED),
    "truncate": CONTENT_MISMATCH,
    "append": CONTENT_MISMATCH,
    "overwrite": CONTENT_MISMATCH,
    "missing": MISSING,
    "stale": STALE,
    "orphan": ORPHANED,
    "source_modified": OUTDATED,
    "source_deleted": SOURCE_DELETED,
    "unprotected": UNPROTECTED,
    "manifest_tamper": MANIFEST_INVALID,
    "manifest_rollback": MANIFEST_ROLLBACK,
    "wrong_key": MANIFEST_INVALID,
    "unreachable": UNREACHABLE,
    "permission_denied": PERMISSION_DENIED,
    "interrupted": INTERRUPTED,
    "source_changing": UNSTABLE_FILE,
}

# Outcomes
DETECTED = "detected"
MISSED = "missed"
FALSE_ALARM = "false alarm"
CORRECTLY_HEALTHY = "correctly healthy"
INCONCLUSIVE = "inconclusive"  # could not check: neither found nor healthy

_NO_ANSWER = COULD_NOT_CHECK | {INTERRUPTED}


@dataclass(frozen=True)
class Score:
    outcome: str
    expected: str  # status
    observed: list[str]  # statuses for the affected file, or for all files
    correct: bool  # exactly the expected status, and nothing wrong elsewhere
    false_alarms: list[dict[str, Any]]  # problems reported for undamaged files
    damaged_chunks: list[int] | None  # really damaged; None if chunks do not apply
    reported_chunks: list[int] | None
    located: bool | None  # the two lists above are equal


def score(
    fault: dict[str, Any] | None, findings: list[dict[str, Any]], manifest: Manifest
) -> Score:
    """Score the findings of one check. ``fault`` is None for a healthy backup."""
    problems = [f for f in findings if f["status"] != VERIFIED]
    if fault is None or fault["fault"] == HEALTHY_COPY:
        return _score_healthy(findings, problems)

    # The variant is another object with its own version, so L3 sees that the
    # copy was replaced, not that the recorded one went bad.
    stored = fault.get("method") == STORED_FAULT
    expected = CONTENT_MISMATCH if stored else EXPECTED[fault["fault"]]
    about = [f for f in problems if _is_about(f, fault)]
    false_alarms = [f for f in problems if f not in about]
    observed = _statuses(about) or ([VERIFIED] if findings else [])
    if any(status not in _NO_ANSWER for status in _statuses(about)):
        outcome = DETECTED
    elif about or not findings:
        outcome = INCONCLUSIVE
    else:
        outcome = MISSED

    damaged = damaged_chunks(fault, manifest)
    reported = None
    if damaged is not None:
        reported = sorted(
            {int(n) for f in about if f.get("chunk_id") for n in f["chunk_id"].split(",")}
        )
    return Score(
        outcome=outcome,
        expected=expected,
        observed=observed,
        correct=observed == [expected] and not false_alarms,
        false_alarms=false_alarms,
        damaged_chunks=damaged,
        reported_chunks=reported,
        located=None if damaged is None else damaged == reported,
    )


def baseline_outcome(verdict: str, fault: dict[str, Any] | None) -> str | None:
    """Compare a timestamp check with the truth, in the words used for L3."""
    if fault and fault["simulated"]:
        return None  # it happens during L3, after the timestamp checks have ended
    if verdict == baseline.COULD_NOT_CHECK:
        return INCONCLUSIVE
    if fault and fault["fault"] != HEALTHY_COPY:
        return DETECTED if verdict == baseline.PROBLEM else MISSED
    return FALSE_ALARM if verdict == baseline.PROBLEM else CORRECTLY_HEALTHY


def _score_healthy(findings: list[dict[str, Any]], problems: list[dict[str, Any]]) -> Score:
    if any(f["status"] not in _NO_ANSWER for f in problems):
        outcome = FALSE_ALARM
    elif problems or not findings:
        outcome = INCONCLUSIVE
    else:
        outcome = CORRECTLY_HEALTHY
    return Score(
        outcome=outcome,
        expected=VERIFIED,
        observed=_statuses(findings),
        correct=outcome == CORRECTLY_HEALTHY,
        false_alarms=problems,
        damaged_chunks=None,
        reported_chunks=None,
        located=None,
    )


def _is_about(finding: dict[str, Any], fault: dict[str, Any]) -> bool:
    """True if the finding concerns what was damaged."""
    if fault["file"] is not None:
        # A finding without a file is about the whole backup.
        return finding["file"] in (fault["file"], None)
    if fault["fault"] == "orphan":
        return fault["key"] in (finding["file"], finding.get("key"))
    return finding["file"] is None


def _statuses(findings: list[dict[str, Any]]) -> list[str]:
    return sorted({f["status"] for f in findings})


def damaged_chunks(fault: dict[str, Any], manifest: Manifest) -> list[int] | None:
    """Return the chunks whose bytes changed or were cut off.

    None if the fault did not change bytes of a stored file, or only added
    bytes after its last chunk.
    """
    if fault["where"] != "store" or fault["file"] is None or not fault.get("ranges"):
        return None
    if fault["bytes_changed"] == len(fault["changes"]):
        ranges = [(c["offset"], c["offset"]) for c in fault["changes"]]
    else:
        ranges = [tuple(r) for r in fault["ranges"]]
    return [
        n for n, chunk in enumerate(manifest.files[fault["file"]].chunks)
        if any(
            low < chunk["offset"] + chunk["length"] and high >= chunk["offset"]
            for low, high in ranges
        )
    ] or None
