"""The chunk map: every chunk of the backup and what L3 said about it.

A chunk is "matched" only if L3 finished reading its file and compared its
hash. Until then it is "pending", or "reading" once L3 has read bytes of it,
and if L3 could not compare it, "unable".
Chunks are numbered through the whole backup, in the manifest's file order.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import accumulate, groupby
from typing import Any

from ...manifest import Manifest, ManifestEntry
from ...status import CONTENT_MISMATCH, CORRUPTED, VERIFIED
from ..content import Content
from ..experiment import Experiment, InvalidAction, State
from ..fault_injector import NotPossible
from ..sandbox import LabError
from ..scoring import damaged_chunks
from ..workspace import Workspace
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
    # What the Lab damaged. L3 is not told; the page draws it separately.
    return _map(manifest, _seen(exp, replica), _injected(exp, manifest, *_layout(manifest), replica),
                replica)


def _map(manifest: Manifest, seen: _Seen, injected: list[int], replica: str) -> dict[str, Any]:
    names, _ = _layout(manifest)
    states: list[str] = []
    for name in names:
        states += _states(seen, name, manifest.files[name])
    return {
        "total": len(states),
        "files": len(names),
        "runs": [[state, sum(1 for _ in run)] for state, run in groupby(states)],
        "injected": injected,
        "replica": replica,
    }


def chunk_sizes(visitor: Visitor, replica: str | None = None) -> dict[str, Any]:
    """Return the files and the length of every chunk, which do not change."""
    _, manifest, replica = _ready(visitor, replica)
    return _sizes(manifest, replica)


def _sizes(manifest: Manifest, replica: str) -> dict[str, Any]:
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
        injected = number in _injected(exp, manifest, *_layout(manifest), replica)
        return _describe(manifest, _seen(exp, replica), number, injected, replica, exp.open)


def _describe(
    manifest: Manifest, seen: _Seen, number: int, injected: bool, replica: str,
    open_copy: Callable[[str, str], Content],
) -> dict[str, Any]:
    names, starts = _layout(manifest)
    if not 0 <= number < starts[-1]:
        raise NotPossible("no such chunk in this backup")
    position = bisect_right(starts, number) - 1
    name = names[position]
    entry = manifest.files[name]
    index = number - starts[position]
    recorded = entry.chunks[index]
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
        "actual_sha256": _hash_now(open_copy, name, recorded, replica) if known else None,
        "state": _states(seen, name, entry)[index],
        "file_status": _status(seen, name) if known else None,
        "injected": injected,
        "replica": replica,
    }


# The same for a lasting backup, from the newest audit of its newest version


def _kept(workspace: Workspace, dataset: str, kind: str) -> tuple[Manifest, _Seen, str | None]:
    chain = workspace.chain(dataset, kind)
    if not chain:
        raise LabError("there is no such backup")
    manifest, audits = chain[-1], workspace.audits(dataset, kind)
    if not audits or audits[0]["manifest_version"] != manifest.manifest_version:
        return manifest, _Seen(), None
    audit = workspace.audit(dataset, kind, audits[0]["id"])
    found = {f["file"]: f for f in audit["findings"] if f["key"] and f["file"]}
    return manifest, _Seen(found, finished=True), audit["started"]


def kept_map(workspace: Workspace, dataset: str, kind: str) -> dict[str, Any]:
    manifest, seen, checked = _kept(workspace, dataset, kind)
    return {**_map(manifest, seen, [], kind), "checked": checked,
            "version": manifest.manifest_version}


def kept_sizes(workspace: Workspace, dataset: str, kind: str) -> dict[str, Any]:
    return _sizes(_kept(workspace, dataset, kind)[0], kind)


def kept_chunk(workspace: Workspace, dataset: str, kind: str, number: int) -> dict[str, Any]:
    manifest, seen, _ = _kept(workspace, dataset, kind)
    return _describe(manifest, seen, number, False, kind,
                     lambda name, replica: workspace.open(dataset, name, replica))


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
    if result is not None and state in (State.COMPLETED, State.CHECKING_TIMESTAMPS):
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


def _hash_now(
    open_copy: Callable[[str, str], Content], name: str, recorded: dict[str, Any], replica: str
) -> str | None:
    """Hash the stored bytes of one chunk; None if they cannot all be read."""
    try:
        copy = open_copy(name, replica)
        data = copy.read(recorded["offset"], recorded["length"])  # at most 4 MiB
    except LabError:
        return None
    return hashlib.sha256(data).hexdigest() if len(data) == recorded["length"] else None
