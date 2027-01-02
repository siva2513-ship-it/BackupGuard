"""Every fault changes exactly what its record says, and the real L3 sees it."""

import hashlib
import json
import os
import threading

import pytest

from backupguard.lab import verification_adapter as engine
from backupguard.lab.dataset_generator import MIB, DatasetSpec
from backupguard.lab.experiment import Experiment, InvalidAction, State
from backupguard.lab.fault_injector import (
    FAULTS,
    MAX_CHANGES_LISTED,
    SILENT,
    SIMULATED,
    FaultSpec,
    NotPossible,
)
from backupguard.lab.sandbox import LabError

BIG = "part-00/synthetic-00005.bin"  # 5 MiB, so more than one chunk
EMPTY = "part-00/synthetic-00000.bin"
ONE_BYTE = "part-00/synthetic-00001.bin"

EXPECTED = {
    **dict.fromkeys(SILENT, "CORRUPTED"),
    "truncate": "CONTENT_MISMATCH",
    "append": "CONTENT_MISMATCH",
    "overwrite": "CONTENT_MISMATCH",
    "missing": "MISSING",
    "stale": "STALE",
    "orphan": "ORPHANED",
    "source_modified": "OUTDATED",
    "source_deleted": "SOURCE_DELETED",
    "unprotected": "UNPROTECTED",
    "manifest_tamper": "MANIFEST_INVALID",
    "manifest_rollback": "MANIFEST_ROLLBACK",
    "wrong_key": "MANIFEST_INVALID",
}


@pytest.fixture
def exp(tmp_path):
    exp = Experiment(tmp_path / "lab")
    exp.generate(DatasetSpec("mixed", count=6))
    exp.create_backup()
    yield exp
    if exp.box:
        exp.box.lock.release()


def _tree(box):
    """Size, time and hash of every file the fault could touch."""
    return {
        p.relative_to(box.path).as_posix(): (
            p.stat().st_size, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for name in ("source", "store", "state") for p in box.folder(name).rglob("*")
        if p.is_file() and "audits" not in p.parts
    }


def _verify(exp):
    lines = []
    audit = engine.run_verify(exp.box, threading.Event(), lines.append).audit
    return audit, {f["status"] for f in audit["findings"]} - {"VERIFIED"}


@pytest.mark.parametrize("fault", sorted(SILENT))
def test_silent_faults(exp, fault):
    before = _tree(exp.box)
    stored = {p: (exp.box.folder("store") / "backups/lab/data/v000001" / p).read_bytes()
              for p in exp.backup_summary["sha256"]}
    record = exp.inject_fault(FaultSpec(fault, file=BIG, quantity=5))
    after = _tree(exp.box)

    # Only one stored file changed, and only its content.
    name = f"store/{record['key']}"
    assert [n for n in before if before[n] != after[n]] == [name] and before.keys() == after.keys()
    assert before[name][:2] == after[name][:2] and before[name][2] != after[name][2]

    # The record matches a comparison made without it.
    old, new = stored[BIG], (exp.box.path / name).read_bytes()
    real = [i for i, (a, b) in enumerate(zip(old, new)) if a != b]
    assert record["bytes_changed"] == len(real) > 0
    assert [c["offset"] for c in record["changes"]] == real[:MAX_CHANGES_LISTED]
    for change in record["changes"]:
        a, b = old[change["offset"]], new[change["offset"]]
        assert (change["original"], change["modified"]) == (a, b)
        assert sum(1 << bit for bit in change["bits"]) == a ^ b
    assert all(any(low <= i <= high for low, high in record["ranges"]) for i in real)

    # L3 names the file and exactly the damaged chunks.
    audit, found = _verify(exp)
    assert found == {"CORRUPTED"}
    finding = next(f for f in audit["findings"] if f["status"] == "CORRUPTED")
    chunks = engine.read_manifest(exp.box).files[BIG].chunks
    damaged = sorted({n for n, c in enumerate(chunks) for i in real
                      if c["offset"] <= i < c["offset"] + c["length"]})
    assert len(damaged) == 2 if fault == "chunk_boundary" else damaged
    if fault == "whole_chunk":
        assert len(damaged) == 1 and len(real) == chunks[damaged[0]]["length"]
    assert finding["file"] == BIG and finding["chunk_id"] == ",".join(map(str, damaged))


@pytest.mark.parametrize("fault", sorted(set(EXPECTED) - set(SILENT)))
def test_visible_faults_get_the_right_name_from_l3(exp, fault):
    record = exp.inject_fault(FaultSpec(fault, file=BIG))
    assert record["silent"] is False and exp.state == State.FAULT_INJECTED
    audit, found = _verify(exp)
    assert found == {EXPECTED[fault]}, audit["findings"]
    if record["file"]:
        files = {f["file"] for f in audit["findings"] if f["status"] == EXPECTED[fault]}
        assert record["file"] in files or files == {None}


def test_disconnected_store_is_unreachable(exp):
    exp.inject_fault(FaultSpec("unreachable"))
    result = engine.run_verify(exp.box, threading.Event(), lambda line: None)
    assert result.exit_code == 2 and result.audit is None  # L3 writes no audit in this case
    assert [f["status"] for f in result.findings] == ["UNREACHABLE"]
    folder = exp.box.path
    exp.reset()
    assert not folder.exists()


def test_every_fault_is_covered():
    assert set(FAULTS) == set(EXPECTED) | {"unreachable"} | set(SIMULATED)


def _simulate(exp, fault):
    record = exp.inject_fault(FaultSpec(fault, file=BIG))
    assert record["simulated"] and not record["silent"]
    before = _tree(exp.box)
    lines = []
    result = engine.run_verify(
        exp.box, threading.Event(), lines.append, (fault, record["key"]))
    changed = {n for n, v in _tree(exp.box).items() if before.get(n) != v}
    return result, [f for f in result.findings if f["status"] != "VERIFIED"], changed


def test_permission_denied_while_checking(exp):
    result, (finding,), changed = _simulate(exp, "permission_denied")
    assert (finding["status"], finding["file"]) == ("PERMISSION_DENIED", BIG)
    assert result.exit_code == 2 and not changed
    assert result.audit["files_verified"] == 5  # the other files were still checked


def test_original_that_keeps_changing(exp):
    original = exp.box.file("source", BIG).read_bytes()
    result, (finding,), changed = _simulate(exp, "source_changing")
    assert (finding["status"], finding["file"]) == ("UNSTABLE_FILE", BIG)
    assert result.exit_code == 2 and changed == {f"source/{BIG}"}
    assert exp.box.file("source", BIG).read_bytes() != original


def test_killed_check_claims_nothing_and_can_be_repeated(exp):
    result, (finding,), changed = _simulate(exp, "interrupted")
    assert finding["status"] == "INTERRUPTED" and result.audit is None and not changed
    assert len(result.findings) == 1  # no file is called verified
    assert engine.run_verify(exp.box, threading.Event(), lambda line: None).exit_code == 0


def test_stale_uses_two_genuine_signed_versions(exp):
    first = exp.backup_summary["sha256"][BIG]
    record = exp.inject_fault(FaultSpec("stale", file=BIG))
    assert exp.backup_summary["manifest_version"] == 2
    assert exp.backup_summary["sha256"][BIG] != first
    assert hashlib.sha256(exp.box.file("store", record["key"]).read_bytes()).hexdigest() == first
    assert not record["time_unchanged"]


@pytest.mark.parametrize("position, offset", [(0, 0), (50, 5 * MIB // 2), (100, 5 * MIB - 1)])
def test_position_chooses_the_byte(exp, position, offset):
    record = exp.inject_fault(FaultSpec("bit_flip", position=position, file=BIG))
    assert [c["offset"] for c in record["changes"]] == [offset]
    assert len(record["changes"][0]["bits"]) == 1


def test_one_byte_file_can_be_damaged(exp):
    exp.inject_fault(FaultSpec("bit_flip", file=ONE_BYTE))
    assert _verify(exp)[1] == {"CORRUPTED"}


@pytest.mark.parametrize("spec", [
    FaultSpec("bit_flip", file=EMPTY), FaultSpec("truncate", file=EMPTY),
    FaultSpec("chunk_boundary", file=ONE_BYTE), FaultSpec("random_bits", quantity=2, file=ONE_BYTE),
    FaultSpec("bit_flip", file="../../secret.txt"), FaultSpec("missing", file="not-there"),
])
def test_impossible_faults_change_nothing(exp, spec):
    before = _tree(exp.box)
    with pytest.raises(NotPossible):
        exp.inject_fault(spec)
    assert _tree(exp.box) == before and exp.fault is None
    assert exp.state == State.BACKUP_READY  # another fault can be chosen


@pytest.mark.parametrize("bad", [
    {"fault": "rm -rf"}, {"fault": "bit_flip", "position": -1}, {"fault": "bit_flip", "position": 101},
    {"fault": "bit_flip", "position": float("nan")}, {"fault": "bit_flip", "position": "50"},
    {"fault": "bit_flip", "quantity": 0}, {"fault": "bit_flip", "quantity": 1001},
    {"fault": "bit_flip", "seed": -1}, {"fault": "bit_flip", "file": 5},
])
def test_bad_settings_are_refused(bad):
    with pytest.raises(LabError):
        FaultSpec(**bad)


def test_same_seed_same_damage(tmp_path):
    records = []
    for name, seed in (("a", 7), ("b", 7), ("c", 8)):
        exp = Experiment(tmp_path / name)
        exp.generate(DatasetSpec("many", size=5000, count=20))
        exp.create_backup()
        record = exp.inject_fault(FaultSpec("random_bits", quantity=3, seed=seed))
        records.append((record["file"], record["changes"]))
        exp.box.lock.release()
    assert records[0] == records[1] != records[2]


def test_the_record_is_saved_apart_from_what_the_verifier_reads(exp):
    record = exp.inject_fault(FaultSpec("bit_flip", file=BIG))
    assert json.loads((exp.box.folder("records") / "fault.json").read_text()) == record
    assert record["experiment_id"] == exp.box.experiment_id
    audit, _ = _verify(exp)
    assert "bit_flip" not in json.dumps(audit)
    for name in ("source", "store", "state"):
        for path in exp.box.folder(name).rglob("*"):
            assert not path.is_file() or b"bit_flip" not in path.read_bytes()
    os.unlink(exp.box.folder("records") / "fault.json")
    assert _verify(exp)[1] == {"CORRUPTED"}  # the verifier does not need it


def test_injection_needs_a_checked_backup(tmp_path):
    exp = Experiment(tmp_path / "lab")
    with pytest.raises(InvalidAction):
        exp.inject_fault(FaultSpec("bit_flip"))
    exp.generate(DatasetSpec("single", size=10))
    with pytest.raises(InvalidAction):
        exp.inject_fault(FaultSpec("bit_flip"))
    exp.box.lock.release()
