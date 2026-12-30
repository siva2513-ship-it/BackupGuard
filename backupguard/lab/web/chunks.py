"""The chunk map: every chunk of the backup and what L3 said about it.

A chunk is "matched" only if L3 finished reading its file and compared its
hash. Until then it is "pending", or "reading" once L3 has read bytes of it,
and if L3 could not compare it, "unable".
Chunks are numbered through the whole backup, in the manifest's file order.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from dataclasses import dataclass, field
from itertools import accumulate, groupby
from typing import Any

from ...manifest import Manifest, ManifestEntry
from ...status import CONTENT_MISMATCH, CORRUPTED, VERIFIED
from ..experiment import Experiment, InvalidAction, State
from ..fault_injector import NotPossible
from ..sandbox import LabError
from ..scoring import damaged_chunks
from .visitors import Visitor

PENDING, READING = "pending", "reading"
MATCHED, MISMATCH, UNABLE = "matched", "mismatch", "unable"


@dataclass(frozen=True)
class _Seen:
    """What L3 has said so far."""

    findings: dict[str, dict[str, Any]] = field(default_factory=dict)  # by file
    offsets: dict[str, int] = field(default_factory=dict)  # bytes read, by stored copy
    finished: bool = False

    def knows(self, name: str) -> bool:
        return self.finished or name in self.findings


def chunk_map(visitor: Visitor, replica: str | None = None) -> dict[str, Any]:
    """Return the state of every chunk, as ``[state, how many]`` runs."""
    exp, manifest, replica = _ready(visitor, replica)
    names, starts = _layout(manifest)
    seen = _seen(exp, replica)
    states: list[str] = []
    for name in names:
        states += _states(seen, name, manifest.files[name])
    return {
        "total": len(states),
        "files": len(names),
        "runs": [[state, sum(1 for _ in run)] for state, run in groupby(states)],
        # What the Lab damaged. L3 is not told; the page draws it separately.
        "injected": _injected(exp, manifest, names, starts, replica),
        "replica": replica,
    }


def chunk_sizes(visitor: Visitor, replica: str | None = None) -> dict[str, Any]:
    """Return the files and the length of every chunk, which do not change."""
    _, manifest, replica = _ready(visitor, replica)
    names, starts = _layout(manifest)
    return {
        "replica": replica,
        "files": [
            {"file": name, "first": first, "size": manifest.files[name].size}
            for name, first in zip(names, starts)
        ],
        "lengths": [c["length"] for name in names for c in manifest.files[name].chunks],
    }


def chunk(visitor: Visitor, number: int, replica: str | None = None) -> dict[str, Any]:
    """Describe one chunk. Its present hash is calculated only after L3 has judged it."""
    with visitor.lock:
        exp, manifest, replica = _ready(visitor, replica)
        names, starts = _layout(manifest)
        if not 0 <= number < starts[-1]:
            raise NotPossible("no such chunk in this backup")
        position = bisect_right(starts, number) - 1
        name = names[position]
        entry = manifest.files[name]
        index = number - starts[position]
        recorded = entry.chunks[index]
        seen = _seen(exp, replica)
        known = seen.knows(name)
        return {
            "number": number,
            "file": name,
            "chunk": index,
            "chunks_in_file": len(entry.chunks),
            "first_byte": recorded["offset"],
            "last_byte": recorded["offset"] + recorded["length"] - 1,
            "length": recorded["length"],
            "expected_sha256": recorded["sha256"],
            "actual_sha256": _hash_now(exp, name, recorded, replica) if known else None,
            "state": _states(seen, name, entry)[index],
            "file_status": _status(seen, name) if known else None,
            "injected": number in _injected(exp, manifest, names, starts, replica),
            "replica": replica,
        }


def _ready(visitor: Visitor, replica: str | None) -> tuple[Experiment, Manifest, str]:
    """Return the experiment and one replica: the damaged one unless it is named."""
    exp = visitor.experiment
    kinds = [t.kind for t in exp.targets]
    if replica is None:
        damaged = (exp.fault or {}).get("replica")
        replica = damaged or (kinds[0] if kinds else None)
    manifest = exp.manifests.get(replica)
    # During a backup the manifest may be replaced; during a check it stays.
    if manifest is None or exp.state in (State.BACKING_UP, State.INJECTING):
        raise InvalidAction("there is no backup to show now")
    return exp, manifest, replica


def _layout(manifest: Manifest) -> tuple[list[str], list[int]]:
    """Return the files with chunks and the number of each one's first chunk.

    An empty file has no chunks. The last number is the total.
    """
    names = [name for name, entry in manifest.files.items() if entry.chunks]
    counts = (len(manifest.files[name].chunks) for name in names)
    return names, list(accumulate(counts, initial=0))


def _seen(exp: Experiment, replica: str) -> _Seen:
    state, progress, result = exp.state, exp.checks.get(replica), exp.result
    if state == State.COMPLETED and result is not None:
        # Only findings about a stored copy have a key.
        (checked,) = (r for r in result["replicas"] if r["kind"] == replica)
        found = {f["file"]: f for f in checked["l3"]["findings"] if f.get("key") and f["file"]}
        return _Seen(found, finished=True)
    # The clean control is also an L3 check, but not the one shown here.
    if progress is None:
        return _Seen()
    findings, offsets = progress.live()
    # If the check was stopped, nothing is being read any more.
    return _Seen(findings, offsets if state == State.VERIFYING else {})


def _states(seen: _Seen, name: str, entry: ManifestEntry) -> list[str]:
    count = len(entry.chunks)
    finding = seen.findings.get(name)
    if finding is None:
        if seen.finished:
            return [UNABLE] * count
        read = seen.offsets.get(entry.replicas[0]["key"], 0)
        return [READING if c["offset"] < read else PENDING for c in entry.chunks]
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


def _status(seen: _Seen, name: str) -> str:
    return seen.findings[name]["status"] if name in seen.findings else "no result"


def _injected(
    exp: Experiment, manifest: Manifest, names: list[str], starts: list[int], replica: str
) -> list[int]:
    if exp.fault is None or exp.fault["file"] not in names or exp.fault["replica"] != replica:
        return []
    first = starts[names.index(exp.fault["file"])]
    return [first + n for n in damaged_chunks(exp.fault, manifest) or []]


def _hash_now(exp: Experiment, name: str, recorded: dict[str, Any], replica: str) -> str | None:
    """Hash the stored bytes of one chunk; None if they cannot all be read."""
    try:
        copy = exp.open(name, replica)
        data = copy.read(recorded["offset"], recorded["length"])  # at most 4 MiB
    except LabError:
        return None
    return hashlib.sha256(data).hexdigest() if len(data) == recorded["length"] else None
