"""Repeated trials that compare L3 with the timestamp checks.

In every trial all methods check the same files with the same damage. Every
third backup is healthy. The seed decides the files, the damage and its place,
so the same settings give the same trials; times differ between runs.
"""

from __future__ import annotations

import csv
import io
import os
import platform
import random
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from .baseline import TIMESTAMP, TIMESTAMP_AND_SIZE
from .dataset_generator import DEFAULT_SEED, MIB, Cancelled, DatasetSpec, space_needed
from .experiment import Experiment
from .cloud_store import READ_FAULT, STORED_FAULT
from .fault_injector import FAULTS, IN_CLOUD, FaultSpec
from .job import MOCK, Job, log
from .metrics import by_fault, confusion, summarise
from .sandbox import LabError, require_space
from .scoring import VERIFIED, baseline_outcome
from .verification_adapter import LOCAL, S3

L3 = "l3"
METHODS = (TIMESTAMP, TIMESTAMP_AND_SIZE, L3)
MAX_TRIALS = 100

# Fault classes of ARCHITECTURE.md section 17.2. F11 needs the restore command.
CLASSES = {
    "bit_flip": "F1", "zero_fill": "F2", "truncate": "F3", "missing": "F4", "stale": "F5",
    "overwrite": "F6", "unprotected": "F7", "source_modified": "F8", "manifest_tamper": "F9",
    "manifest_rollback": "F10",
}
MIXES = {
    "all": tuple(CLASSES),
    "silent": ("bit_flip", "zero_fill", "first_byte", "last_byte", "random_bits", "whole_chunk"),
}
DATASETS = {
    "mixed": DatasetSpec("mixed", count=6),
    "large": DatasetSpec("single", size=100 * MIB),
}


@dataclass(frozen=True)
class Plan:
    trials: int = 30
    mix: str = "all"
    dataset: str = "mixed"
    seed: int = DEFAULT_SEED
    storage: str = LOCAL  # or MOCK, or S3 (the user's real bucket)

    def __post_init__(self) -> None:
        if type(self.trials) is not int or not 1 <= self.trials <= MAX_TRIALS:
            raise LabError(f"trials must be 1 to {MAX_TRIALS}")
        if self.mix not in MIXES:
            raise LabError(f"unknown mix of damage: {self.mix!r}")
        if self.dataset not in DATASETS:
            raise LabError(f"unknown dataset: {self.dataset!r}")
        if self.storage not in (LOCAL, MOCK, S3):
            raise LabError(f"unknown storage: {self.storage!r}")
        if type(self.seed) is not int or not 0 <= self.seed < 2**53:
            raise LabError("seed must be 0 or a positive number")

    def trial(self, number: int) -> tuple[DatasetSpec, FaultSpec | None]:
        """Return the files and the damage of trial ``number``, counted from 0."""
        seed = self.seed + number
        base = DATASETS[self.dataset]
        dataset = DatasetSpec(base.kind, base.size, base.count, seed)
        if number % 3 == 0:
            return dataset, None
        kinds = self.kinds
        kind = kinds[(number - number // 3 - 1) % len(kinds)]
        position = random.Random(f"{seed}:position").uniform(0, 100)
        if self.storage == LOCAL:
            return dataset, FaultSpec(kind, position=position, quantity=1, seed=seed)
        method = READ_FAULT if kind in IN_CLOUD[READ_FAULT] else STORED_FAULT
        return dataset, FaultSpec(kind, position=position, quantity=1, seed=seed, replica=S3,
                                  method=method)

    @property
    def kinds(self) -> tuple[str, ...]:
        """The damage of this mix that is possible with this storage."""
        kinds = MIXES[self.mix]
        if self.storage == LOCAL:
            return kinds
        return tuple(k for k in kinds if k in IN_CLOUD[READ_FAULT] | IN_CLOUD[STORED_FAULT])

    @property
    def upload_bytes(self) -> int:
        """What would be sent to real S3, with room for one variant in each damaged trial."""
        if self.storage != S3:
            return 0
        sizes = [size for _, size in DATASETS[self.dataset].files()]
        damaged = sum(n % 3 != 0 for n in range(self.trials))
        return self.trials * sum(sizes) + damaged * max(sizes)


class Benchmark(Job):
    """Runs a plan and keeps its trials in memory."""

    def __init__(self, root: Path | None = None, cloud: Any = None) -> None:
        super().__init__(root, cloud)
        self._plan: Plan | None = None
        self._trials: list[dict[str, Any]] = []
        self._errors: list[dict[str, Any]] = []
        self._info: dict[str, Any] = {}
        self._cancelled = False

    def prepare(self, plan: Plan) -> None:
        require_space(space_needed(DATASETS[plan.dataset].files()), self._root)
        self._check_storage(plan.storage, plan.upload_bytes)
        info = {"started": _now(), "finished": None, "environment": environment()}
        with self._lock:
            self._plan, self._info = plan, info
            self._trials, self._errors, self._cancelled = [], [], False
            self._begin()

    def run(self) -> None:
        plan = self._plan
        try:
            with self._storage(plan.storage) as cloud:
                self._run_trials(plan, cloud)
        except LabError as exc:  # the mocked S3 could not start
            with self._lock:
                self._errors.append({"trial": 1, "fault": None, "error": str(exc)})
        finally:
            self._info = {**self._info, "finished": _now()}
            self._end()

    def _run_trials(self, plan: Plan, cloud: Any) -> None:
        for number in range(plan.trials):
            try:
                trial = self._run_trial(plan, number, cloud)
            except Cancelled:
                self._cancelled = True
                break
            except Exception as exc:
                if not isinstance(exc, (LabError, OSError)):
                    log.exception("benchmark trial %s failed", number + 1)
                _, fault = plan.trial(number)
                error = {"trial": number + 1, "fault": fault and fault.fault,
                         "error": type(exc).__name__}
                with self._lock:
                    self._errors.append(error)
            else:
                with self._lock:
                    self._trials.append(trial)

    def report(self) -> dict[str, Any] | None:
        """Return the figures of the trials finished so far."""
        with self._lock:
            if self._plan is None:
                return None
            plan, trials, errors, info = self._plan, list(self._trials), list(self._errors), self._info
            running, cancelled = self._active, self._cancelled
        return {
            "plan": asdict(plan),
            "running": running,
            "cancelled": cancelled,
            "complete": not running and len(trials) == plan.trials,
            "finished_trials": len(trials),
            "failed_trials": errors,  # broke before they had a result: in no figure
            **info,
            "methods": {m: summarise(trials, m) for m in METHODS},
            "by_fault": by_fault(trials, METHODS),
            "confusion": confusion(trials),
            "costs": costs(trials),
            "not_implemented": ["L1", "L2"],
        }

    def export(self) -> dict[str, Any] | None:
        """Return the report with every trial."""
        report = self.report()
        with self._lock:
            return report and {**report, "trials": list(self._trials)}

    def _run_trial(self, plan: Plan, number: int, cloud: Any = None) -> dict[str, Any]:
        dataset, fault = plan.trial(number)
        with self._sandboxed(cloud) as exp:
            self._perform(exp, dataset, fault, S3 if cloud else LOCAL)
            return _record(number, exp)


def _record(number: int, exp: Experiment) -> dict[str, Any]:
    result, fault = exp.result, exp.fault
    methods = {
        b["method"]: {
            "outcome": baseline_outcome(b["verdict"], fault),
            "reported": [b["verdict"]],
            "exact": None,  # these checks do not name what is wrong
            "seconds": b["seconds"],
            "bytes_read": b["bytes_read"],
            "peak_memory": None,  # they run inside the server: not measured
        }
        for b in result["baselines"]
    }
    steps = {name.removesuffix("_s3"): used for name, used in exp.usage.items()}
    score, usage = result["score"], steps["verify"]
    for b in methods.values():
        b["cpu_percent"], b["downloaded"] = None, 0
    methods[L3] = {
        "outcome": score["outcome"],
        "reported": score["observed"],
        "exact": score["correct"],
        "seconds": usage["seconds"],
        "bytes_read": usage["bytes"],
        "peak_memory": usage["peak_memory"],
        "cpu_percent": usage["cpu_percent"],
        "downloaded": usage["cloud"]["downloaded"],
    }
    summary = exp.backup_summary
    kind = fault["fault"] if fault else None
    return {
        "trial": number + 1,
        "seed": exp.dataset["seed"],
        "fault": kind,
        "class": CLASSES.get(kind),
        "description": FAULTS[kind] if kind else "Healthy",
        "file": fault["file"] if fault else None,
        "position": fault["position"] if fault else None,
        "expected": score["expected"] if kind else VERIFIED,
        "source_bytes": summary["bytes"], "manifest_bytes": summary["manifest_bytes"],
        "uploaded": sum(u["cloud"]["uploaded"] for u in steps.values()),
        "backup_seconds": steps["backup"]["seconds"],
        "methods": methods,
    }


def costs(trials: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the averages of what a trial needs besides time and memory."""
    if not trials:
        return None
    source = sum(t["source_bytes"] for t in trials)
    cpu = [t["methods"][L3]["cpu_percent"] for t in trials
           if t["methods"][L3]["cpu_percent"] is not None]
    return {
        "source_bytes": source / len(trials),
        # A backup stores every file once, unchanged, and the signed manifest.
        "manifest_bytes": sum(t["manifest_bytes"] for t in trials) / len(trials),
        "manifest_share": sum(t["manifest_bytes"] for t in trials) / source if source else None,
        "uploaded": sum(t["uploaded"] for t in trials) / len(trials),
        "downloaded": sum(t["methods"][L3]["downloaded"] for t in trials) / len(trials),
        "cpu_percent": sum(cpu) / len(cpu) if cpu else None,
        "backup_seconds": sum(t["backup_seconds"] for t in trials) / len(trials),
    }


def as_csv(report: dict[str, Any]) -> str:
    """One row for each trial and method, with what is needed to repeat it."""
    env = report["environment"]
    out = io.StringIO()
    rows = csv.writer(out, lineterminator="\r\n")
    rows.writerow([
        "trial", "seed", "fault_class", "fault", "file", "position_percent", "expected_status",
        "method", "reported", "outcome", "exact_status", "seconds", "bytes_read",
        "peak_memory_bytes", "benchmark_seed", "damage_mix", "dataset", "planned_trials",
        "git_commit", "uncommitted_changes", "python", "system",
        "storage", "cpu_percent", "downloaded_bytes", "manifest_bytes",
    ])
    plan = report["plan"]
    for t in report["trials"]:
        for method in METHODS:
            m = t["methods"][method]
            rows.writerow([
                t["trial"], t["seed"], t["class"], t["fault"], t["file"], t["position"], t["expected"],
                method, " + ".join(m["reported"]), m["outcome"], m["exact"], m["seconds"],
                m["bytes_read"], m["peak_memory"], plan["seed"], plan["mix"], plan["dataset"],
                plan["trials"], env["git_commit"], env["uncommitted_changes"], env["python"],
                env["system"], plan["storage"], m["cpu_percent"], m["downloaded"],
                t["manifest_bytes"],
            ])
    return out.getvalue()


def environment() -> dict[str, Any]:
    """Describe the software and hardware, without names of the computer or its user."""
    packages = {}
    for name in ("fastcdc", "filelock", "psutil"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    changes = _git("status", "--porcelain", "--untracked-files=no", "--", "backupguard")
    return {
        "git_commit": _git("rev-parse", "HEAD"),
        "uncommitted_changes": None if changes is None else bool(changes),
        "python": platform.python_version(),
        "system": platform.platform(),
        "processors": os.cpu_count(),
        "packages": packages,
    }


def _git(*arguments: str) -> str | None:
    """Ask git about this program; None if it is not a git checkout."""
    try:
        done = subprocess.run(
            ["git", *arguments], cwd=Path(__file__).resolve().parents[2], capture_output=True,
            encoding="utf-8", timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
