"""Progress is counted by the process that does the work, never made up."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from backupguard.lab import progress as progress_module
from backupguard.lab import verification_adapter as engine
from backupguard.lab.dataset_generator import KIB, MIB, DatasetSpec
from backupguard.lab.experiment import Experiment
from backupguard.lab.fault_injector import FaultSpec
from backupguard.lab.progress import StepProgress

BIG = "part-00/synthetic-00005.bin"


@pytest.fixture
def exp(tmp_path):
    exp = Experiment(tmp_path / "lab")
    yield exp
    if exp.box:
        exp.box.lock.release()


def _mixed(exp):
    exp.generate(DatasetSpec("mixed", count=6))
    exp.create_backup()
    return sum(size for _, size in DatasetSpec("mixed", count=6).files())


def test_every_byte_l3_reads_is_counted(exp):
    size = _mixed(exp)
    result = exp.verify()
    done = exp.progress
    assert done.step == "verify" and done.done_bytes == 2 * size == done.total_bytes
    assert sum(done.offsets.values()) == result["l3"]["bytes_read"] == size
    assert done.done_files == 6 and done.snapshot()["running"] is False


@pytest.mark.parametrize("fault", ["bit_flip", "missing", "truncate", "stale", "permission_denied"])
def test_live_findings_are_l3s_own(exp, fault):
    _mixed(exp)
    exp.inject_fault(FaultSpec(fault, file=BIG))
    final = [f for f in exp.verify()["l3"]["findings"] if f["key"] and f["status"] != "ORPHANED"]
    names = ("file", "key", "status", "chunk_id", "observed_version_id")
    assert exp.progress.findings == {f["file"]: {n: f[n] for n in names} for f in final}


def test_watching_changes_nothing(exp, tmp_path):
    """The plain command and the watched one write the same audit."""
    _mixed(exp)
    exp.inject_fault(FaultSpec("random_bits", quantity=9, file=BIG))
    audits = []
    for module in ("backupguard", "backupguard.lab.worker"):
        folder = exp.box.folder("state") / "audits/lab"
        before = set(folder.iterdir())
        subprocess.run([sys.executable, "-m", module, "verify", "lab", "--level", "L3", "--strict"],
                       cwd=exp.box.path, env=engine._environment(exp.box), capture_output=True)
        (new,) = set(folder.iterdir()) - before
        audit = json.loads(new.read_text())
        audits.append({k: v for k, v in audit.items() if k not in ("started", "finished")})
    assert audits[0] == audits[1] and audits[0]["exit_code"] == 1


def test_progress_lines_stay_out_of_the_log(exp):
    _mixed(exp)
    assert not any("lab-progress" in e.message for e in exp.events)


def test_progress_is_seen_while_l3_is_running(exp):
    exp.generate(DatasetSpec("single", size=300 * MIB))
    exp.create_backup()
    seen = []
    thread = threading.Thread(target=exp.verify)
    thread.start()
    while thread.is_alive():
        if exp.progress.step == "verify":
            seen.append(exp.progress.snapshot())
        time.sleep(0.02)
    values = [s["done_bytes"] for s in seen]
    assert values == sorted(values)
    assert len({v for v in values if 0 < v < 600 * MIB}) >= 3
    assert any(s["memory"] for s in seen) and any(s["cpu_percent"] for s in seen)


def test_usage_is_measured_for_every_step(exp):
    _mixed(exp)
    exp.verify()
    assert set(exp.usage) == {"generate", "backup", "clean_control", "verify"} == set(exp.metrics)
    for step in ("backup", "clean_control", "verify"):
        usage = exp.usage[step]
        assert 10 * MIB < usage["peak_memory"] < 1024 * MIB, step
        assert 0 < usage["cpu_percent"] < 100 * os.cpu_count(), step
        assert usage["bytes"] > 0 and usage["bytes_per_second"] > 0
    assert exp.usage["generate"]["peak_memory"] is None  # runs in the server itself


def test_only_the_given_process_is_measured():
    """Not the server, nor another visitor's command."""
    watch = StepProgress("test", 0, 0)
    ballast = bytearray(b"1") * (300 * MIB)
    process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        time.sleep(0.3)
        watch.sample(process.pid)
    finally:
        process.communicate(b"\n")
    assert len(ballast) and 0 < watch.summary()["peak_memory"] < 100 * MIB


def test_memory_of_the_real_process_is_measured():
    """A process that uses 200 MiB must show up as such."""
    watch = StepProgress("test", 0, 0)
    code = "x = bytearray(200 * 2**20); x[::4096] = b'1' * len(x[::4096]); input()"
    process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 15
        while (watch.summary()["peak_memory"] or 0) < 200 * MIB:
            assert time.monotonic() < deadline
            time.sleep(0.05)
            watch.sample(process.pid)
    finally:
        process.communicate(b"\n")
    assert watch.summary()["peak_memory"] < 300 * MIB
    watch.sample(process.pid)  # ended: no error


# The arithmetic, with a clock that is set by hand


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(progress_module.time, "perf_counter", lambda: now[0])
    return now


def test_speed_and_remaining_time(clock):
    watch = StepProgress("verify", 1000, 1)
    clock[0] += 5  # starting up: not part of the reading speed
    watch.set_bytes(1)
    clock[0] += 0.5
    watch.set_bytes(400)
    early = watch.snapshot()
    assert early["remaining"] is None and early["elapsed"] == 5.5  # too early to tell
    clock[0] += 1.5
    now = watch.snapshot()
    assert now["bytes_per_second"] == 200 and now["remaining"] == 3
    watch.end()
    clock[0] += 60
    ended = watch.snapshot()
    assert ended["elapsed"] == 7 and ended["remaining"] is None and not ended["running"]


def test_nothing_known_is_not_zero(clock):
    shown = StepProgress("backup", 0, 0).snapshot()
    for name in ("bytes_per_second", "remaining", "cpu_percent", "memory", "peak_memory"):
        assert shown[name] is None


def test_repeated_reads_do_not_pass_the_total(clock):
    watch = StepProgress("verify", 1000, 1)
    watch.set_bytes(1500)
    assert watch.snapshot()["done_bytes"] == 1000


def test_small_backup_reports_its_files(exp):
    exp.generate(DatasetSpec("many", size=KIB, count=25))
    exp.create_backup()
    assert exp.usage["backup"]["bytes"] == 25 * KIB and exp.progress.done_files == 25
