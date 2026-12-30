"""Heavy workloads: a whole experiment each, with its cost measured per step.

Every run flips one bit in one file, so it also shows whether L3 still finds a
single damaged bit in that much data.
"""

from __future__ import annotations

import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .dataset_generator import GIB, KIB, MIB, Cancelled, DatasetSpec, space_needed
from .fault_injector import FaultSpec
from .job import Job, log
from .sandbox import LabError, require_space

PASSED, FAILED, ERROR, CANCELLED = "PASSED", "FAILED", "ERROR", "CANCELLED"
MAX_RUNS_KEPT = 20


@dataclass(frozen=True)
class Workload:
    id: str
    name: str
    dataset: DatasetSpec

    @property
    def files(self) -> int:
        return len(self.dataset.files())

    @property
    def space_needed(self) -> int:
        return space_needed(self.dataset.files())


WORKLOADS = (
    Workload("files-100", "100 files of 1 MiB", DatasetSpec("many", size=MIB, count=100)),
    Workload("files-1000", "1,000 files of 1 MiB", DatasetSpec("many", size=MIB, count=1000)),
    Workload("one-4gib", "One file of 4 GiB", DatasetSpec("single", size=4 * GIB)),
    Workload("small-10000", "10,000 files of 4 KiB", DatasetSpec("many", size=4 * KIB, count=10_000)),
    Workload("mixed", "140 files of mixed sizes, 0 bytes to 10 MiB", DatasetSpec("mixed", count=140)),
    Workload("chunks-10000", "10,000 chunks of 100 KiB", DatasetSpec("many", size=100 * KIB, count=10_000)),
)


def custom(dataset: DatasetSpec) -> Workload:
    if dataset.total_size == 0:
        raise LabError("a stress test needs files with content")
    count, size = len(dataset.files()), dataset.size
    unit = f"{size / MIB:,.4g} MiB" if size >= MIB else f"{size / KIB:,.4g} KiB"
    names = {"single": f"one file of {unit}", "many": f"{count:,} files of {unit}",
             "mixed": f"{count:,} files of mixed sizes", "edge": "difficult names and sizes"}
    return Workload("custom", f"Custom: {names[dataset.kind]}", dataset)


class StressTest(Job):
    """Runs one workload at a time and keeps the results in memory."""

    def __init__(self, root: Path | None = None) -> None:
        super().__init__(root)
        self.runs: list[dict[str, Any]] = []
        self.workload: Workload | None = None

    def prepare(self, workload: Workload) -> None:
        require_space(workload.space_needed, self._root)
        with self._lock:
            self.workload = workload
            self._begin()

    def live(self) -> dict[str, Any] | None:
        """Return what is running now, with the progress of its step."""
        workload, exp = self.workload, self._experiment
        if not self.running or workload is None:
            return None
        progress = exp.progress if exp else None
        return {
            "name": workload.name,
            "state": exp.state.value if exp else "STARTING",
            "progress": progress.snapshot() if progress else None,
        }

    def run(self) -> None:
        workload = self.workload
        dataset = workload.dataset
        state, problem = ERROR, None
        rng = random.Random(f"{dataset.seed}:stress")
        fault = FaultSpec("bit_flip", position=rng.uniform(0, 100), seed=dataset.seed)
        try:
            with self._sandboxed() as exp:
                try:
                    self._perform(exp, dataset, fault)
                    state = PASSED if exp.result["score"]["correct"] else FAILED
                except Cancelled:
                    state, problem = CANCELLED, "cancelled"
                except (LabError, OSError) as exc:
                    problem = str(exc)
                    if exp.box:
                        problem = problem.replace(str(exp.box.path), "<sandbox>")
                except Exception as exc:
                    log.exception("a stress test failed")
                    problem = f"unexpected error: {type(exc).__name__}"
                summary, result = exp.backup_summary, exp.result
                run = {
                    "name": workload.name,
                    "dataset": asdict(dataset),
                    "state": state,
                    "problem": problem,
                    "files": workload.files,
                    "bytes": dataset.total_size,
                    "chunks": summary["chunks"] if summary else None,
                    "steps": dict(exp.usage),
                    "expected": result["score"]["expected"] if result else None,
                    "observed": result["score"]["observed"] if result else [],
                    "located": result["score"]["located"] if result else None,
                }
            with self._lock:
                self.runs = [run, *self.runs][:MAX_RUNS_KEPT]
        finally:
            self._end()
