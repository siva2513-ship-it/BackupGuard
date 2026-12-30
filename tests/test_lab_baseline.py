"""The timestamp checks look at the same sandbox and never at file contents."""

import builtins
import os

import pytest

from backupguard.lab import baseline
from backupguard.lab.baseline import COULD_NOT_CHECK, NO_PROBLEM, PROBLEM
from backupguard.lab.dataset_generator import DatasetSpec
from backupguard.lab.experiment import Experiment
from backupguard.lab.fault_injector import FAULTS, SILENT, SIMULATED, FaultSpec

BIG = "part-00/synthetic-00005.bin"

# What the definition gives for (timestamp only, timestamp and size).
EXPECTED = {
    **dict.fromkeys(SILENT, (NO_PROBLEM, NO_PROBLEM)),
    "truncate": (NO_PROBLEM, PROBLEM),
    "append": (NO_PROBLEM, PROBLEM),
    "overwrite": (NO_PROBLEM, PROBLEM),
    "missing": (PROBLEM, PROBLEM),
    "stale": (NO_PROBLEM, NO_PROBLEM),
    "orphan": (NO_PROBLEM, NO_PROBLEM),
    "source_modified": (PROBLEM, PROBLEM),
    "source_deleted": (NO_PROBLEM, NO_PROBLEM),
    "unprotected": (PROBLEM, PROBLEM),
    "manifest_tamper": (NO_PROBLEM, NO_PROBLEM),
    "manifest_rollback": (NO_PROBLEM, NO_PROBLEM),
    "wrong_key": (NO_PROBLEM, NO_PROBLEM),
    "unreachable": (COULD_NOT_CHECK, COULD_NOT_CHECK),
    **dict.fromkeys(SIMULATED, (NO_PROBLEM, NO_PROBLEM)),
}


@pytest.fixture
def exp(tmp_path):
    exp = Experiment(tmp_path / "lab")
    exp.generate(DatasetSpec("mixed", count=6))
    exp.create_backup()
    yield exp
    exp.box.lock.release()


def _both(exp):
    return [baseline.check(exp.box, m) for m in (baseline.TIMESTAMP, baseline.TIMESTAMP_AND_SIZE)]


def test_healthy_backup_has_no_problem(exp):
    for result in _both(exp):
        assert result.verdict == NO_PROBLEM and result.files_checked == 6 and not result.problems


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_verdict_for_every_fault(exp, fault):
    record = exp.inject_fault(FaultSpec(fault, file=BIG))
    results = _both(exp)
    assert tuple(r.verdict for r in results) == EXPECTED[fault]
    for result in results:
        if result.verdict == PROBLEM:
            assert [p["file"] for p in result.problems] == [record["file"]]


def test_file_contents_are_never_opened(exp, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a timestamp check opened a file")

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", refuse)
        m.setattr(os, "open", refuse)
        results = _both(exp)
    assert [r.bytes_read for r in results] == [0, 0]


def test_newest_version_wins_past_nine(exp):
    data = exp.box.folder("store") / "backups/lab/data"
    for version in (2, 10):
        copy = data / f"v{version:06}" / BIG
        copy.parent.mkdir(parents=True)
        copy.write_bytes(b"x" * version)
    assert baseline._newest_copies(data)[BIG].st_size == 10


def test_long_and_unicode_names(tmp_path):
    exp = Experiment(tmp_path / "lab")
    exp.generate(DatasetSpec("edge"))
    exp.create_backup()
    assert [r.verdict for r in _both(exp)] == [NO_PROBLEM, NO_PROBLEM]
    exp.box.lock.release()


def test_unknown_method_is_refused(exp):
    with pytest.raises(ValueError):
        baseline.check(exp.box, "sha256")
