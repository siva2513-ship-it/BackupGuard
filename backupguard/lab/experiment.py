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
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, BinaryIO

from ..manifest import Manifest
from ..status import TRUST_FAILURE, VERIFIED
from ..storage import atomic_write_json, long_path
from . import baseline
from . import verification_adapter as engine
from .cloud import Cloud
from .content import Content, open_copy, open_file
from .dataset_generator import (
    MAX_UPLOAD_SIZE,
    MIB,
    Cancelled,
    DatasetSpec,
    Progress,
    generate,
    save_upload,
    space_needed,
)
from .fault_injector import CloudReplica, FaultSpec, NotPossible, inject, why_not
from .progress import StepProgress
from .sandbox import LabError, Sandbox, Source, require_space
from .scoring import score
from .verification_adapter import LOCAL, S3, Target


COPY_BELOW = 256 * MIB  # smaller datasets are copied into the sandbox


class State(str, Enum):
    IDLE = "IDLE"
    GENERATING = "GENERATING"
    DATASET_READY = "DATASET_READY"
    BACKING_UP = "BACKING_UP"
    BACKUP_READY = "BACKUP_READY"
    INJECTING = "INJECTING"
    CHECKING_TIMESTAMPS = "CHECKING_TIMESTAMPS"
    FAULT_INJECTED = "FAULT_INJECTED"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


# action: (states it may start from, state while it runs, state afterwards)
ACTIONS = {
    "generate": ({State.IDLE}, State.GENERATING, State.DATASET_READY),
    "backup": ({State.DATASET_READY}, State.BACKING_UP, State.BACKUP_READY),
    # Also after a healthy check: see allowed_actions().
    "inject": ({State.BACKUP_READY, State.COMPLETED}, State.INJECTING, State.FAULT_INJECTED),
    # None: the state it was in before.
    "timestamps": (
        {State.BACKUP_READY, State.FAULT_INJECTED, State.COMPLETED}, State.CHECKING_TIMESTAMPS, None),
    # Without a fault this is a healthy control.
    "verify": ({State.BACKUP_READY, State.FAULT_INJECTED}, State.VERIFYING, State.COMPLETED),
}
RUNNING = {State.GENERATING, State.BACKING_UP, State.INJECTING, State.CHECKING_TIMESTAMPS,
           State.VERIFYING}


# Storage modes: the replicas a backup makes
MODES = {"local": (LOCAL,), "s3": (S3,), "both": (LOCAL, S3)}


class InvalidAction(LabError):
    """The action is not allowed in the current state."""


@dataclass(frozen=True)
class Event:
    time: str
    level: str  # INFO, SUCCESS, WARNING or ERROR
    message: str


class Experiment:
    def __init__(self, root: Path | None = None, cloud: Cloud | None = None) -> None:
        self.root = root
        self.cloud = cloud
        self.listener: Any = None  # also told what is logged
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
        self.timestamps: dict[str, Any] | None = None  # of the timestamp checks alone
        self.healthy_check: dict[str, Any] | None = None  # L3 before any damage
        self.targets: tuple[Target, ...] = ()  # the replicas, once a backup was started
        self.manifests: dict[str, Manifest] = {}  # the newest approved one of each replica
        self.checks: dict[str, StepProgress] = {}  # of the last check, for each replica
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    @property
    def manifest(self) -> Manifest | None:
        """The manifest of the first replica. All of them describe the same files."""
        for target in self.targets:
            return self.manifests.get(target.kind)
        return None

    def allowed_actions(self) -> set[str]:
        with self._lock:
            if self.state in RUNNING:
                return {"cancel"}
            allowed = {name for name in ACTIONS if self._may(name)}
            return allowed | ({"reset"} if self.state != State.IDLE else set())

    def _may(self, action: str) -> bool:
        if action == "inject" and self.fault:
            return False  # one fault in each experiment, so that every result is clear
        return self.state in ACTIONS[action][0]

    def log(self, level: str, message: str) -> None:
        event = Event(datetime.now(timezone.utc).isoformat(timespec="milliseconds"), level, message)
        if self.listener and level != "INFO":  # INFO is the output of the commands
            self.listener.add("experiment", level, message)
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

    def load(self, source: Source, size: int, description: dict[str, Any]) -> None:
        """Create a new sandbox for files that stay where they are.

        A small dataset is copied into the sandbox, because then its originals
        may be damaged too. A large one is only read.
        """
        originals = Sandbox.originals(_Outside(source))
        copied = size <= COPY_BELOW
        # Outside files need no room for themselves.
        needed = [(name, path.stat().st_size) for name, path in originals.items()]
        room = space_needed(needed) if copied else space_needed(needed) - size

        def fill(folder: Path) -> None:
            watch = self._watch("generate", size, len(originals))
            done = 0
            for name, path in originals.items() if copied else ():
                target = long_path(folder).joinpath(*name.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "rb") as src, open(target, "xb") as out:
                    while block := src.read(1024 * 1024):
                        if self._cancel.is_set():
                            raise Cancelled("cancelled")
                        out.write(block)
                        watch.set_bytes(done := done + len(block))
                times = path.stat()
                os.utime(target, ns=(times.st_atime_ns, times.st_mtime_ns))
            watch.end()

        config = {"dataset": {**description, "copied": copied}, "content": "files chosen by the user"}
        self._make_dataset(room, config, fill, None if copied else source)
        how = "copied into the experiment" if copied else "used where they are, read only"
        self.log("SUCCESS", f"loaded {len(originals)} files, {size} bytes, {how}")

    def create_backup(self, mode: str = "local") -> dict[str, Any]:
        """Back up the source to every replica of ``mode``, and check each one."""
        if mode not in MODES:
            raise LabError(f"unknown storage mode: {mode!r}")
        with self._step("backup"):
            if S3 in MODES[mode]:
                if self.cloud is None:
                    raise LabError("cloud storage is not available here")
                self.cloud.require(_measure(self._box())[0])
            self.targets = tuple(self._target(kind) for kind in MODES[mode])
            self._backup_and_check("backup", "clean_control")
        files = self.backup_summary["files"]
        self.log("SUCCESS", f"backup ready; clean L3 control passed for {files} files")
        return self.backup_summary

    def _target(self, kind: str) -> Target:
        box = self._box()
        if kind == LOCAL:
            return engine.local_target(box)
        cloud = self.cloud
        return Target(S3, f"lab-{box.experiment_id}", cloud.location, cloud.environment(),
                      cloud.config.upload_threads)

    def source_size(self) -> int:
        return _measure(self._box())[0]

    @property
    def uses_cloud(self) -> bool:
        return any(t.kind == S3 for t in self.targets)

    def target(self, kind: str | None) -> Target:
        for target in self.targets:
            if kind in (None, target.kind):
                return target
        raise InvalidAction("there is no such replica")

    def inject_fault(self, spec: FaultSpec) -> dict[str, Any]:
        """Damage the sandbox and return the record of what was changed."""
        with self._step("inject"):
            box, target = self._box(), self.target(spec.replica)
            spec = replace(spec, replica=target.kind)
            if reason := why_not(box, [t.kind for t in self.targets], spec):
                raise NotPossible(f"this fault is not possible here: {reason}")
            replica = None
            if target.kind == S3:
                self.cloud.require()
                store = self.cloud.store()
                count = store.on_upload

                def sent(size: int) -> None:
                    if self._cancel.is_set():
                        raise Cancelled("cancelled")
                    count(size)

                store.on_upload = sent
                replica = CloudReplica(target.dataset, store)
            fault = inject(
                box, spec, lambda: self._backup_and_check("second_backup", "second_control"), replica
            )
            atomic_write_json(self._box().folder("records") / "fault.json", fault)
            self.fault = fault
            # They were about the undamaged backup.
            self.result, self.timestamps, self.checks = None, None, {}
        self.log("WARNING", f"fault injected: {fault['description']}")
        return fault

    def check_timestamps(self) -> dict[str, Any]:
        """Run only the timestamp checks, as a tool without L3 would."""
        with self._step("timestamps"):
            self.timestamps = {
                kind: [asdict(b) for b in checks] for kind, checks in self._timestamps().items()
            }
        for kind, checks in self.timestamps.items():
            for b in checks:
                self.log("SUCCESS", f"{kind}: {b['method'].replace('_', ' ')} check: {b['verdict']}")
        return self.timestamps

    def _timestamps(self) -> dict[str, list[baseline.BaselineResult]]:
        return {
            target.kind: [
                baseline.check(self._box(), method, self._cloud_copies(target))
                for method in (baseline.TIMESTAMP, baseline.TIMESTAMP_AND_SIZE)
            ]
            for target in self.targets
        }

    def verify(self) -> dict[str, Any]:
        """Run the timestamp checks and L3 on the same files, then score L3."""
        with self._step("verify"):
            box, fault = self._box(), self.fault
            self.checks = {}
            # First, because a simulated fault may edit an original during L3.
            timestamps = self._timestamps()
            replicas = [self._check(target, timestamps[target.kind]) for target in self.targets]
            # The one that was damaged is the one to show first.
            main = next((r for r in replicas if fault and r["kind"] == fault["replica"]), replicas[0])
            result = {
                "experiment_id": box.experiment_id,
                "replica": main["kind"],
                "healthy": all(r["healthy"] for r in replicas),
                "replicas": replicas,
                **{name: main[name] for name in ("baselines", "l3", "score")},
            }
            atomic_write_json(box.folder("records") / "result.json", result)
            self.result = result
            if fault is None:
                self.healthy_check = {
                    "healthy": result["healthy"], "seconds": main["l3"]["seconds"],
                    "files": len(self.manifest.files),
                }
        outcome = result["score"]
        self.log(
            "SUCCESS" if outcome["correct"] else "ERROR",
            f"L3: {outcome['outcome']}; expected {outcome['expected']}, "
            f"reported {', '.join(outcome['observed']) or 'nothing'}",
        )
        return result

    def _check(self, target: Target, timestamps: list[baseline.BaselineResult]) -> dict[str, Any]:
        """Let L3 check one replica, and only then compare its answer with the fault."""
        fault = self.fault
        if fault and fault["replica"] not in (None, target.kind):
            fault = None  # this replica was left alone
        simulate = (fault["fault"], fault["key"]) if fault and fault["simulated"] else None
        step = _step_name("verify", target)
        watch = self.checks[target.kind] = self._watch_check(step, target)
        l3 = engine.run_verify(
            self._box(), self._cancel, self._output(target), simulate, watch, target,
            (fault or {}).get("cloud_fault"),
        )
        self._record(step, l3.seconds)
        found = score(fault, l3.findings, self.manifests[target.kind])
        return {
            "kind": target.kind,
            "location": target.location if target.kind == S3 else None,
            "dataset": target.dataset,
            "healthy": bool(l3.findings) and all(f["status"] == VERIFIED for f in l3.findings),
            "baselines": [asdict(b) for b in timestamps],
            "l3": {
                "exit_code": l3.exit_code,
                "seconds": l3.seconds,
                "bytes_read": l3.audit["bytes_read"] if l3.audit else None,
                "manifest_trust": _manifest_trust(l3),
                "findings": l3.findings,
                "cloud": watch.summary()["cloud"] if target.kind == S3 else None,
            },
            "score": asdict(found),
        }

    def _cloud_copies(self, target: Target) -> Callable[[], dict[str, Any]] | None:
        """Return how to list the newest copy of each file, as S3 describes it."""
        if target.kind != S3:
            return None

        def find() -> dict[str, baseline.CopyDetails]:
            store, prefix = self.cloud.store(), f"backups/{target.dataset}/data/"
            copies = {}
            for obj in store.list(prefix):  # sorted, so later versions come last
                copies[obj.path[len(prefix):].partition("/")[2]] = obj
            fault = self.fault or {}
            if variant := fault.get("variant_key"):  # what the damaged replica serves
                copies[fault["file"]] = store.head(variant)
            return {
                name: baseline.CopyDetails(int(obj.last_modified.timestamp() * 10**9), obj.size)
                for name, obj in copies.items()
            }

        return find

    def open(self, path: str, replica: str | None) -> Content:
        """Open an original (``replica`` is None) or a stored copy for reading."""
        box = self._box()
        manifest = self.manifests.get(replica) if replica else self.manifest
        if manifest is None or path not in manifest.files:
            raise InvalidAction("there is no backup of this file now")
        if replica is None:
            return open_file(long_path(box.source) / path)
        entry = manifest.files[path]
        if replica == LOCAL:
            return open_file(box.file("store", entry.replicas[0]["key"]))
        return open_copy(self.cloud.store(), entry, (self.fault or {}).get("cloud_fault"))

    def _output(self, target: Target) -> engine.Output:
        prefix = "" if len(self.targets) == 1 else f"[{target.kind}] "
        return lambda line: self.log("INFO", prefix + line)

    def _backup_and_check(self, backup_name: str, control_name: str) -> None:
        for target in self.targets:
            control = self._back_up_one(target, backup_name, control_name)
        manifest = self.manifest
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
            "manifest_bytes": (self._box().folder("state") / "manifests" / self.targets[0].dataset
                               / f"v{manifest.manifest_version:06d}.json").stat().st_size,
            "replicas": [
                {"kind": t.kind, "dataset": t.dataset,
                 "location": t.location if t.kind == S3 else None}
                for t in self.targets
            ],
        }

    def _back_up_one(
        self, target: Target, backup_name: str, control_name: str
    ) -> engine.VerifyResult:
        box, output = self._box(), self._output(target)
        size, files = _measure(box)
        step = _step_name(backup_name, target)
        # Each byte is read, cut into chunks, hashed, stored and read back.
        watch = self._watch(step, size, files, 5 * size)
        backup = engine.run_backup(box, self._cancel, output, watch, target)
        if backup.exit_code != 0:
            raise LabError(f"the backup ended with exit code {backup.exit_code}; see the log")
        self._record(step, backup.seconds)
        manifest = engine.read_manifest(box, target.dataset)
        step = _step_name(control_name, target)
        watch = self._watch(step, 2 * size, files)
        control = engine.run_verify(box, self._cancel, output, progress=watch, target=target)
        _require_clean(control, len(manifest.files))
        self._record(step, control.seconds)
        self.manifests[target.kind] = manifest
        return control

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
            self.fault = self.result = self.timestamps = self.healthy_check = None
            self.targets, self.manifests, self.checks = (), {}, {}
            self.events, self.metrics, self.usage = [], {}, {}
            self.progress = None
            self.state = State.IDLE

    def _make_dataset(
        self, needed: int, config: dict[str, Any], fill: Callable[[Path], object],
        external: Source | None = None,
    ) -> None:
        require_space(needed, self.root)
        with self._step("generate"):
            box = Sandbox.create(self.root, external)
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

    def _watch(self, step: str, size: int, files: int, work: int | None = None) -> StepProgress:
        self.progress = StepProgress(step, size, files, work)
        return self.progress

    def _watch_check(self, step: str, target: Target) -> StepProgress:
        # L3 reads every stored copy, and every original to compare it.
        entries = self.manifests[target.kind].files.values()
        return self._watch(step, 2 * sum(e.size for e in entries), len(entries))

    def _record(self, step: str, seconds: float) -> None:
        self.metrics[step] = seconds
        if self.progress and self.progress.step == step:
            self.usage[step] = {**self.progress.summary(), "seconds": seconds}
            self._count_cloud(self.progress)
        atomic_write_json(
            self._box().folder("records") / "metrics.json",
            {"seconds": self.metrics, "usage": self.usage},
        )

    def _count_cloud(self, progress: StepProgress) -> None:
        used = progress.summary()["cloud"]
        if self.cloud and used["requests"] and not progress.counted:
            progress.counted = True
            self.cloud.used(**used)

    @contextmanager
    def _step(self, action: str) -> Iterator[None]:
        start, running, done = ACTIONS[action]
        with self._lock:
            if self.state not in start or not self._may(action):
                raise InvalidAction(f"cannot {action} while the experiment is {self.state.value}")
            self._cancel.clear()
            previous, self.state = self.state, running
        try:
            yield
            with self._lock:
                if self._cancel.is_set():
                    raise Cancelled("cancelled")
                self.state = done or previous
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
            self._count_cloud(self.progress)
        try:
            self.log(level, message)
        except OSError:
            pass  # for example a full disk: the state below still changes
        with self._lock:
            self.error, self.state = message, state


@dataclass(frozen=True)
class _Outside:
    """Lets ``Sandbox.originals`` list files before there is a sandbox."""

    external: Source

    @property
    def source(self) -> Path:
        return self.external.folder


def _step_name(step: str, target: Target) -> str:
    return step if target.kind == LOCAL else f"{step}_{target.kind}"


def _measure(box: Sandbox) -> tuple[int, int]:
    """Return the size and number of the originals."""
    originals = box.originals().values()
    return sum(path.stat().st_size for path in originals), len(originals)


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
