"""What the page is allowed to see of an experiment.

Long lists are cut to a size a browser can show; the numbers beside them are
always the full ones. The signing key is never included, and the folder of the
experiment is shown as ``<sandbox>`` so the page does not reveal the server's paths.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ...hashing import sha256_file
from ...manifest import ManifestEntry
from ...status import VERIFIED
from ...storage import StoreError, long_path
from ..cloud import hide_identity
from ..edge_cases import CASES
from ..experiment import RUNNING, Experiment, InvalidAction, State
from ..cloud_store import READ_FAULT, STORED_FAULT
from ..fault_injector import CLOUD_ONLY, FAULTS, FaultSpec, NotPossible, why_not
from ..sandbox import LabError, SandboxError, require_space
from ..scoring import baseline_outcome
from ..stress import WORKLOADS
from ..verification_adapter import LOCAL, S3, Target
from .settings import Settings
from .visitors import Visitor

MAX_FILES_LISTED = 200
MAX_FINDINGS = 100
MAX_CHANGES = 32

HASH_ON_DEMAND = 512 * 1024**2  # larger files would make the page wait

UNVERIFIED = "UNVERIFIED"  # shown until L3 has given its answer


def snapshot(visitor: Visitor) -> dict[str, Any]:
    exp = visitor.experiment
    state, allowed = _state_and_allowed(visitor)
    box, summary, manifest = exp.box, exp.backup_summary, exp.manifest
    return {
        "state": state.value,
        "allowed": allowed,
        "message": hide_path(exp, visitor.message) if visitor.message else None,
        "running_job": visitor.running_job,
        "experiment_id": box.experiment_id if box else None,
        "dataset": exp.dataset,
        "replicas": [t.kind for t in exp.targets],
        "bucket": next((t.location for t in exp.targets if t.kind == S3), None),
        "backup": {k: v for k, v in summary.items() if k != "sha256"} if summary else None,
        "files": sorted(manifest.files)[:MAX_FILES_LISTED] if manifest else [],
        "fault": _fault(exp.fault),
        "result": _result(exp),
        "timestamps": _timestamps(exp),
        "healthy_check": exp.healthy_check,
        "seconds": dict(exp.metrics),
        "usage": dict(exp.usage),
    }


LOW_DISK, HIGH_MEMORY = 5 * 1024**3, 0.92


def status(visitor: Visitor, settings: Settings, workspace: Any, monitor: Any) -> dict[str, Any]:
    """The line at the top of every page."""
    exp, warnings = visitor.experiment, []
    folder = workspace.folder if workspace else settings.root or tempfile.gettempdir()
    free = shutil.disk_usage(folder).free
    if free < LOW_DISK:
        warnings.append(f"only {free / 1024**3:.1f} GiB of disk space left")
    if monitor.samples and monitor.samples[-1]["system_memory"] > HIGH_MEMORY * monitor.memory_total:
        warnings.append("almost all memory is in use")
    jobs = [visitor.running_job] if visitor.running_job else []
    if exp.state in RUNNING:
        jobs.append(exp.state.value.lower().replace("_", " "))
    library = visitor.library.current if visitor.library and visitor.library.running else None
    dataset = exp.dataset or {}
    shown = {
        "dataset": library["name"] if library else
        dataset.get("name") or (f"synthetic, {dataset['kind']}" if dataset.get("kind") else None),
        "backend": [t.kind for t in exp.targets], "jobs": jobs, "warnings": warnings,
        "cloud": None, "notices": [],
    }
    if workspace:
        config, test = workspace.cloud.config, workspace.cloud.last_test
        shown["cloud"] = {"bucket": config.bucket, "enabled": config.enabled,
                          "connected": test["connected"] if test else None}
        shown["notices"] = workspace.activity.newest(30)
    return shown


def _timestamps(exp: Experiment) -> dict[str, Any] | None:
    """The timestamp checks that were run on their own, for the page."""
    if exp.timestamps is None:
        return None
    shown = {}
    for kind, checks in exp.timestamps.items():
        fault = exp.fault
        if fault and fault["replica"] not in (None, kind):
            fault = None
        shown[kind] = [
            {**b, "problems": b["problems"][:MAX_FINDINGS], "problem_count": len(b["problems"]),
             "outcome": baseline_outcome(b["verdict"], fault)}
            for b in checks
        ]
    return shown


def _state_and_allowed(visitor: Visitor) -> tuple[State, list[str]]:
    """Read both again if a step ended in between, so that they belong together."""
    while True:
        state = visitor.experiment.state
        allowed = visitor.allowed()
        if visitor.experiment.state == state:
            return state, allowed


def edge_cases(visitor: Visitor) -> dict[str, Any]:
    """Every edge case with the result of its last run, if there is one."""
    suite, shown = visitor.suite, []
    running = suite.running  # first: when it is False, the results are final
    for case in CASES:
        state, result = suite.state(case), suite.result(case.number)
        shown.append({
            "number": case.number,
            "id": case.id,
            "group": case.group,
            "title": case.title,
            "description": case.description,
            "simulated": case.simulated,
            "expected": case.expected,
            "state": state,
            "actual": result.actual if result else None,
            "seconds": result.seconds if result else None,
            "l3_seconds": result.l3_seconds if result else None,
        })
    return {"running": running, "busy": visitor.busy, "cases": shown}


def stress(visitor: Visitor, settings: Settings) -> dict[str, Any]:
    """The workloads, which of them may run here, and the finished runs."""
    busy, job = visitor.busy, visitor.stress
    live, workloads = job.live(), []
    for w in () if busy else WORKLOADS:  # the page keeps the list it has
        try:
            settings.check(w.dataset)
            require_space(w.space_needed, settings.root)
            problem = None
        except LabError as exc:
            problem = str(exc)
        workloads.append({
            "id": w.id, "name": w.name, "files": w.files, "bytes": w.dataset.total_size,
            "space_needed": w.space_needed, "problem": problem,
        })
    return {"busy": busy, "running": job.running, "live": live, "runs": job.runs,
            "workloads": workloads or None}


def faults(exp: Experiment) -> dict[str, Any]:
    """Say for each replica and cloud method why a fault cannot be used now."""
    kinds = [t.kind for t in exp.targets]
    ways = [(k, m) for k in kinds for m in ((READ_FAULT, STORED_FAULT) if k == S3 else (READ_FAULT,))]
    return {"ways": [
        {"replica": kind, "method": method if kind == S3 else None, "refused": {
            name: reason for name in FAULTS | CLOUD_ONLY
            if (reason := why_not(exp.box, kinds, FaultSpec(name, replica=kind, method=method)))
        }}
        for kind, method in ways
    ]}


def file_name(exp: Experiment, number: int | None) -> str | None:
    """Return the file at ``number`` in the list the page was given (UI-10)."""
    if number is None:
        return None
    files = sorted(exp.manifest.files) if exp.manifest else []
    if not 0 <= number < len(files):
        raise NotPossible("no such file in this backup")
    return files[number]


def compare(visitor: Visitor, number: int | None, replica: str | None = None) -> dict[str, Any]:
    """Describe one file in the source, the manifest and the store."""
    with visitor.lock:
        exp = visitor.experiment
        if visitor.busy or exp.box is None or exp.manifest is None:
            raise InvalidAction("there is no backup to compare now")
        path = file_name(exp, number)
        if path is None:
            damaged = exp.fault["file"] if exp.fault else None
            path = damaged if damaged in exp.manifest.files else sorted(exp.manifest.files)[0]
        target = exp.target(replica or (exp.fault or {}).get("replica"))
        manifest = exp.manifests[target.kind]
        entry = manifest.files[path]
        done = exp.result is not None
        checked = _replica(exp, target.kind) if done else None
        findings = [f for f in checked["l3"]["findings"] if f["file"] == path] if done else []
        # L3 gives the stored copy's key only in findings about that copy.
        about_copy = [f["status"] for f in findings if f.get("key")]
        about_source = [f["status"] for f in findings if not f.get("key")]
        return {
            "file": path,
            "replica": target.kind,
            "source": {**_describe_original(exp, path), "l3": about_source},
            "manifest": {
                "version": manifest.manifest_version,
                "size": entry.size,
                "modified": _time(entry.mtime_ns),
                "sha256": entry.sha256,
                "chunks": len(entry.chunks),
                "algorithm": entry.chunking_algorithm,
                "trust": checked["l3"]["manifest_trust"] if done else UNVERIFIED,
            },
            "stored": {
                # The hash would give the answer away before L3 has run.
                **(_describe_local(exp, entry.replicas[0]["key"], done) if target.kind == LOCAL
                   else _describe_cloud(exp, target, entry, done)),
                "l3": (about_copy or ["no result"]) if done else [UNVERIFIED],
            },
        }


def _replica(exp: Experiment, kind: str) -> dict[str, Any]:
    return next(r for r in exp.result["replicas"] if r["kind"] == kind)


def _describe_original(exp: Experiment, name: str) -> dict[str, Any]:
    size = exp.manifest.files[name].size
    return _describe(long_path(exp.box.source) / name, size <= HASH_ON_DEMAND)


def _describe_local(exp: Experiment, key: str, with_hash: bool) -> dict[str, Any]:
    try:
        path = exp.box.file("store", key)
    except SandboxError:
        return {"found": False}
    return _describe(path, with_hash and os.stat(path).st_size <= HASH_ON_DEMAND)


def _describe_cloud(
    exp: Experiment, target: Target, entry: ManifestEntry, done: bool
) -> dict[str, Any]:
    """Describe the object as S3 does. Its content is not downloaded again for this."""
    replica, fault = entry.replicas[0], (exp.fault or {}).get("cloud_fault") or {}
    key = replica["key"]
    if done and fault.get("key") == key:
        key = fault.get("variant_key", key)
    try:
        found = exp.cloud.store().head(key)
    except (StoreError, LabError):
        return {"found": False}
    if found is None:
        return {"found": False}
    return {
        "found": True, "size": found.size, "sha256": None,
        "modified": _time(int(found.last_modified.timestamp()) * 10**9),
        "bucket": exp.cloud.config.bucket, "key": key,
        "expected_version": replica["version_id"], "observed_version": found.version_id,
    }


def _describe(path: Path, with_hash: bool) -> dict[str, Any]:
    try:
        st = os.stat(path)
        digest = sha256_file(path) if with_hash else None
    except OSError:
        return {"found": False}
    return {"found": True, "size": st.st_size, "modified": _time(st.st_mtime_ns), "sha256": digest}


def _fault(fault: dict[str, Any] | None) -> dict[str, Any] | None:
    if fault is None:
        return None
    shown = {**fault, "changes": fault.get("changes", [])[:MAX_CHANGES]}
    changes = fault.get("changes", [])
    whole = len(changes) == fault.get("bytes_changed")
    shown["bits_changed"] = sum(len(c["bits"]) for c in changes) if changes and whole else None
    shown["ranges"] = fault.get("ranges", [])[:MAX_CHANGES]
    shown.pop("cloud_fault", None)  # it can hold megabytes
    # Nanoseconds are too large for JavaScript numbers.
    for name in ("mtime_ns_before", "mtime_ns_after"):
        value = shown.pop(name, None)
        shown[name.replace("mtime_ns", "modified")] = None if value is None else _time(value)
    return shown


def hide_path(exp: Experiment, text: str) -> str:
    if exp.box:
        text = text.replace(str(exp.box.path), "<sandbox>")
        if exp.box.external:
            text = text.replace(str(exp.box.external.folder), "<your files>")
    return hide_identity(text)


def _result(exp: Experiment) -> dict[str, Any] | None:
    result = exp.result
    if result is None:
        return None
    main = _replica(exp, result["replica"])
    return {
        "replica": result["replica"], "healthy": result["healthy"],
        "replicas": [_checked(exp, replica) for replica in result["replicas"]],
        **_checked(exp, main),
    }


def _checked(exp: Experiment, result: dict[str, Any]) -> dict[str, Any]:
    fault, findings = exp.fault, result["l3"]["findings"]
    if fault and fault["replica"] not in (None, result["kind"]):
        fault = None
    problems = [f for f in findings if f["status"] != VERIFIED]
    score = result["score"]
    return {
        **{name: result[name] for name in ("kind", "healthy", "location", "dataset")},
        "baselines": [
            {
                **b,
                "problems": b["problems"][:MAX_FINDINGS],
                "problem_count": len(b["problems"]),
                "outcome": baseline_outcome(b["verdict"], fault),
            }
            for b in result["baselines"]
        ],
        "l3": {
            **{k: v for k, v in result["l3"].items() if k != "findings"},
            "counts": dict(sorted(Counter(f["status"] for f in findings).items())),
            "problems": [
                {k: hide_path(exp, v) if isinstance(v, str) else v for k, v in f.items()}
                for f in problems[:MAX_FINDINGS]
            ],
            "problem_count": len(problems),
        },
        "score": {**score, "false_alarms": len(score["false_alarms"])},
    }


def _time(ns: int) -> str:
    """UTC time with all the digits, so that equal times look equal."""
    seconds, rest = divmod(ns, 10**9)
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return f"{moment:%Y-%m-%d %H:%M:%S}.{rest:09} UTC"
