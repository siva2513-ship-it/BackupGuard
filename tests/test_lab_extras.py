"""The mocked S3, the scaling measurements, and the steps the page added."""

import csv
import io
import os

import pytest

from backupguard.lab import scaling as scaling_module
from backupguard.lab.benchmark import Benchmark, Plan, as_csv
from backupguard.lab.dataset_generator import KIB, MIB, DatasetSpec
from backupguard.lab.experiment import Experiment, InvalidAction, State
from backupguard.lab.fault_injector import FaultSpec
from backupguard.lab.mock_s3 import start
from backupguard.lab.sandbox import LabError
from backupguard.lab.scaling import KINDS, REPEATS, Scaling, Sweep


@pytest.fixture
def root(tmp_path):
    return tmp_path / "lab"


@pytest.fixture
def no_real_aws(monkeypatch, tmp_path):
    """If the mock leaked, requests would go to a closed port with these settings."""
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "real-key-id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real-secret")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))


# The steps of a presentation


def test_damage_may_follow_a_healthy_check_but_only_once(root):
    exp = Experiment(root)
    exp.generate(DatasetSpec("single", size=3 * MIB))
    exp.create_backup()
    exp.verify()
    assert exp.healthy_check["healthy"] and exp.result["healthy"]
    assert "inject" in exp.allowed_actions()
    exp.inject_fault(FaultSpec("bit_flip", 30))
    assert exp.result is None and exp.checks == {}  # they were about the healthy backup
    assert exp.healthy_check["healthy"]

    checks = exp.check_timestamps()["local"]
    assert [c["verdict"] for c in checks] == ["no problem found"] * 2
    assert exp.state == State.FAULT_INJECTED and exp.result is None
    result = exp.verify()
    assert result["score"]["correct"] and result["score"]["observed"] == ["CORRUPTED"]
    assert "inject" not in exp.allowed_actions()
    with pytest.raises(InvalidAction):
        exp.inject_fault(FaultSpec("bit_flip", 30))
    assert exp.check_timestamps() and exp.state == State.COMPLETED and exp.result is result
    exp.reset()
    assert exp.timestamps is None and exp.healthy_check is None


def test_timestamp_check_needs_a_backup(root):
    exp = Experiment(root)
    with pytest.raises(InvalidAction):
        exp.check_timestamps()


# Mocked S3


def test_mocked_s3_never_uses_the_real_settings(root, no_real_aws):
    mock = start()
    try:
        assert mock.location == "s3://backupguard-mock"
        assert "real-key-id" not in str(mock.environment())
        exp = Experiment(root, mock)
        exp.generate(DatasetSpec("single", size=2 * MIB))
        exp.create_backup("s3")
        assert exp.verify()["healthy"] and mock.usage()["uploaded"] >= 2 * MIB
        assert os.environ["AWS_ENDPOINT_URL"] == "http://127.0.0.1:9"  # untouched
        exp.reset()
    finally:
        mock.close()


def test_benchmark_with_mocked_s3(root, no_real_aws):
    bench = Benchmark(root)
    bench.prepare(Plan(6, storage="mock"))
    bench.run()
    report = bench.export()
    assert report["complete"] and not report["failed_trials"], report["failed_trials"]
    assert [t["fault"] for t in report["trials"]] == [
        None, "bit_flip", "zero_fill", None, "truncate", "overwrite"]
    assert report["methods"]["l3"]["classification_accuracy"] == 1
    # The damaged variants are new objects, so L3 names them CONTENT_MISMATCH.
    assert [t["expected"] for t in report["trials"][4:]] == ["CONTENT_MISMATCH"] * 2
    costs = report["costs"]
    assert costs["uploaded"] >= costs["source_bytes"] and costs["downloaded"] >= costs["source_bytes"]
    assert 0 < costs["manifest_share"] < 0.1 and costs["cpu_percent"] > 0
    row = list(csv.DictReader(io.StringIO(as_csv(report))))[2]
    assert row["storage"] == "mock" and int(row["downloaded_bytes"]) > 0


def test_real_s3_needs_the_users_cloud(root):
    with pytest.raises(LabError, match="not available"):
        Benchmark(root).prepare(Plan(3, storage="s3"))
    with pytest.raises(LabError, match="not available"):
        Scaling(root).prepare(Sweep("size", "s3"))
    plan = Plan(3, storage="s3")
    assert plan.upload_bytes > 3 * 5 * MIB and Plan(3).upload_bytes == Plan(3, storage="mock").upload_bytes == 0


@pytest.mark.parametrize("bad", [("size", "ftp"), ("speed", "local"), ("storage", "local"), ("chunks", "s3")])
def test_impossible_measurements_are_refused(bad):
    with pytest.raises(LabError):
        Sweep(*bad)


# Scaling


@pytest.mark.parametrize("kind, storage, values, places", [
    ("size", "local", (1, 2), ["local", "local"]),
    ("count", "local", (3,), ["local"]),
    ("storage", "mock", (1,), ["local", "mock"]),
])
def test_scaling_measures_real_experiments(root, no_real_aws, monkeypatch, kind, storage, values, places):
    monkeypatch.setitem(KINDS, kind, values)
    monkeypatch.setattr(scaling_module, "REPEATS", 2)
    scaling = Scaling(root)
    scaling.prepare(Sweep(kind, storage))
    scaling.run()
    done = scaling.report()["results"][kind]
    assert done["state"] == "DONE", done["message"]
    assert [p["storage"] for p in done["points"]] == places
    for point in done["points"]:
        assert len(point["runs"]) == 2 and point["verify_seconds"] > 0 and point["backup_seconds"] > 0
        # From S3, the signed manifest is also downloaded and counted.
        extra = point["bytes_read"] - 2 * point["bytes"]
        assert extra == 0 if point["storage"] == "local" else 0 < extra < 10 * KIB
        assert point["verify_memory"] > MIB
        assert (point["network"] > 0) == (point["storage"] != "local")
    rows = list(csv.DictReader(io.StringIO(scaling_module.as_csv(scaling.results))))
    assert len(rows) == 2 * len(places) and not any(root.iterdir())


def test_chunk_sizes_are_measured(root, monkeypatch):
    monkeypatch.setitem(KINDS, "chunks", (64, 1024))
    monkeypatch.setattr(scaling_module, "CHUNK_FILE", 4 * MIB)
    scaling = Scaling(root)
    scaling.prepare(Sweep("chunks"))
    scaling.run()
    small, large = scaling.results["chunks"]["points"]
    assert len(small["runs"]) == REPEATS and small["chunks"] > 4 * large["chunks"]
    assert small["manifest_bytes"] > large["manifest_bytes"]
    assert small["largest_chunk"] <= 256 * KIB < large["largest_chunk"]
