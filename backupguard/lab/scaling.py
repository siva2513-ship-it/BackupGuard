"""How time and memory grow: one healthy experiment for each size or count.

Each point is measured several times and shows the middle result. ``chunks``
is different: it only cuts and hashes one file with other chunk sizes. The
backup itself always uses BackupGuard's own chunk size.
"""

from __future__ import annotations

import csv
import io
import json
import statistics
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..hashing import fingerprint_file
from .benchmark import MOCK, environment
from .dataset_generator import KIB, MIB, Cancelled, DatasetSpec, space_needed
from .job import Job, log
from .sandbox import LabError, require_space
from .verification_adapter import LOCAL, S3

REPEATS = 3
COUNT_FILE = 64 * KIB
CHUNK_FILE = 64 * MIB
KINDS: dict[str, tuple[int, ...]] = {
    "size": (1, 10, 50, 100, 250),  # MiB
    "count": (10, 100, 500, 1000),  # files of 64 KiB
    "storage": (5, 20, 50),  # MiB, once locally and once in S3
    "chunks": (64, 256, 1024, 4096),  # average KiB
}


@dataclass(frozen=True)
class Sweep:
    kind: str = "size"
    storage: str = LOCAL  # for "storage": which S3 is compared with the local store

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise LabError(f"unknown measurement: {self.kind!r}")
        if self.storage not in (LOCAL, MOCK, S3):
            raise LabError(f"unknown storage: {self.storage!r}")
        if self.kind == "storage" and self.storage == LOCAL:
            raise LabError("choose the mocked or the real S3 to compare with local storage")
        if self.kind == "chunks" and self.storage != LOCAL:
            raise LabError("chunk sizes are measured without a store")

    def points(self) -> list[tuple[int, str, DatasetSpec]]:
        values = KINDS[self.kind]
        if self.kind == "count":
            return [(v, self.storage, DatasetSpec("many", size=COUNT_FILE, count=v)) for v in values]
        if self.kind == "chunks":
            return [(v, LOCAL, DatasetSpec("single", size=CHUNK_FILE)) for v in values]
        places = (LOCAL, self.storage) if self.kind == "storage" else (self.storage,)
        return [(v, place, DatasetSpec("single", size=v * MIB)) for v in values for place in places]

    @property
    def upload_bytes(self) -> int:
        """What all repeats together would send to real S3."""
        return REPEATS * sum(d.total_size for _, place, d in self.points() if place == S3)


class Scaling(Job):
    def __init__(self, root: Path | None = None, cloud: Any = None) -> None:
        super().__init__(root, cloud)
        self.results: dict[str, dict[str, Any]] = {}  # the last run of each kind
        self.current: dict[str, Any] | None = None
        self._sweep: Sweep | None = None

    def prepare(self, sweep: Sweep) -> None:
        largest = max((d for _, _, d in sweep.points()), key=lambda d: d.total_size)
        require_space(space_needed(largest.files()), self._root)
        self._check_storage(sweep.storage, sweep.upload_bytes)
        with self._lock:
            self._sweep = sweep
            self.current = {
                **asdict(sweep), "points": [], "planned": len(sweep.points()), "repeats": REPEATS,
                "state": "RUNNING", "message": None, "started": _now(), "finished": None,
                "environment": environment(),
            }
            self._begin()

    def run(self) -> None:
        sweep, shown = self._sweep, self.current
        state, message = "DONE", None
        try:
            with self._storage(sweep.storage) as cloud:
                for value, place, dataset in sweep.points():
                    measure = self._chunks if sweep.kind == "chunks" else self._experiment_costs
                    runs = measure(value, place, dataset, cloud)
                    shown["points"] = [*shown["points"], {
                        "value": value, "storage": place, "files": len(dataset.files()),
                        "bytes": dataset.total_size, "runs": runs,
                        **{name: _middle([r[name] for r in runs]) for name in runs[0]},
                    }]
        except Cancelled:
            state, message = "CANCELLED", "cancelled"
        except (LabError, OSError) as exc:
            state, message = "FAILED", str(exc)
        except Exception as exc:
            log.exception("a scaling measurement failed")
            state, message = "FAILED", f"unexpected error: {type(exc).__name__}"
        finally:
            shown.update(state=state, message=message, finished=_now())
            if shown["points"]:
                self.results[sweep.kind] = shown
            self._end()

    def _experiment_costs(
        self, _value: int, place: str, dataset: DatasetSpec, cloud: Any
    ) -> list[dict[str, Any]]:
        runs = []
        for _ in range(REPEATS):
            with self._sandboxed(None if place == LOCAL else cloud) as exp:
                self._perform(exp, dataset, None, LOCAL if place == LOCAL else S3)
                if not exp.result["healthy"]:
                    raise LabError("an undamaged backup was reported as damaged")
                suffix = "" if place == LOCAL else "_s3"
                backup, check = exp.usage[f"backup{suffix}"], exp.usage[f"verify{suffix}"]
                runs.append({
                    "backup_seconds": backup["seconds"], "verify_seconds": check["seconds"],
                    "verify_memory": check["peak_memory"], "bytes_read": check["bytes"],
                    "network": sum(u["cloud"]["uploaded"] + u["cloud"]["downloaded"]
                                   for u in (backup, check)),
                    "chunks": exp.backup_summary["chunks"],
                    "manifest_bytes": exp.backup_summary["manifest_bytes"],
                })
        return runs

    def _chunks(
        self, value: int, _place: str, dataset: DatasetSpec, _cloud: Any
    ) -> list[dict[str, Any]]:
        runs = []
        with self._sandboxed() as exp:
            exp.generate(dataset)
            path = next(iter(exp.box.originals().values()))
            for _ in range(REPEATS):
                if self._cancel.is_set():
                    raise Cancelled("cancelled")
                started = time.perf_counter()
                found = fingerprint_file(
                    path, min_size=value * KIB // 4, avg_size=value * KIB, max_size=value * KIB * 4)
                runs.append({
                    "seconds": time.perf_counter() - started, "chunks": len(found.chunks),
                    # What the list of chunks takes in the manifest.
                    "manifest_bytes": len(json.dumps([asdict(c) for c in found.chunks])),
                    # How much must be read again to repair one damaged bit.
                    "largest_chunk": max(c.length for c in found.chunks),
                })
        return runs

    def report(self) -> dict[str, Any]:
        progress = self._experiment.progress if self._experiment else None
        return {"running": self.running, "current": self.current, "results": self.results,
                "kinds": KINDS, "progress": progress.snapshot() if progress and self.running else None}


def as_csv(results: dict[str, dict[str, Any]]) -> str:
    """One row for each single run."""
    names = ["backup_seconds", "verify_seconds", "seconds", "verify_memory", "bytes_read", "network",
             "chunks", "manifest_bytes", "largest_chunk"]
    out = io.StringIO()
    rows = csv.writer(out, lineterminator="\r\n")
    rows.writerow(["measurement", "value", "storage", "files", "bytes", "repeat", *names,
                   "git_commit", "python", "system"])
    for kind, result in results.items():
        env = result["environment"]
        for point in result["points"]:
            for number, run in enumerate(point["runs"], 1):
                rows.writerow([kind, point["value"], point["storage"], point["files"], point["bytes"],
                               number, *(run.get(name) for name in names),
                               env["git_commit"], env["python"], env["system"]])
    return out.getvalue()


def _middle(values: list[Any]) -> Any:
    return None if None in values else statistics.median_low(values)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
