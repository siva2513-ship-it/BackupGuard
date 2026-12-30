"""Benchmark and stress tests: real trials, and figures checked by hand."""

import csv
import io
import json
import os
import threading
import time

import pytest

from backupguard.lab import benchmark as benchmark_module
from backupguard.lab import job as job_module
from backupguard.lab import stress as stress_module
from backupguard.lab import verification_adapter as engine
from backupguard.lab.benchmark import CLASSES, L3, METHODS, Benchmark, Plan, as_csv
from backupguard.lab.dataset_generator import KIB, MIB, DatasetSpec
from backupguard.lab.metrics import by_fault, confusion, percentile, summarise, wilson
from backupguard.lab.sandbox import LabError
from backupguard.lab.stress import WORKLOADS, StressTest, custom


@pytest.fixture
def root(tmp_path):
    yield tmp_path / "lab"
    assert not (tmp_path / "lab").exists() or not list((tmp_path / "lab").iterdir())


def _trial(fault, outcome, seconds=1.0, exact=True, reported=("CORRUPTED",), read=10, memory=5):
    return {"fault": fault, "class": None, "description": fault, "expected": "CORRUPTED",
            "methods": {L3: {"outcome": outcome, "seconds": seconds, "exact": exact,
                             "reported": list(reported), "bytes_read": read, "peak_memory": memory}}}


# Figures


def test_figures_against_a_calculation_by_hand():
    trials = (
        [_trial("bit_flip", "detected")] * 6 + [_trial("bit_flip", "missed", exact=False)] * 2
        + [_trial("bit_flip", "inconclusive", exact=False)] * 2
        + [_trial(None, "correctly healthy")] * 7 + [_trial(None, "false alarm", exact=False)] * 2
        + [_trial(None, "inconclusive", exact=False)]
    )
    s = summarise(trials, L3)
    assert (s["true_positives"], s["false_negatives"]) == (6, 2)
    assert (s["true_negatives"], s["false_positives"], s["inconclusive"]) == (7, 2, 3)
    assert (s["trials"], s["damaged"], s["healthy"]) == (20, 10, 10)
    assert s["detection_rate"] == 0.6  # 6 of all 10 damaged, also those with no answer
    assert s["recall"] == 0.75 and s["precision"] == 0.75 and s["f1"] == 0.75
    assert s["false_alarm_rate"] == 0.2 and s["classification_accuracy"] == 13 / 20
    assert s["bytes_read"] == 200 and s["bytes_per_second"] == 10 and s["peak_memory"] == 5


def test_undefined_figures_are_none_and_not_zero_or_one():
    only_healthy = summarise([_trial(None, "correctly healthy")], L3)
    for name in ("detection_rate", "detection_interval", "precision", "recall", "f1"):
        assert only_healthy[name] is None, name
    nothing = summarise([], L3)
    assert nothing["trials"] == 0
    assert all(nothing[n] is None for n in ("median_seconds", "p95_seconds", "peak_memory",
                                            "false_alarm_rate", "classification_accuracy"))


def test_percentiles():
    assert percentile([3, 1, 2], 50) == 2 and percentile([4, 1, 2, 3], 50) == 2.5
    assert percentile(range(1, 101), 95) == 95 and percentile([1, 9], 95) == 9
    assert percentile([], 95) is None


def test_interval_against_published_values():
    low, high = wilson(10, 10)
    assert (round(low, 4), high) == (0.7225, 1.0)
    low, high = wilson(5, 10)
    assert (round(low, 4), round(high, 4)) == (0.2366, 0.7634)
    assert wilson(0, 0) is None


def test_confusion_and_detections_by_fault():
    trials = [_trial("a", "detected"), _trial("a", "missed", reported=["VERIFIED"]),
              _trial(None, "correctly healthy"), _trial("b", "inconclusive", reported=[])]
    assert [(r["fault"], r["trials"], r["detected"][L3]) for r in by_fault(trials, [L3])] == [
        ("a", 2, 1), ("b", 1, 0)]
    assert {(r["reported"], r["trials"]) for r in confusion(trials)} == {
        ("CORRUPTED", 2), ("VERIFIED", 1), ("no answer", 1)}


# The plan


def test_plan_covers_every_fault_class_and_healthy_backups():
    plan = Plan(30)
    faults = [fault and fault.fault for _, fault in map(plan.trial, range(30))]
    assert faults.count(None) == 10
    assert {f: faults.count(f) for f in CLASSES} == dict.fromkeys(CLASSES, 2)
    assert sorted(CLASSES.values(), key=lambda c: int(c[1:])) == [f"F{n}" for n in range(1, 11)]
    assert [plan.trial(n) for n in range(30)] == [Plan(30).trial(n) for n in range(30)]
    assert plan.trial(1) != Plan(30, seed=7).trial(1)
    assert Plan(10).trial(9) == Plan(100).trial(9)  # a longer run continues a shorter one


def test_every_trial_has_its_own_files_and_place():
    trials = [Plan(30).trial(n) for n in range(30)]
    assert len({dataset.seed for dataset, _ in trials}) == 30
    positions = [fault.position for _, fault in trials if fault]
    assert len(set(positions)) == 20 and min(positions) < 25 and max(positions) > 75


@pytest.mark.parametrize("bad", [
    {"trials": 0}, {"trials": 101}, {"trials": True}, {"trials": 1.5}, {"mix": "x"},
    {"dataset": "../x"}, {"seed": -1}, {"seed": 2**53},
])
def test_bad_plans_are_refused(bad):
    with pytest.raises(LabError):
        Plan(**bad)


# Real trials


def test_real_benchmark(root):
    bench = Benchmark(root)
    assert bench.report() is None and bench.export() is None
    bench.prepare(Plan(10))
    bench.run()
    report = bench.export()
    assert report["complete"] and not report["failed_trials"] and report["finished_trials"] == 10
    l3, timestamp = report["methods"][L3], report["methods"]["timestamp"]
    assert (l3["true_positives"], l3["true_negatives"]) == (6, 4)
    assert l3["classification_accuracy"] == 1 and l3["peak_memory"] > MIB
    assert l3["bytes_read"] > 0 and l3["median_seconds"] > timestamp["median_seconds"] > 0
    assert timestamp["false_negatives"] > 0 and timestamp["bytes_read"] == 0
    assert timestamp["peak_memory"] is None and timestamp["classification_accuracy"] is None
    assert report["not_implemented"] == ["L1", "L2"] and set(report["methods"]) == set(METHODS)

    # Every method answered in every trial, about the same damage.
    rows = list(csv.DictReader(io.StringIO(as_csv(report))))
    assert len(rows) == 30 and [r["method"] for r in rows[:3]] == list(METHODS)
    assert rows[3]["fault_class"] == "F1" and rows[3]["position_percent"]
    assert all(r["benchmark_seed"] == "42" and r["python"] for r in rows)
    text = json.dumps(report)
    for private in (str(root), os.path.expanduser("~"), "HMAC", os.environ.get("COMPUTERNAME") or "~"):
        assert private not in text

    # The same settings give the same trials and answers.
    def answers(r):
        return [(t["seed"], t["fault"], t["file"], t["position"],
                 [(m["outcome"], m["reported"]) for m in t["methods"].values()]) for t in r["trials"]]

    bench.prepare(Plan(10))
    assert bench.report()["finished_trials"] == 0  # the old ones are gone
    bench.run()
    assert answers(bench.export()) == answers(report)


def test_a_wrong_verifier_gets_bad_figures(root, monkeypatch):
    real = engine.run_verify

    def always_healthy(box, *args, **kwargs):
        result = real(box, *args, **kwargs)
        for finding in result.findings:
            finding["status"] = "VERIFIED"
        return result

    monkeypatch.setattr(engine, "run_verify", always_healthy)
    bench = Benchmark(root)
    bench.prepare(Plan(3, mix="silent"))
    bench.run()
    l3 = bench.report()["methods"][L3]
    assert (l3["detection_rate"], l3["false_negatives"], l3["precision"]) == (0, 2, None)
    assert l3["classification_accuracy"] == pytest.approx(1 / 3)


def test_a_stress_test_fails_if_l3_misses_the_damage(root, monkeypatch):
    real = engine.run_verify

    def always_healthy(box, *args, **kwargs):
        result = real(box, *args, **kwargs)
        for finding in result.findings:
            finding["status"] = "VERIFIED"
        return result

    monkeypatch.setattr(engine, "run_verify", always_healthy)
    stress = StressTest(root)
    stress.prepare(custom(DatasetSpec("single", size=MIB)))
    stress.run()
    assert stress.runs[0]["state"] == "FAILED" and stress.runs[0]["observed"] == ["VERIFIED"]


def test_a_cancel_between_two_steps_is_not_lost(root, monkeypatch):
    stress = StressTest(root)
    real = job_module.Experiment.create_backup

    def then_cancel(exp):
        real(exp)
        assert stress.cancel() is True  # no step is running at this moment

    monkeypatch.setattr(job_module.Experiment, "create_backup", then_cancel)
    stress.prepare(custom(DatasetSpec("single", size=MIB)))
    stress.run()
    assert stress.runs[0]["state"] == "CANCELLED" and "verify" not in stress.runs[0]["steps"]


def test_a_broken_trial_is_reported_and_left_out(root, monkeypatch):
    real, calls = engine.run_backup, []

    def broken_once(*args):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("secret detail")
        return real(*args)

    monkeypatch.setattr(engine, "run_backup", broken_once)
    bench = Benchmark(root)
    bench.prepare(Plan(3))
    bench.run()
    report = bench.report()
    assert report["failed_trials"] == [{"trial": 2, "fault": "bit_flip", "error": "RuntimeError"}]
    assert report["finished_trials"] == 2 and not report["complete"] and not report["running"]
    assert report["methods"][L3]["trials"] == 2


def _cancel_when(job, ready):
    thread = threading.Thread(target=job.run)
    thread.start()
    while not ready():
        time.sleep(0.01)
    assert job.cancel() is True
    thread.join(20)
    assert not thread.is_alive() and job.cancel() is False


def test_benchmark_can_be_cancelled_and_keeps_what_it_has(root):
    bench = Benchmark(root)
    bench.prepare(Plan(100))
    _cancel_when(bench, lambda: bench.report()["finished_trials"] >= 1)
    report = bench.report()
    assert report["cancelled"] and not report["complete"] and not report["running"]
    assert 1 <= report["finished_trials"] < 10


# Stress tests


def test_workloads_are_the_ones_asked_for():
    sizes = {w.id: (w.files, w.dataset.total_size) for w in WORKLOADS}
    assert sizes["files-100"] == (100, 100 * MIB) and sizes["files-1000"] == (1000, 1000 * MIB)
    assert sizes["one-4gib"] == (1, 4096 * MIB) and sizes["small-10000"][0] == 10_000
    assert sizes["chunks-10000"][0] == 10_000 and sizes["mixed"][0] == 140


def test_stress_run_is_measured(root):
    stress = StressTest(root)
    stress.prepare(custom(DatasetSpec("many", size=300 * KIB, count=20)))
    assert stress.live()["name"] == "Custom: 20 files of 300 KiB"
    stress.run()
    (run,) = stress.runs
    assert run["state"] == "PASSED" and run["observed"] == ["CORRUPTED"] and run["located"]
    assert run["files"] == 20 and run["chunks"] >= 20
    assert set(run["steps"]) == {"generate", "backup", "clean_control", "verify"}
    assert run["steps"]["verify"]["bytes"] == 2 * run["bytes"]
    assert stress.live() is None


def test_stress_test_needs_space_and_content(root, monkeypatch):
    stress = StressTest(root)
    with pytest.raises(LabError, match="content"):
        custom(DatasetSpec("single", size=0))

    def full(*_args):
        raise LabError("not enough disk space")

    monkeypatch.setattr(stress_module, "require_space", full)
    with pytest.raises(LabError, match="disk space"):
        stress.prepare(WORKLOADS[0])
    assert not stress.running and stress.live() is None
    monkeypatch.setattr(benchmark_module, "require_space", full)
    bench = Benchmark(root)
    with pytest.raises(LabError, match="disk space"):
        bench.prepare(Plan())
    assert not bench.running and bench.report() is None


def test_stress_test_can_be_cancelled(root):
    stress = StressTest(root)
    stress.prepare(custom(DatasetSpec("single", size=1024 * MIB)))
    _cancel_when(stress, lambda: stress._experiment and stress._experiment.progress
                 and stress._experiment.progress.done_bytes > 0)
    assert stress.runs[0]["state"] == "CANCELLED" and stress.runs[0]["observed"] == []


def test_unexpected_problem_is_shown_as_an_error(root, monkeypatch):
    monkeypatch.setattr(job_module.Experiment, "create_backup", lambda self: 1 / 0)
    stress = StressTest(root)
    stress.prepare(custom(DatasetSpec("single", size=1)))
    stress.run()
    assert stress.runs[0]["state"] == "ERROR" and "ZeroDivisionError" in stress.runs[0]["problem"]


@pytest.mark.skipif(os.environ.get("LAB_HEAVY_TESTS") != "1",
                    reason="writes up to 13 GB; set LAB_HEAVY_TESTS=1 to run it")
@pytest.mark.parametrize("workload", WORKLOADS, ids=lambda w: w.id)
def test_heavy_workload(root, workload):
    stress = StressTest(root)
    stress.prepare(workload)
    stress.run()
    run = stress.runs[0]
    print(json.dumps(run))
    assert run["state"] == "PASSED" and run["located"], run["problem"]
    assert run["steps"]["verify"]["peak_memory"] < 300 * MIB
    assert run["chunks"] >= 10_000 or "10000" not in workload.id
