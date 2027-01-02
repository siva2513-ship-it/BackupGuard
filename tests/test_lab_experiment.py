"""An experiment makes a real backup in its sandbox and keeps its states in order."""

import hashlib
import io
import json
import os
import threading
import time
from pathlib import Path

import pytest

from backupguard.lab import experiment as experiment_module
from backupguard.lab import verification_adapter as engine
from backupguard.lab.dataset_generator import MIB, Cancelled, DatasetSpec
from backupguard.lab.experiment import Experiment, InvalidAction, State
from backupguard.lab.sandbox import LabError
from backupguard.hashing import FASTCDC
from backupguard.manifest import ManifestError

SMALL = DatasetSpec("many", size=1000, count=3)


@pytest.fixture
def exp(tmp_path):
    exp = Experiment(tmp_path / "lab")
    yield exp
    if exp.box:
        exp.box.lock.release()


def _hashes(folder):
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in folder.rglob("*") if p.is_file()
    }


def test_backup_is_real_and_the_clean_control_passes(exp):
    exp.generate(DatasetSpec("single", size=6 * MIB))
    source = _hashes(exp.box.folder("source"))
    summary = exp.create_backup()
    assert exp.state == State.BACKUP_READY and exp.allowed_actions() == {
        "inject", "timestamps", "verify", "reset"}
    assert summary["files"] == 1 and summary["bytes"] == 6 * MIB and summary["chunks"] >= 2
    assert summary["manifest_version"] == 1 and summary["chunking_algorithms"] == [FASTCDC]
    assert summary["sha256"] == source == _hashes(exp.box.folder("source"))
    stored = exp.box.folder("store") / "backups/lab/data/v000001"
    assert _hashes(stored) == source
    assert summary["control_bytes_read"] == 6 * MIB
    assert set(exp.metrics) == {"generate", "backup", "clean_control"}
    assert any("1 VERIFIED" in e.message for e in exp.events)


def test_edge_files_pass_the_clean_control(exp):
    exp.generate(DatasetSpec("edge"))
    assert exp.create_backup()["files"] == len(DatasetSpec("edge").files())


def test_uploaded_copy_can_be_backed_up(exp):
    exp.upload("notes.TXT", io.BytesIO(b"hello"))
    assert list(exp.create_backup()["sha256"]) == ["upload-0001.txt"]


def test_the_project_and_its_secrets_stay_out(exp, monkeypatch, tmp_path):
    """The commands use the sandbox's own key and state, and no AWS keys."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "real-id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real-secret")
    monkeypatch.setenv("HMAC_KEY_B64", "real-signing-key")
    monkeypatch.chdir(tmp_path)
    exp.generate(SMALL)
    env = engine._environment(exp.box)
    assert not {"real-id", "real-secret", "real-signing-key"} & set(env.values())
    assert env["HMAC_KEY_B64"] == exp.box.key_b64
    assert not Path(env["AWS_SHARED_CREDENTIALS_FILE"]).exists()
    exp.create_backup()
    assert not (tmp_path / "state").exists()
    for path in exp.box.path.rglob("*"):
        if path.is_file() and path.suffix != ".lock":
            assert exp.box.key_b64.encode() not in path.read_bytes()


def test_manifest_changed_afterwards_is_not_called_authentic(exp):
    exp.generate(SMALL)
    exp.create_backup()
    path = exp.box.folder("state") / "manifests/lab/v000001.json"
    path.write_bytes(path.read_bytes().replace(b'"size":1000', b'"size":1001', 1))
    with pytest.raises(ManifestError):
        engine.read_manifest(exp.box)


def test_damage_found_by_the_clean_control_stops_the_experiment(exp, monkeypatch):
    real = engine.run_backup

    def damage_after_backup(box, *args):
        result = real(box, *args)
        victim = next((box.folder("store") / "backups/lab/data").rglob("*.bin"))
        st = victim.stat()
        victim.write_bytes(b"\0" * st.st_size)
        os.utime(victim, ns=(st.st_atime_ns, st.st_mtime_ns))
        return result

    monkeypatch.setattr(engine, "run_backup", damage_after_backup)
    exp.generate(SMALL)
    with pytest.raises(LabError, match="clean control failed"):
        exp.create_backup()
    assert exp.state == State.FAILED and exp.backup_summary is None
    assert any("CORRUPTED" in e.message for e in exp.events)


def test_failed_backup_command_is_reported(exp):
    exp.generate(SMALL)
    (exp.box.folder("state") / "datasets").write_text("in the way")
    with pytest.raises(LabError, match="the backup ended with exit code"):
        exp.create_backup()
    assert exp.state == State.FAILED and "exit code" in exp.error


def test_steps_out_of_order_are_refused(exp):
    with pytest.raises(InvalidAction):
        exp.create_backup()
    assert exp.state == State.IDLE and exp.allowed_actions() == {"generate"}
    exp.generate(SMALL)
    with pytest.raises(InvalidAction):
        exp.generate(SMALL)
    assert exp.state == State.DATASET_READY and exp.allowed_actions() == {"backup", "reset"}


def test_too_little_disk_space_changes_nothing(exp, monkeypatch):
    def refuse(needed, root):
        raise LabError("not enough disk space")

    monkeypatch.setattr(experiment_module, "require_space", refuse)
    with pytest.raises(LabError):
        exp.generate(SMALL)
    assert exp.state == State.IDLE and exp.box is None


def _in_thread(call):
    errors = []

    def run():
        try:
            call()
        except LabError as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def _wait(condition):
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_cancel_generation_then_reset(exp):
    started, go_on = threading.Event(), threading.Event()

    def progress(done, total):
        started.set()
        go_on.wait(20)

    thread, errors = _in_thread(lambda: exp.generate(DatasetSpec("single", size=5 * MIB), progress))
    assert started.wait(20)
    assert exp.allowed_actions() == {"cancel"}
    with pytest.raises(InvalidAction):  # nothing else may run meanwhile
        exp.generate(SMALL)
    with pytest.raises(InvalidAction):
        exp.reset()
    assert exp.cancel()
    go_on.set()
    thread.join(20)
    assert exp.state == State.CANCELLED and isinstance(errors[0], Cancelled)
    folder = exp.box.path
    exp.reset()
    assert exp.state == State.IDLE and not folder.exists() and not exp.cancel()


def test_cancel_kills_the_running_command(exp, monkeypatch):
    processes = []
    real = engine.subprocess.Popen

    def slow(command, **kwargs):
        processes.append(real([command[0], "-c", "import time; time.sleep(60)"], **kwargs))
        return processes[-1]

    exp.generate(SMALL)
    monkeypatch.setattr(engine.subprocess, "Popen", slow)
    thread, errors = _in_thread(exp.create_backup)
    _wait(lambda: processes)
    assert exp.cancel()
    thread.join(20)
    assert exp.state == State.CANCELLED and isinstance(errors[0], Cancelled)
    assert processes[0].poll() is not None
    exp.reset()
    assert exp.box is None


def test_records_are_written_and_kept_from_the_verifier(exp):
    exp.generate(SMALL)
    exp.create_backup()
    records = exp.box.folder("records")
    config = json.loads((records / "config.json").read_text())
    assert config["experiment_id"] == exp.box.experiment_id and config["dataset"]["seed"] == 42
    assert "synthetic" in config["content"]
    assert json.loads((records / "metrics.json").read_text()) == {
        "seconds": exp.metrics, "usage": exp.usage}
    lines = (records / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["message"] for line in lines] == [e.message for e in exp.events]
    assert not any(str(records) in value for value in engine._environment(exp.box).values())


def test_experiments_start_again_after_a_reset(exp):
    exp.generate(SMALL)
    first = exp.box.experiment_id
    exp.reset()
    exp.generate(SMALL)
    assert exp.box.experiment_id != first and len(exp.events) == 1
