"""The 30 edge cases: each is a whole experiment against the real verifier.

A case makes its own sandbox, files, backup and damage, runs L3, and passes
only if L3 reported exactly the expected status and nothing else. Expected
statuses come from ``scoring.EXPECTED``. Cases for features that do not exist
have no test and no result.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..status import VERIFIED
from .dataset_generator import KIB, MIB, Cancelled, DatasetSpec
from .experiment import Experiment
from .fault_injector import FaultSpec
from .sandbox import LabError
from .scoring import EXPECTED
from .worker import SIMULATED

log = logging.getLogger(__name__)

PASSED, FAILED, ERROR, CANCELLED = "PASSED", "FAILED", "ERROR", "CANCELLED"
NOT_RUN, WAITING, RUNNING = "NOT RUN", "WAITING", "RUNNING"
NOT_IMPLEMENTED = "NOT IMPLEMENTED"

MAX_CHANGES = 32  # listed in the evidence; the total is always given

_MIXED = DatasetSpec("mixed", count=6)
_BIG = "part-00/synthetic-00005.bin"  # 5 MiB, several chunks


@dataclass(frozen=True)
class EdgeCase:
    number: int
    group: str
    title: str
    description: str
    dataset: DatasetSpec | None = _MIXED  # None: the feature does not exist
    fault: FaultSpec | None = None

    @property
    def id(self) -> str:
        return f"EC-{self.number:02}"

    @property
    def implemented(self) -> bool:
        return self.dataset is not None

    @property
    def expected(self) -> str | None:
        if not self.implemented:
            return None
        return EXPECTED[self.fault.fault] if self.fault else VERIFIED

    @property
    def simulated(self) -> bool:
        return self.fault is not None and self.fault.fault in SIMULATED


def _cases() -> tuple[EdgeCase, ...]:
    def healthy(title: str, description: str, dataset: DatasetSpec) -> tuple:
        return title, description, dataset, None

    def damaged(title: str, description: str, fault: str, **options: Any) -> tuple:
        return title, description, _MIXED, FaultSpec(fault, **options)

    def missing(title: str, description: str) -> tuple:
        return title, description, None, None

    groups = {
        "Healthy backups: no false alarm": [
            healthy("Files of mixed sizes", "Six files from 0 bytes to 5 MiB.", _MIXED),
            healthy("Empty file", "A file with no bytes, so no chunks.", DatasetSpec("single", size=0)),
            healthy("One-byte file", "The smallest file with content.", DatasetSpec("single", size=1)),
            healthy("File exactly one smallest chunk", "256 KiB: the lower limit of the chunk size.",
                    DatasetSpec("single", size=256 * KIB)),
            healthy("Difficult names", "Spaces, Telugu, Chinese and accented names, and 30 folders deep.",
                    DatasetSpec("edge")),
        ],
        "Silent damage: size and time stay the same": [
            damaged("One bit flipped", "Fault class F1.", "bit_flip", file=_BIG),
            damaged("First byte changed", "Damage at the very start.", "first_byte", file=_BIG),
            damaged("Last byte changed", "Damage at the very end.", "last_byte", file=_BIG),
            damaged("Ten random bits flipped", "Scattered through one file.", "random_bits",
                    quantity=10, file=_BIG),
            damaged("A whole chunk changed", "Every byte of one chunk.", "whole_chunk", file=_BIG),
            damaged("Both sides of a chunk boundary", "Two neighbouring chunks are damaged.",
                    "chunk_boundary", file=_BIG),
            damaged("4 KiB replaced by zeros", "Fault class F2, like a lost disk block.", "zero_fill",
                    file=_BIG),
        ],
        "Stored file replaced or lost": [
            damaged("Stored file cut in half", "Fault class F3.", "truncate", file=_BIG),
            damaged("Bytes added at the end", "The recorded chunks are all intact.", "append",
                    quantity=100, file=_BIG),
            damaged("Unrelated content written over it", "Fault class F6.", "overwrite", file=_BIG),
            damaged("Stored file deleted", "Fault class F4.", "missing", file=_BIG),
            damaged("Older version put back", "Fault class F5. The content is valid, but old.", "stale",
                    file=_BIG),
            damaged("Unknown file in the store", "A file that no manifest mentions.", "orphan"),
        ],
        "Originals that no longer match": [
            damaged("Original edited after the backup", "Fault class F8.", "source_modified", file=_BIG),
            damaged("Original deleted after the backup", "The backup is the only copy left.",
                    "source_deleted", file=_BIG),
            damaged("Original never backed up", "Fault class F7.", "unprotected"),
            damaged("Original changes while it is checked", "Edited each time L3 has read it.",
                    "source_changing", file=_BIG),
        ],
        "Manifest that cannot be trusted": [
            damaged("Manifest edited", "Fault class F9. It is still readable JSON.", "manifest_tamper"),
            damaged("Older signed manifest put back", "Fault class F10. Its signature is valid.",
                    "manifest_rollback"),
            damaged("Different signing key", "Fault class F9.", "wrong_key"),
        ],
        "Check that cannot finish: never called healthy": [
            damaged("Store disconnected", "The backup folder is not there.", "unreachable"),
            damaged("Access refused to one file", "The other files are still checked.",
                    "permission_denied", file=_BIG),
            damaged("Check killed part-way", "The process ends without reporting.", "interrupted",
                    file=_BIG),
        ],
        "Not built yet": [
            missing("Restore meets a file name collision", "Fault class F11. Needs the restore command."),
            missing("Quick checks find damage", "Needs the L1 and L2 checks. Only L3 exists."),
        ],
    }
    cases: list[EdgeCase] = []
    for group, entries in groups.items():
        for entry in entries:
            cases.append(EdgeCase(len(cases) + 1, group, *entry))
    return tuple(cases)


CASES = _cases()


@dataclass(frozen=True)
class CaseResult:
    state: str
    actual: list[str]  # statuses reported by L3
    seconds: float  # the whole case, with its backup and clean control
    l3_seconds: float | None
    evidence: dict[str, Any]


class Suite:
    """Runs cases one after another and keeps their results in memory."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._results: dict[int, CaseResult] = {}
        self._waiting: list[int] = []
        self._current: int | None = None
        self._experiment: Experiment | None = None
        self._cancel = threading.Event()

    def prepare(self, numbers: list[int]) -> None:
        """Queue cases and forget their earlier results."""
        for number in numbers:
            if not find(number).implemented:
                raise LabError(f"{find(number).id} is not implemented")
        with self._lock:
            self._cancel.clear()
            self._waiting = list(numbers)
            for number in numbers:
                self._results.pop(number, None)

    def run(self) -> None:
        """Run the queued cases."""
        try:
            while True:
                with self._lock:
                    if self._cancel.is_set() or not self._waiting:
                        return
                    self._current = self._waiting.pop(0)
                result = self._run_case(find(self._current))
                with self._lock:
                    self._results[self._current] = result
                    self._current = None
        finally:
            with self._lock:
                self._waiting, self._current = [], None

    def cancel(self) -> bool:
        with self._lock:
            if self._current is None and not self._waiting:
                return False
            self._cancel.set()
            experiment = self._experiment
        if experiment:
            experiment.cancel()
        return True

    def state(self, case: EdgeCase) -> str:
        with self._lock:
            if not case.implemented:
                return NOT_IMPLEMENTED
            if case.number == self._current:
                return RUNNING
            if case.number in self._waiting:
                return WAITING
            result = self._results.get(case.number)
            return result.state if result else NOT_RUN

    def result(self, number: int) -> CaseResult | None:
        with self._lock:
            return self._results.get(number)

    def _run_case(self, case: EdgeCase) -> CaseResult:
        exp = self._experiment = Experiment(self._root)
        started = time.perf_counter()
        state, problem = ERROR, None
        try:
            for step in (
                lambda: exp.generate(case.dataset),
                exp.create_backup,
                lambda: exp.inject_fault(case.fault) if case.fault else None,
                exp.verify,
            ):
                if self._cancel.is_set():
                    raise Cancelled("cancelled")
                step()
            state = PASSED if exp.result["score"]["correct"] else FAILED
        except Cancelled:
            state, problem = CANCELLED, "cancelled"
        except (LabError, OSError) as exc:
            problem = str(exc)
        except Exception as exc:
            log.exception("%s failed", case.id)
            problem = f"unexpected error: {type(exc).__name__}"
        seconds = time.perf_counter() - started
        result = exp.result
        evidence = _without_path(_evidence(case, exp, state, problem), exp)
        self._experiment = None
        try:
            exp.reset()
        except (LabError, OSError):
            log.exception("the files of %s could not be deleted", case.id)
        return CaseResult(
            state=state,
            actual=result["score"]["observed"] if result else [],
            seconds=seconds,
            l3_seconds=result["l3"]["seconds"] if result else None,
            evidence=evidence,
        )


def find(number: int) -> EdgeCase:
    if not 1 <= number <= len(CASES):
        raise LabError("no such edge case")
    return CASES[number - 1]


def _evidence(case: EdgeCase, exp: Experiment, state: str, problem: str | None) -> dict[str, Any]:
    fault = exp.fault and {**exp.fault, "changes": exp.fault.get("changes", [])[:MAX_CHANGES]}
    return {
        "test": case.id,
        "title": case.title,
        "state": state,
        "problem": problem,
        "expected": case.expected,
        "simulated": case.simulated,
        "experiment_id": exp.box.experiment_id if exp.box else None,
        "dataset": asdict(case.dataset),
        "backup": exp.backup_summary,
        "damage": fault,
        "result": exp.result,
        "seconds": dict(exp.metrics),
        "log": [f"{e.time} {e.level:7} {e.message}" for e in exp.events],
    }


def _without_path(value: Any, exp: Experiment) -> Any:
    """Hide where the server keeps its files."""
    if exp.box is None:
        return value
    if isinstance(value, str):
        return value.replace(str(exp.box.path), "<sandbox>")
    if isinstance(value, dict):
        return {k: _without_path(v, exp) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_path(v, exp) for v in value]
    return value
