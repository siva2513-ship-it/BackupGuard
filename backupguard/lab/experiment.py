"""One experiment: its state, its log, and the steps that move it forward.

Every step checks that it is allowed in the current state, so two operations
can never run at once. Steps block until they finish; ``cancel`` may be called
from another thread.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, BinaryIO

from ..manifest import Manifest
from ..status import TRUST_FAILURE, VERIFIED
from ..storage import atomic_write_json, long_path
from . import baseline
from . import verification_adapter as engine
from .dataset_generator import (
    MAX_UPLOAD_SIZE,
    Cancelled,
    DatasetSpec,
    Progress,
    generate,
    save_upload,
    space_needed,
)
from .fault_injector import FaultSpec, NotPossible, inject
from .progress import StepProgress
from .sandbox import LabError, Sandbox, require_space
from .scoring import score


class State(str, Enum):
    IDLE = "IDLE"
    GENERATING = "GENERATING"
    DATASET_READY = "DATASET_READY"
    BACKING_UP = "BACKING_UP"
    BACKUP_READY = "BACKUP_READY"
    INJECTING = "INJECTING"
    FAULT_INJECTED = "FAULT_INJECTED"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


# action: (states it may start from, state while it runs, state afterwards)
ACTIONS = {
    "generate": ({State.IDLE}, State.GENERATING, State.DATASET_READY),
    "backup": ({State.DATASET_READY}, State.BACKING_UP, State.BACKUP_READY),
    "inject": ({State.BACKUP_READY}, State.INJECTING, State.FAULT_INJECTED),
    # Without a fault this is a healthy control.
    "verify": ({State.BACKUP_READY, State.FAULT_INJECTED}, State.VERIFYING, State.COMPLETED),
}
RUNNING = {State.GENERATING, State.BACKING_UP, State.INJECTING, State.VERIFYING}


class InvalidAction(LabError):
    """The action is not allowed in the current state."""


@dataclass(frozen=True)
class Event:
    time: str
    level: str  # INFO, SUCCESS, WARNING or ERROR
    message: str


class Experiment:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root
        self.state = State.IDLE
        self.box: Sandbox | None = None
        self.error: str | None = None
        self.events: list[Event] = []
        self.metrics: dict[str, float] = {}  # seconds per step
        self.usage: dict[str, dict[str, Any]] = {}  # time, data, processor and memory per step
        self.progress: StepProgress | None = None  # the current or last step
        self.dataset: dict[str, Any] | None = None
        self.backup_summary: dict[str, Any] | None = None
        self.fault: dict[str, Any] | None = None  # never given to a verifier
        self.result: dict[str, Any] | None = None
        self.manifest: Manifest | None = None  # the newest approved one
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    def allowed_actions(self) -> set[str]:
        with self._lock:
            if self.state in RUNNING:
                return {"cancel"}
            allowed = {name for name, (start, _, _) in ACTIONS.items() if self.state in start}
            return allowed | ({"reset"} if self.state != State.IDLE else set())

    def log(self, level: str, message: str) -> None:
        event = Event(datetime.now(timezone.utc).isoformat(timespec="milliseconds"), level, message)
        with self._lock:
            self.events.append(event)
            if self.box:
                path = self.box.folder("records") / "events.jsonl"
                with open(path, "a", encoding="utf-8") as out:
                    out.write(json.dumps(asdict(event)) + "\n")

    def generate(self, spec: DatasetSpec, progress: Progress | None = None) -> None:
        """Create a new sandbox and fill its source folder."""
        files = spec.files()

        def fill(source: Path) -> None:
            watch = self._watch("generate", spec.total_size, len(files))

            def count(done: int, total: int) -> None:
                watch.set_bytes(done)
                if progress:
                    progress(done, total)

            generate(spec, source, self._cancel, count)
            watch.end()

        config = {"dataset": asdict(spec), "content": "synthetic random data"}
        self._make_dataset(space_needed(files), config, fill)
        self.log("SUCCESS", f"generated {len(files)} files, {spec.total_size} bytes, seed {spec.seed}")

    def upload(self, name: str, stream: BinaryIO) -> None:
        """Create a new sandbox with a copy of one uploaded file."""
        config = {"dataset": {"kind": "upload"}, "content": "copy of an uploaded file"}
        self._make_dataset(
            space_needed([("upload", MAX_UPLOAD_SIZE)]),
            config,
            lambda source: save_upload(name, stream, source, self._cancel),
        )
        self.log("SUCCESS", "saved a copy of the uploaded file")

    def create_backup(self) -> dict[str, Any]:
        """Back up the source, then require a clean L3 check of the result."""
        with self._step("backup"):
            self._backup_and_check("backup", "clean_control")
        files = self.backup_summary["files"]
        self.log("SUCCESS", f"backup ready; clean L3 control passed for {files} files")
        return self.backup_summary

    def inject_fault(self, spec: FaultSpec) -> dict[str, Any]:
        """Damage the sandbox and return the record of what was changed."""
        with self._step("inject"):
            fault = inject(
                self._box(), spec, lambda: self._backup_and_check("second_backup", "second_control")
            )
            atomic_write_json(self._box().folder("records") / "fault.json", fault)
            self.fault = fault
        self.log("WARNING", f"fault injected: {fault['description']}")
        return fault

    def verify(self) -> dict[str, Any]:
        """Run the timestamp checks and L3 on the same files, then score L3."""
        with self._step("verify"):
            box, fault = self._box(), self.fault
            # First, because a simulated fault may edit an original during L3.
            timestamps = [
                baseline.check(box, method)
                for method in (baseline.TIMESTAMP, baseline.TIMESTAMP_AND_SIZE)
            ]
            simulate = (fault["fault"], fault["key"]) if fault and fault["simulated"] else None
            l3 = engine.run_verify(
                box, self._cancel, lambda line: self.log("INFO", line), simulate,
                self._watch_check("verify"),
            )
            self._record("verify", l3.seconds)

            # The check has ended: only now is its result compared with the fault.
            result = {
                "experiment_id": box.experiment_id,
                "baselines": [asdict(b) for b in timestamps],
                "l3": {
                    "exit_code": l3.exit_code,
                    "seconds": l3.seconds,
                    "bytes_read": l3.audit["bytes_read"] if l3.audit else None,
                    "manifest_trust": _manifest_trust(l3),
                    "findings": l3.findings,
                },
                "score": asdict(score(fault, l3.findings, self.manifest)),
            }
            atomic_write_json(box.folder("records") / "result.json", result)
            self.result = result
        outcome = result["score"]
        self.log(
            "SUCCESS" if outcome["correct"] else "ERROR",
            f"L3: {outcome['outcome']}; expected {outcome['expected']}, "
            f"reported {', '.join(outcome['observed']) or 'nothing'}",
        )
        return result

    def _backup_and_check(self, backup_name: str, control_name: str) -> None:
        box = self._box()
        size, files = _measure(box.folder("source"))
        watch = self._watch(backup_name, size, files)
        backup = engine.run_backup(box, self._cancel, lambda line: self.log("INFO", line), watch)
        if backup.exit_code != 0:
            raise LabError(f"the backup ended with exit code {backup.exit_code}; see the log")
        self._record(backup_name, backup.seconds)
        manifest = engine.read_manifest(box)
        watch = self._watch(control_name, 2 * size, files)
        control = engine.run_verify(
            box, self._cancel, lambda line: self.log("INFO", line), progress=watch
        )
        _require_clean(control, len(manifest.files))
        self._record(control_name, control.seconds)
        self.manifest = manifest
        entries = manifest.files.values()
        self.backup_summary = {
            "files": len(manifest.files),
            "bytes": sum(e.size for e in entries),
            "chunks": sum(len(e.chunks) for e in entries),
            "chunking_algorithms": sorted({e.chunking_algorithm for e in entries}),
            "manifest_version": manifest.manifest_version,
            "manifest_authenticated": True,  # read_manifest raises otherwise
            "sha256": {path: e.sha256 for path, e in manifest.files.items()},
            "control_bytes_read": control.audit["bytes_read"],
        }

    def cancel(self) -> bool:
        """Ask the running step to stop. Returns False if nothing is running."""
        with self._lock:
            if self.state not in RUNNING:
                return False
            self._cancel.set()
            return True

    def reset(self) -> None:
        """Delete the sandbox and start over."""
        with self._lock:
            if self.state in RUNNING:
                raise InvalidAction("cancel the running operation first")
            if self.box:
                self.box.delete()
            self.box = self.error = self.dataset = self.backup_summary = None
            self.fault = self.result = self.manifest = None
            self.events, self.metrics, self.usage = [], {}, {}
            self.progress = None
            self.state = State.IDLE

    def _make_dataset(
        self, needed: int, config: dict[str, Any], fill: Callable[[Path], object]
    ) -> None:
        require_space(needed, self.root)
        with self._step("generate"):
            box = Sandbox.create(self.root)
            with self._lock:
                self.box = box
            self.dataset = config["dataset"]
            config = {"experiment_id": box.experiment_id, **config}
            atomic_write_json(box.folder("records") / "config.json", config)
            started = time.perf_counter()
            fill(box.folder("source"))
            self._record("generate", time.perf_counter() - started)

    def _box(self) -> Sandbox:
        if self.box is None:
            raise InvalidAction("there is no dataset yet")
        return self.box

    def _watch(self, step: str, size: int, files: int) -> StepProgress:
        self.progress = StepProgress(step, size, files)
        return self.progress

    def _watch_check(self, step: str) -> StepProgress:
        # L3 reads every stored copy, and every original to compare it.
        entries = self.manifest.files.values()
        return self._watch(step, 2 * sum(e.size for e in entries), len(entries))

    def _record(self, step: str, seconds: float) -> None:
        self.metrics[step] = seconds
        if self.progress and self.progress.step == step:
            self.usage[step] = {**self.progress.summary(), "seconds": seconds}
        atomic_write_json(
            self._box().folder("records") / "metrics.json",
            {"seconds": self.metrics, "usage": self.usage},
        )

    @contextmanager
    def _step(self, action: str) -> Iterator[None]:
        start, running, done = ACTIONS[action]
        with self._lock:
            if self.state not in start:
                raise InvalidAction(f"cannot {action} while the experiment is {self.state.value}")
            self._cancel.clear()
            previous, self.state = self.state, running
        try:
            yield
            with self._lock:
                if self._cancel.is_set():
                    raise Cancelled("cancelled")
                self.state = done
        except NotPossible as exc:  # nothing was changed
            self.log("WARNING", str(exc))
            with self._lock:
                self.state = previous
            raise
        except Cancelled:
            self._stop(State.CANCELLED, "WARNING", f"{action} cancelled")
            raise
        except BaseException as exc:
            self._stop(State.FAILED, "ERROR", f"{action} failed: {exc}")
            raise

    def _stop(self, state: State, level: str, message: str) -> None:
        if self.progress:
            self.progress.end()
        try:
            self.log(level, message)
        except OSError:
            pass  # for example a full disk: the state below still changes
        with self._lock:
            self.error, self.state = message, state


def _measure(folder: Path) -> tuple[int, int]:
    """Return the size and number of the files in ``folder``."""
    size = files = 0
    for current, _, names in os.walk(long_path(folder)):
        for name in names:
            size += os.stat(os.path.join(current, name)).st_size
            files += 1
    return size, files


def _manifest_trust(l3: engine.VerifyResult) -> str:
    if any(f["status"] in TRUST_FAILURE for f in l3.findings):
        return "failed"
    return "authenticated" if l3.audit and l3.audit["manifest_hash"] else "not checked"


def _require_clean(control: engine.VerifyResult, files: int) -> None:
    """Raise unless L3 itself reported every file as intact and up to date."""
    audit = control.audit
    clean = (
        audit is not None
        and control.exit_code == 0
        and audit["files_expected"] == audit["files_verified"] == files
        and audit["source_files"] == audit["source_files_protected"] == files
        and all(f["status"] == VERIFIED for f in audit["findings"])
    )
    if not clean:
        raise LabError("the clean control failed, so no fault may be injected; see the log")
