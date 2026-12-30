"""The chunk map: every chunk of the backup and what L3 said about it.

A chunk is "matched" only if L3 finished reading its file and compared its
hash. Until then it is "pending", and if L3 could not compare it, "unable".
Chunks are numbered through the whole backup, in the manifest's file order.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from itertools import accumulate, groupby
from typing import Any

from ...manifest import Manifest
from ...status import CONTENT_MISMATCH, CORRUPTED, VERIFIED
from ..experiment import Experiment, InvalidAction, State
from ..fault_injector import NotPossible
from ..sandbox import SandboxError
from ..scoring import damaged_chunks
from .visitors import Visitor

PENDING, MATCHED, MISMATCH, UNABLE = "pending", "matched", "mismatch", "unable"


def chunk_map(visitor: Visitor) -> dict[str, Any]:
    """Return the state of every chunk, as ``[state, how many]`` runs."""
    exp, manifest = _ready(visitor)
    names, starts = _layout(manifest)
    reported = _reported(exp)
    states: list[str] = []
    for name in names:
        states += _states(reported, name, len(manifest.files[name].chunks))
    return {
        "total": len(states),
        "files": len(names),
        "runs": [[state, sum(1 for _ in run)] for state, run in groupby(states)],
        # What the Lab damaged. L3 is not told; the page draws it separately.
        "injected": _injected(exp, manifest, names, starts),
    }


def chunk(visitor: Visitor, number: int) -> dict[str, Any]:
    """Describe one chunk. Its present hash is calculated only after the check."""
    with visitor.lock:
        exp, manifest = _ready(visitor)
        names, starts = _layout(manifest)
        if not 0 <= number < starts[-1]:
            raise NotPossible("no such chunk in this backup")
        position = bisect_right(starts, number) - 1
        name = names[position]
        entry = manifest.files[name]
        index = number - starts[position]
        recorded = entry.chunks[index]
        reported = _reported(exp)
        return {
            "number": number,
            "file": name,
            "chunk": index,
            "chunks_in_file": len(entry.chunks),
            "first_byte": recorded["offset"],
            "last_byte": recorded["offset"] + recorded["length"] - 1,
            "length": recorded["length"],
            "expected_sha256": recorded["sha256"],
            "actual_sha256": None if reported is None else _hash_now(exp, entry, recorded),
            "state": _states(reported, name, len(entry.chunks))[index],
            "file_status": None if reported is None else _status(reported, name),
            "injected": number in _injected(exp, manifest, names, starts),
        }


def _ready(visitor: Visitor) -> tuple[Experiment, Manifest]:
    exp = visitor.experiment
    manifest = exp.manifest
    # During a backup the manifest may be replaced; during a check it stays.
    if manifest is None or exp.state in (State.BACKING_UP, State.INJECTING):
        raise InvalidAction("there is no backup to show now")
    return exp, manifest


def _layout(manifest: Manifest) -> tuple[list[str], list[int]]:
    """Return the files with chunks and the number of each one's first chunk.

    An empty file has no chunks. The last number is the total.
    """
    names = [name for name, entry in manifest.files.items() if entry.chunks]
    counts = (len(manifest.files[name].chunks) for name in names)
    return names, list(accumulate(counts, initial=0))


def _reported(exp: Experiment) -> dict[str, dict[str, Any]] | None:
    """Return L3's finding about each stored copy, or None before it has run."""
    if exp.state != State.COMPLETED or exp.result is None:
        return None
    # Only findings about a stored copy have a key.
    return {f["file"]: f for f in exp.result["l3"]["findings"] if f.get("key") and f["file"]}


def _states(reported: dict[str, dict[str, Any]] | None, name: str, count: int) -> list[str]:
    if reported is None:
        return [PENDING] * count
    finding = reported.get(name)
    if finding is None:
        return [UNABLE] * count
    if finding["status"] == VERIFIED:
        return [MATCHED] * count
    # L3 fills in the observed version only after reading the whole copy. For
    # these two statuses it then lists every chunk that does not match.
    read = finding.get("observed_version_id") is not None
    if finding["status"] not in (CORRUPTED, CONTENT_MISMATCH) or not read:
        return [UNABLE] * count
    states = [MATCHED] * count
    for index in (finding["chunk_id"] or "").split(","):
        if index:
            states[int(index)] = MISMATCH
    return states


def _status(reported: dict[str, dict[str, Any]], name: str) -> str:
    return reported[name]["status"] if name in reported else "no result"


def _injected(
    exp: Experiment, manifest: Manifest, names: list[str], starts: list[int]
) -> list[int]:
    if exp.fault is None or exp.fault["file"] not in names:
        return []
    first = starts[names.index(exp.fault["file"])]
    return [first + n for n in damaged_chunks(exp.fault, manifest) or []]


def _hash_now(exp: Experiment, entry: Any, recorded: dict[str, Any]) -> str | None:
    """Hash the stored bytes of one chunk; None if they cannot all be read."""
    try:
        path = exp.box.file("store", entry.replicas[0]["key"])
        with open(path, "rb") as f:
            f.seek(recorded["offset"])
            data = f.read(recorded["length"])  # at most 4 MiB
    except (SandboxError, OSError):
        return None
    return hashlib.sha256(data).hexdigest() if len(data) == recorded["length"] else None
