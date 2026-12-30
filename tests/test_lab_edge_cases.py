"""The 30 edge cases: real experiments whose results are never filled in."""

import importlib.util
import json
import threading
import time

import pytest

from backupguard.lab import edge_cases, scoring
from backupguard.lab import verification_adapter as engine
from backupguard.lab.edge_cases import (
    CANCELLED, CASES, ERROR, FAILED, NOT_IMPLEMENTED, NOT_RUN, PASSED, WAITING, Suite, find,
)
from backupguard.lab.fault_injector import FAULTS
from backupguard.lab.sandbox import LabError

BIT_FLIP = next(c.number for c in CASES if c.fault and c.fault.fault == "bit_flip")
HEALTHY = 1


@pytest.fixture
def suite(tmp_path):
    yield Suite(tmp_path / "lab")
    root = tmp_path / "lab"
    assert not root.exists() or not list(root.iterdir())  # every case cleaned up


def _run(suite, *numbers):
    suite.prepare(list(numbers))
    suite.run()
    return [suite.state(find(n)) for n in numbers]


def test_there_are_30_different_cases():
    assert [c.number for c in CASES] == list(range(1, 31))
    assert len({c.title for c in CASES}) == 30
    used = {c.fault.fault for c in CASES if c.fault}
    assert used == set(FAULTS) - {"middle_byte"}  # the same as "bit_flip" in the middle


def test_every_case_passes_against_the_real_l3(suite):
    numbers = [c.number for c in CASES if c.implemented]
    assert _run(suite, *numbers) == [PASSED] * 28
    for number in numbers:
        case, result = find(number), suite.result(number)
        assert result.actual == [case.expected]
        assert result.seconds > result.l3_seconds > 0
        found = {f["status"] for f in result.evidence["result"]["l3"]["findings"]}
        assert case.expected in found
        assert bool(result.evidence["damage"]) == bool(case.fault)
        assert result.evidence["result"]["score"]["located"] in (True, None)


@pytest.mark.parametrize("number, change", [
    (BIT_FLIP, {"status": "VERIFIED"}),  # damage missed
    (BIT_FLIP, {"status": "MISSING"}),  # noticed, but given the wrong name
    (HEALTHY, {"status": "CORRUPTED"}),  # false alarm
])
def test_a_wrong_answer_fails_the_case(suite, monkeypatch, number, change):
    real = engine.run_verify

    def wrong(box, *args, **kwargs):
        result = real(box, *args, **kwargs)
        if kwargs or len(args) < 3:  # the clean control
            return result
        for finding in result.findings:
            if finding["file"] == "part-00/synthetic-00005.bin":
                finding.update(change)
        return result

    monkeypatch.setattr(engine, "run_verify", wrong)
    assert _run(suite, number) == [FAILED]
    assert change["status"] in suite.result(number).actual


def test_a_changed_expectation_fails_the_case(suite, monkeypatch):
    monkeypatch.setitem(scoring.EXPECTED, "bit_flip", "MISSING")
    assert _run(suite, BIT_FLIP) == [FAILED]


def test_a_case_that_breaks_is_an_error_and_the_next_one_runs(suite, monkeypatch):
    real, calls = engine.run_backup, []

    def broken_once(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("secret detail")
        return real(*args)

    monkeypatch.setattr(engine, "run_backup", broken_once)
    assert _run(suite, BIT_FLIP, HEALTHY) == [ERROR, PASSED]
    broken = suite.result(BIT_FLIP)
    assert broken.actual == [] and broken.evidence["result"] is None
    assert "RuntimeError" in broken.evidence["problem"]


def test_missing_features_have_no_result(suite):
    missing = [c for c in CASES if not c.implemented]
    assert len(missing) == 2
    for case in missing:
        assert suite.state(case) == NOT_IMPLEMENTED and case.expected is None
        with pytest.raises(LabError, match="not implemented"):
            suite.prepare([HEALTHY, case.number])
    assert suite.state(find(HEALTHY)) == NOT_RUN  # the refused list queued nothing


def test_the_missing_features_are_really_missing(suite, tmp_path):
    """When this fails, the feature exists and its card needs a real test."""
    assert importlib.util.find_spec("backupguard.restore") is None
    from backupguard import cli
    for level in ("L1", "L2"):
        assert cli.main(["verify", "anything", "--level", level]) == 2


def test_cancel_stops_the_running_case_and_the_waiting_ones(suite):
    suite.prepare([BIT_FLIP, HEALTHY])
    assert suite.state(find(HEALTHY)) == WAITING
    thread = threading.Thread(target=suite.run)
    thread.start()
    while not (suite._experiment and suite._experiment.box):
        time.sleep(0.01)
    assert suite.cancel() is True
    thread.join(10)
    assert not thread.is_alive()
    assert suite.state(find(BIT_FLIP)) == CANCELLED and suite.state(find(HEALTHY)) == NOT_RUN
    assert suite.cancel() is False
    assert _run(suite, HEALTHY) == [PASSED]  # usable again


def test_cancel_does_not_wait_for_a_slow_step(suite, monkeypatch):
    real = engine.subprocess.Popen
    monkeypatch.setattr(engine.subprocess, "Popen", lambda command, **kwargs: real(
        [command[0], "-c", "import time; time.sleep(60)"], **kwargs))
    suite.prepare([HEALTHY])
    thread = threading.Thread(target=suite.run)
    thread.start()
    while not (suite._experiment and suite._experiment.state.value == "BACKING_UP"):
        time.sleep(0.01)
    suite.cancel()
    thread.join(10)
    assert not thread.is_alive() and suite.state(find(HEALTHY)) == CANCELLED


def test_running_again_forgets_the_old_result(suite):
    _run(suite, HEALTHY)
    suite.prepare([HEALTHY])
    assert suite.state(find(HEALTHY)) == WAITING and suite.result(HEALTHY) is None


def test_evidence_can_be_saved_and_hides_the_servers_folder(suite, tmp_path):
    _run(suite, BIT_FLIP)
    text = json.dumps(suite.result(BIT_FLIP).evidence)
    assert tmp_path.name not in text and "<sandbox>" in text
    assert "HMAC" not in text


def test_unknown_numbers_are_refused(suite):
    for number in (0, 31, -1):
        with pytest.raises(LabError):
            suite.prepare([number])
    assert edge_cases.find(30).id == "EC-30"
