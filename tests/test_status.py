"""Tests for the shared status model."""

from __future__ import annotations

import pytest

from backupguard import status
from backupguard.status import Finding

GROUPS = {
    "is_healthy": status.HEALTHY,
    "is_partial": status.PARTIAL_EVIDENCE,
    "is_damaged": status.DAMAGED_OR_INCOMPLETE,
    "is_trust_failure": status.TRUST_FAILURE,
    "is_could_not_check": status.COULD_NOT_CHECK,
    "is_information": status.INFORMATION,
}


@pytest.mark.parametrize("value", sorted(status.ALL_STATUSES))
def test_each_status_belongs_to_exactly_one_group(value: str):
    finding = Finding(value)
    matches = [name for name in GROUPS if getattr(finding, name)()]
    assert len(matches) == 1
    assert value in GROUPS[matches[0]]


@pytest.mark.parametrize("value", ["VERIFED", "", status.INTERRUPTED])
def test_unknown_status_rejected(value: str):
    with pytest.raises(ValueError):
        Finding(value)
