"""What the page is allowed to see of an experiment.

Long lists are cut to a size a browser can show; the numbers beside them are
always the full ones. The signing key is never included.
"""

from __future__ import annotations

import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ...hashing import sha256_file
from ...status import VERIFIED
from ..experiment import Experiment, InvalidAction, State
from ..fault_injector import NotPossible
from ..sandbox import SandboxError
from .visitors import Visitor

MAX_FILES_LISTED = 200
MAX_FINDINGS = 100
MAX_CHANGES = 32

UNVERIFIED = "UNVERIFIED"  # shown until L3 has given its answer


def snapshot(visitor: Visitor) -> dict[str, Any]:
    exp = visitor.experiment
    box, summary, manifest = exp.box, exp.backup_summary, exp.manifest
    return {
        "state": exp.state.value,
        "allowed": visitor.allowed(),
        "message": visitor.message,
        "experiment_id": box.experiment_id if box else None,
        "dataset": exp.dataset,
        "backup": {k: v for k, v in summary.items() if k != "sha256"} if summary else None,
        "files": sorted(manifest.files)[:MAX_FILES_LISTED] if manifest else [],
        "fault": _fault(exp.fault),
        "result": _result(exp.result),
        "seconds": dict(exp.metrics),
    }


def file_name(exp: Experiment, number: int | None) -> str | None:
    """Return the file at ``number`` in the list the page was given (UI-10)."""
    if number is None:
        return None
    files = sorted(exp.manifest.files)[:MAX_FILES_LISTED] if exp.manifest else []
    if not 0 <= number < len(files):
        raise NotPossible("no such file in this backup")
    return files[number]


def compare(visitor: Visitor, number: int | None) -> dict[str, Any]:
    """Describe one file in the source, the manifest and the store."""
    with visitor.lock:
        exp = visitor.experiment
        if visitor.busy or exp.box is None or exp.manifest is None:
            raise InvalidAction("there is no backup to compare now")
        path = file_name(exp, number)
        if path is None:
            damaged = exp.fault["file"] if exp.fault else None
            path = damaged if damaged in exp.manifest.files else sorted(exp.manifest.files)[0]
        entry = exp.manifest.files[path]
        done = exp.state == State.COMPLETED and exp.result is not None
        findings = [f for f in exp.result["l3"]["findings"] if f["file"] == path] if done else []
        # L3 gives the stored copy's key only in findings about that copy.
        about_copy = [f["status"] for f in findings if f.get("key")]
        about_source = [f["status"] for f in findings if not f.get("key")]
        return {
            "file": path,
            "source": {**_describe(exp, "source", path, True), "l3": about_source},
            "manifest": {
                "version": exp.manifest.manifest_version,
                "size": entry.size,
                "modified": _time(entry.mtime_ns),
                "sha256": entry.sha256,
                "chunks": len(entry.chunks),
                "algorithm": entry.chunking_algorithm,
                "trust": exp.result["l3"]["manifest_trust"] if done else UNVERIFIED,
            },
            "stored": {
                # The hash would give the answer away before L3 has run.
                **_describe(exp, "store", entry.replicas[0]["key"], done),
                "l3": (about_copy or ["no result"]) if done else [UNVERIFIED],
            },
        }


def _describe(exp: Experiment, folder: str, relative: str, with_hash: bool) -> dict[str, Any]:
    try:
        path: Path = exp.box.file(folder, relative)
        st = os.stat(path)
        digest = sha256_file(path) if with_hash else None
    except (SandboxError, OSError):
        return {"found": False}
    return {"found": True, "size": st.st_size, "modified": _time(st.st_mtime_ns), "sha256": digest}


def _fault(fault: dict[str, Any] | None) -> dict[str, Any] | None:
    if fault is None:
        return None
    shown = {**fault, "changes": fault.get("changes", [])[:MAX_CHANGES]}
    shown["ranges"] = fault.get("ranges", [])[:MAX_CHANGES]
    # Nanoseconds are too large for JavaScript numbers.
    for name in ("mtime_ns_before", "mtime_ns_after"):
        value = shown.pop(name, None)
        shown[name.replace("mtime_ns", "modified")] = None if value is None else _time(value)
    return shown


def _result(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if result is None:
        return None
    findings = result["l3"]["findings"]
    problems = [f for f in findings if f["status"] != VERIFIED]
    score = result["score"]
    return {
        "baselines": [
            {**b, "problems": b["problems"][:MAX_FINDINGS], "problem_count": len(b["problems"])}
            for b in result["baselines"]
        ],
        "l3": {
            **{k: v for k, v in result["l3"].items() if k != "findings"},
            "counts": dict(sorted(Counter(f["status"] for f in findings).items())),
            "problems": problems[:MAX_FINDINGS],
            "problem_count": len(problems),
        },
        "score": {**score, "false_alarms": len(score["false_alarms"])},
    }


def _time(ns: int) -> str:
    """UTC time with all the digits, so that equal times look equal."""
    seconds, rest = divmod(ns, 10**9)
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return f"{moment:%Y-%m-%d %H:%M:%S}.{rest:09} UTC"
