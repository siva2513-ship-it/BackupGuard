"""L3's result is compared with the damage record, and only after it has ended."""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from backupguard.lab import verification_adapter as engine
from backupguard.lab.dataset_generator import EDGE_FILES, MIB, Cancelled, DatasetSpec
from backupguard.lab.experiment import Experiment, InvalidAction, State
from backupguard.lab.fault_injector import FAULTS, SILENT, FaultSpec
from backupguard.lab.scoring import EXPECTED, score

BIG = "part-00/synthetic-00005.bin"
MANIFEST = SimpleNamespace(files={
    "a": SimpleNamespace(chunks=[{"offset": 0, "length": 10}, {"offset": 10, "length": 10}]),
})


@pytest.fixture
def exp(tmp_path):
    exp = Experiment(tmp_path / "lab")
    exp.generate(DatasetSpec("mixed", count=6))
    exp.create_backup()
    yield exp
    exp.box.lock.release()


# The whole path, with the real L3


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_l3_is_right_about_every_fault(exp, fault):
    exp.inject_fault(FaultSpec(fault, file=BIG))
    result = exp.verify()
    verdict = result["score"]
    assert exp.state == State.COMPLETED and exp.allowed_actions() == {"reset", "timestamps"}
    assert verdict["correct"] and verdict["observed"] == [EXPECTED[fault]], verdict
    could_not_check = {"unreachable", "permission_denied", "interrupted", "source_changing"}
    assert verdict["outcome"] == ("inconclusive" if fault in could_not_check else "detected")
    assert verdict["located"] is (True if fault in SILENT | {"truncate": 0, "overwrite": 0} else None)
    trust = {"manifest_tamper": "failed", "manifest_rollback": "failed", "wrong_key": "failed",
             "unreachable": "not checked", "interrupted": "not checked"}
    assert result["l3"]["manifest_trust"] == trust.get(fault, "authenticated")
    assert [b["method"] for b in result["baselines"]] == ["timestamp", "timestamp_and_size"]
    saved = json.loads((exp.box.folder("records") / "result.json").read_text())
    assert saved == result


@pytest.mark.parametrize("fault", ["bit_flip", "permission_denied", "source_changing"])
@pytest.mark.parametrize("file", [
    path for path, size in EDGE_FILES if size == 1 or not path.isascii() or len(path) > 260])
def test_unusual_names_and_sizes(tmp_path, file, fault):
    exp = Experiment(tmp_path / "lab")
    exp.generate(DatasetSpec("edge"))
    exp.create_backup()
    exp.inject_fault(FaultSpec(fault, file=file))
    result = exp.verify()
    assert result["score"]["correct"], result["score"]
    assert [f["file"] for f in result["l3"]["findings"] if f["status"] != "VERIFIED"] == [file]
    exp.box.lock.release()


def test_healthy_control(exp):
    result = exp.verify()
    assert result["score"]["outcome"] == "correctly healthy" and result["score"]["correct"]
    assert {f["status"] for f in result["l3"]["findings"]} == {"VERIFIED"}
    assert [b["verdict"] for b in result["baselines"]] == ["no problem found"] * 2
    assert result["l3"]["bytes_read"] == exp.backup_summary["bytes"]


def test_the_findings_are_the_ones_l3_wrote(exp):
    exp.inject_fault(FaultSpec("bit_flip", file=BIG))
    result = exp.verify()
    newest = max((exp.box.folder("state") / "audits/lab").glob("*.json"))
    assert result["l3"]["findings"] == json.loads(newest.read_text())["findings"]


def test_the_record_is_not_available_to_l3(exp, monkeypatch):
    """L3 gets the same command and environment with and without a fault."""
    calls = []
    real = engine.subprocess.Popen

    def spy(command, **kwargs):
        calls.append((command, kwargs["env"], kwargs["cwd"]))
        return real(command, **kwargs)

    exp.inject_fault(FaultSpec("bit_flip", file=BIG))
    monkeypatch.setattr(engine.subprocess, "Popen", spy)
    exp.verify()
    ((command, env, cwd),) = calls
    assert command[1:] == [
        "-m", "backupguard.lab.worker", "verify", "lab", "--level", "L3", "--strict"]
    assert env == engine._environment(exp.box) and cwd == exp.box.path


def test_a_wrong_answer_from_l3_is_scored_as_wrong(exp, monkeypatch):
    """If L3 missed the damage, the Lab must say so."""
    real = engine.run_verify

    def blind(*args, **kwargs):
        result = real(*args, **kwargs)
        healthy = [{**f, "status": "VERIFIED"} for f in result.findings]
        return engine.VerifyResult(0, result.seconds, result.audit, healthy)

    exp.inject_fault(FaultSpec("bit_flip", file=BIG))
    monkeypatch.setattr(engine, "run_verify", blind)
    verdict = exp.verify()["score"]
    assert verdict["outcome"] == "missed" and not verdict["correct"]
    assert verdict["located"] is False and exp.events[-1].level == "ERROR"


def test_verify_needs_a_backup_and_runs_once(tmp_path):
    exp = Experiment(tmp_path / "lab")
    for prepare in (lambda: None, lambda: exp.generate(DatasetSpec("single", size=MIB))):
        prepare()
        with pytest.raises(InvalidAction):
            exp.verify()
    exp.create_backup()
    exp.verify()
    with pytest.raises(InvalidAction):
        exp.verify()
    exp.box.lock.release()


def test_verify_can_be_cancelled(exp, monkeypatch):
    real = engine.subprocess.Popen
    processes = []

    def slow(command, **kwargs):
        processes.append(real([command[0], "-c", "import time; time.sleep(60)"], **kwargs))
        return processes[-1]

    monkeypatch.setattr(engine.subprocess, "Popen", slow)
    errors = []

    def run():
        try:
            exp.verify()
        except Cancelled as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 20
    while not processes and time.monotonic() < deadline:
        time.sleep(0.01)
    exp.cancel()
    thread.join(20)
    assert errors and exp.state == State.CANCELLED and exp.result is None


# Scoring rules, with made-up findings


def _fault(**changes):
    record = {"fault": "bit_flip", "where": "store", "file": "a", "key": "k/a",
              "ranges": [[12, 12]], "bytes_changed": 1, "changes": [{"offset": 12}]}
    return {**record, **changes}


def _finding(status, file="a", chunk_id=None):
    return {"status": status, "file": file, "chunk_id": chunk_id}


def test_right_status_and_chunk():
    s = score(_fault(), [_finding("CORRUPTED", chunk_id="1"), _finding("VERIFIED", "b")], MANIFEST)
    assert (s.outcome, s.correct, s.located, s.damaged_chunks) == ("detected", True, True, [1])


@pytest.mark.parametrize("chunks", ["0", "0,1", None])
def test_wrong_chunk_is_not_located(chunks):
    s = score(_fault(), [_finding("CORRUPTED", chunk_id=chunks)], MANIFEST)
    assert s.outcome == "detected" and s.located is False


def test_wrong_status_is_detected_but_not_correct():
    s = score(_fault(), [_finding("STALE", chunk_id="1")], MANIFEST)
    assert s.outcome == "detected" and not s.correct


def test_problem_reported_for_another_file_is_not_detection():
    s = score(_fault(), [_finding("VERIFIED"), _finding("CORRUPTED", "b")], MANIFEST)
    assert s.outcome == "missed" and len(s.false_alarms) == 1 and not s.correct


def test_extra_problem_elsewhere_makes_it_incorrect():
    s = score(_fault(), [_finding("CORRUPTED", chunk_id="1"), _finding("MISSING", "b")], MANIFEST)
    assert s.outcome == "detected" and len(s.false_alarms) == 1 and not s.correct


@pytest.mark.parametrize("status", ["UNREACHABLE", "PERMISSION_DENIED", "NOT_VERIFIED", "INTERRUPTED"])
def test_could_not_check_is_neither_found_nor_healthy(status):
    assert score(_fault(), [_finding(status)], MANIFEST).outcome == "inconclusive"
    assert score(None, [_finding(status)], MANIFEST).outcome == "inconclusive"


def test_no_findings_is_never_healthy():
    assert score(None, [], MANIFEST).outcome == "inconclusive"
    assert score(_fault(), [], MANIFEST).outcome == "inconclusive"


def test_healthy_backup_called_damaged_is_a_false_alarm():
    s = score(None, [_finding("CORRUPTED"), _finding("VERIFIED", "b")], MANIFEST)
    assert s.outcome == "false alarm" and not s.correct


def test_unknown_file_elsewhere_does_not_count_for_an_orphan():
    fault = _fault(fault="orphan", file=None, key="k/unexpected.bin", ranges=[])
    s = score(fault, [_finding("ORPHANED", "k/other.bin")], MANIFEST)
    assert s.outcome == "missed" and s.false_alarms


def test_every_fault_has_an_expected_status():
    assert set(EXPECTED) == set(FAULTS)
