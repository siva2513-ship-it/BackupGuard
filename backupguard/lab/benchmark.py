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
from .fault_injector import FAULTS, FaultSpec
from .job import Job, log
from .metrics import by_fault, confusion, summarise
from .sandbox import LabError, require_space
from .scoring import EXPECTED, VERIFIED, baseline_outcome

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

    def __post_init__(self) -> None:
        if type(self.trials) is not int or not 1 <= self.trials <= MAX_TRIALS:
            raise LabError(f"trials must be 1 to {MAX_TRIALS}")
        if self.mix not in MIXES:
            raise LabError(f"unknown mix of damage: {self.mix!r}")
        if self.dataset not in DATASETS:
            raise LabError(f"unknown dataset: {self.dataset!r}")
        if type(self.seed) is not int or not 0 <= self.seed < 2**53:
            raise LabError("seed must be 0 or a positive number")

    def trial(self, number: int) -> tuple[DatasetSpec, FaultSpec | None]:
        """Return the files and the damage of trial ``number``, counted from 0."""
        seed = self.seed + number
        base = DATASETS[self.dataset]
        dataset = DatasetSpec(base.kind, base.size, base.count, seed)
        if number % 3 == 0:
            return dataset, None
        kinds = MIXES[self.mix]
        kind = kinds[(number - number // 3 - 1) % len(kinds)]
        position = random.Random(f"{seed}:position").uniform(0, 100)
        return dataset, FaultSpec(kind, position=position, quantity=1, seed=seed)


class Benchmark(Job):
    """Runs a plan and keeps its trials in memory."""

    def __init__(self, root: Path | None = None) -> None:
        super().__init__(root)
        self._plan: Plan | None = None
        self._trials: list[dict[str, Any]] = []
        self._errors: list[dict[str, Any]] = []
        self._info: dict[str, Any] = {}
        self._cancelled = False

    def prepare(self, plan: Plan) -> None:
        require_space(space_needed(DATASETS[plan.dataset].files()), self._root)
        info = {"started": _now(), "finished": None, "environment": environment()}
        with self._lock:
            self._plan, self._info = plan, info
            self._trials, self._errors, self._cancelled = [], [], False
            self._begin()

    def run(self) -> None:
        plan = self._plan
        try:
            for number in range(plan.trials):
                try:
                    trial = self._run_trial(plan, number)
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
        finally:
            self._info = {**self._info, "finished": _now()}
            self._end()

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
            "not_implemented": ["L1", "L2"],
        }

    def export(self) -> dict[str, Any] | None:
        """Return the report with every trial."""
        report = self.report()
        with self._lock:
            return report and {**report, "trials": list(self._trials)}

    def _run_trial(self, plan: Plan, number: int) -> dict[str, Any]:
        dataset, fault = plan.trial(number)
        with self._sandboxed() as exp:
            self._perform(exp, dataset, fault)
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
    score, usage = result["score"], exp.usage["verify"]
    methods[L3] = {
        "outcome": score["outcome"],
        "reported": score["observed"],
        "exact": score["correct"],
        "seconds": usage["seconds"],
        "bytes_read": usage["bytes"],
        "peak_memory": usage["peak_memory"],
    }
    kind = fault["fault"] if fault else None
    return {
        "trial": number + 1,
        "seed": exp.dataset["seed"],
        "fault": kind,
        "class": CLASSES.get(kind),
        "description": FAULTS[kind] if kind else "Healthy",
        "file": fault["file"] if fault else None,
        "position": fault["position"] if fault else None,
        "expected": EXPECTED[kind] if kind else VERIFIED,
        "methods": methods,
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
                env["system"],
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
