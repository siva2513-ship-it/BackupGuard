"""Damages a sandbox on purpose and records exactly what was changed.

Silent faults change bytes and keep the size and modified time; visible faults
leave the traces a real overwrite or deletion would (ARCHITECTURE.md section
17.1). Simulated faults change nothing now: they happen while L3 runs, in
``worker.py``. The record returned here is the ground truth. It must never be given to
the verifier or to the timestamp checks.
"""

from __future__ import annotations

import json
import os
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..manifest import Manifest, ManifestEntry
from ..storage import long_path
from . import verification_adapter as engine
from .dataset_generator import DEFAULT_SEED, KIB
from .sandbox import LabError, Sandbox
from .worker import INTERRUPTED, PERMISSION_DENIED, SIMULATED, SOURCE_CHANGING

ZERO_BLOCK = 4 * KIB
OVERWRITE_SIZE = 64 * KIB
MAX_QUANTITY = 1000
MAX_CHANGES_LISTED = ZERO_BLOCK

SILENT = {
    "bit_flip": "One bit flipped",
    "first_byte": "First byte changed",
    "last_byte": "Last byte changed",
    "middle_byte": "Middle byte changed",
    "random_bits": "Several random bits flipped",
    "whole_chunk": "Every byte of one chunk changed",
    "chunk_boundary": "Bytes on both sides of a chunk boundary changed",
    "zero_fill": "A 4 KiB block replaced by zeros",
}
VISIBLE = {
    "truncate": "End of the stored file cut off",
    "append": "Bytes added to the stored file",
    "overwrite": "Unrelated content written over the stored file",
    "missing": "Stored file deleted",
    "stale": "Older version put back over the newest one",
    "orphan": "Unknown file added to the store",
    "source_modified": "Original edited after the backup",
    "source_deleted": "Original deleted after the backup",
    "unprotected": "New original that was never backed up",
    "manifest_tamper": "Signed manifest edited",
    "manifest_rollback": "Older signed manifest put back",
    "wrong_key": "Checked with a different signing key",
    "unreachable": "Store disconnected",
}
FAULTS = SILENT | VISIBLE | SIMULATED


class NotPossible(LabError):
    """This fault does not fit this dataset. Nothing was changed."""


@dataclass(frozen=True)
class FaultSpec:
    """``position`` is 0 to 100% of the file. ``quantity`` counts flipped bits or added bytes."""

    fault: str
    position: float = 50.0
    quantity: int = 1
    seed: int = DEFAULT_SEED
    file: str | None = None  # None: chosen by the seed

    def __post_init__(self) -> None:
        if self.fault not in FAULTS:
            raise LabError(f"unknown fault: {self.fault!r}")
        if type(self.position) not in (int, float) or not 0 <= self.position <= 100:
            raise LabError("position must be 0 to 100")
        if type(self.quantity) is not int or not 1 <= self.quantity <= MAX_QUANTITY:
            raise LabError(f"quantity must be 1 to {MAX_QUANTITY}")
        if type(self.seed) is not int or not 0 <= self.seed < 2**63:
            raise LabError("seed must be 0 or a positive number")
        if self.file is not None and not isinstance(self.file, str):
            raise LabError("file must be text")


def inject(box: Sandbox, spec: FaultSpec, back_up_again: Callable[[], None]) -> dict[str, Any]:
    """Apply one fault and return the record of it.

    ``back_up_again`` makes a second signed version; the faults that put an
    older version back need one.
    """
    rng = random.Random(f"{spec.seed}:{spec.fault}")
    manifest = engine.read_manifest(box)
    path = _choose_file(manifest, spec, rng)
    entry = manifest.files[path]
    details = _APPLY[spec.fault](_Target(box, spec, rng, entry, back_up_again))
    return {
        "experiment_id": box.experiment_id,
        "fault": spec.fault,
        "description": FAULTS[spec.fault],
        "silent": spec.fault in SILENT,
        "simulated": spec.fault in SIMULATED,
        "seed": spec.seed,
        "position": spec.position,
        "quantity": spec.quantity,
        "injected_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "file": path,
        **details,
    }


@dataclass(frozen=True)
class _Target:
    box: Sandbox
    spec: FaultSpec
    rng: random.Random
    entry: ManifestEntry
    back_up_again: Callable[[], None]

    @property
    def stored(self) -> Path:
        return self.box.file("store", _key(self.entry))

    @property
    def source(self) -> Path:
        return self.box.file("source", self.entry.path)

    @property
    def offset(self) -> int:
        """The byte that ``position`` points at."""
        return min(self.entry.size - 1, int(self.entry.size * self.spec.position / 100))

    def chunk_index(self) -> int:
        chunks = self.entry.chunks
        return next(i for i, c in enumerate(chunks) if self.offset < c["offset"] + c["length"])


def _key(entry: ManifestEntry) -> str:
    return entry.replicas[0]["key"]


def _choose_file(manifest: Manifest, spec: FaultSpec, rng: random.Random) -> str:
    if spec.fault in ("missing", "append", "orphan", "source_deleted", "unprotected",
                      "manifest_tamper", "wrong_key", "unreachable", PERMISSION_DENIED):
        smallest = 0
    else:
        smallest = spec.quantity if spec.fault == "random_bits" else 1

    def fits(entry: ManifestEntry) -> bool:
        return entry.size >= smallest and (spec.fault != "chunk_boundary" or len(entry.chunks) > 1)

    if spec.file is not None:
        if spec.file not in manifest.files:
            raise NotPossible(f"not in the backup: {spec.file!r}")
        candidates = [spec.file] if fits(manifest.files[spec.file]) else []
    else:
        candidates = sorted(path for path, entry in manifest.files.items() if fits(entry))
    if not candidates:
        need = "more than one chunk" if spec.fault == "chunk_boundary" else f"{smallest} bytes or more"
        raise NotPossible(f"{FAULTS[spec.fault]!r} needs a file with {need}")
    return rng.choice(candidates)


# Changing bytes


def _change(path: Path, edits: list[tuple[int, Callable[[bytes], bytes], int]], silent: bool) -> dict:
    """Apply ``(offset, change, length)`` edits, then read them back from disk."""
    before = os.stat(path)
    ranges, changes, total, written = [], [], 0, []
    with open(path, "r+b") as f:
        for offset, change, length in edits:
            f.seek(offset)
            original = f.read(length)
            modified = change(original)
            if len(modified) != len(original) or modified == original:
                raise LabError(f"the bytes at {offset} would not change")
            f.seek(offset)
            f.write(modified)
            written.append((offset, modified))
            ranges.append([offset, offset + len(original) - 1])
            for i, (old, new) in enumerate(zip(original, modified)):
                if old != new:
                    total += 1
                    if len(changes) < MAX_CHANGES_LISTED:
                        bits = [bit for bit in range(8) if (old ^ new) >> bit & 1]
                        changes.append(
                            {"offset": offset + i, "original": old, "modified": new, "bits": bits}
                        )
        f.flush()
        os.fsync(f.fileno())
    if silent:
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    with open(path, "rb") as f:
        for offset, modified in written:
            f.seek(offset)
            if f.read(len(modified)) != modified:
                raise LabError("the damage was not written")
    result = _describe(before, os.stat(path))
    if silent and not (result["size_unchanged"] and result["time_unchanged"]):
        raise LabError("the fault was not silent: the size or time changed")
    return {**result, "ranges": ranges, "bytes_changed": total, "changes": changes}


def _describe(before: os.stat_result | None, after: os.stat_result | None) -> dict[str, Any]:
    both = before is not None and after is not None
    return {
        "size_before": before.st_size if before else None,
        "size_after": after.st_size if after else None,
        "mtime_ns_before": before.st_mtime_ns if before else None,
        "mtime_ns_after": after.st_mtime_ns if after else None,
        "size_unchanged": both and before.st_size == after.st_size,
        "time_unchanged": both and before.st_mtime_ns == after.st_mtime_ns,
    }


def _flip(bit: int) -> Callable[[bytes], bytes]:
    return lambda data: bytes([data[0] ^ (1 << bit)])


def _flip_at(target: _Target, *offsets: int) -> dict[str, Any]:
    edits = [(offset, _flip(target.rng.randrange(8)), 1) for offset in offsets]
    return {"where": "store", "key": _key(target.entry), **_change(target.stored, edits, True)}


def _random_bits(target: _Target) -> dict[str, Any]:
    offsets = sorted(target.rng.sample(range(target.entry.size), target.spec.quantity))
    return _flip_at(target, *offsets)


def _whole_chunk(target: _Target) -> dict[str, Any]:
    chunk = target.entry.chunks[target.chunk_index()]
    invert = bytes(255 - n for n in range(256))
    edit = (chunk["offset"], lambda data: data.translate(invert), chunk["length"])
    return {"where": "store", "key": _key(target.entry), **_change(target.stored, [edit], True)}


def _chunk_boundary(target: _Target) -> dict[str, Any]:
    chunks = target.entry.chunks
    start = chunks[max(1, target.chunk_index())]["offset"]
    return _flip_at(target, start - 1, start)


def _zero_fill(target: _Target) -> dict[str, Any]:
    start = max(0, min(target.offset, target.entry.size - ZERO_BLOCK))
    edit = (start, lambda data: bytes(len(data)), ZERO_BLOCK)
    return {"where": "store", "key": _key(target.entry), **_change(target.stored, [edit], True)}


# Visible faults


def _resize(target: _Target, size: int, extra: bytes = b"") -> dict[str, Any]:
    path = target.stored
    before = os.stat(path)
    with open(path, "r+b") as f:
        f.truncate(size)
        f.seek(size)
        f.write(extra)
        f.flush()
        os.fsync(f.fileno())
    after = os.stat(path)
    if after.st_size != size + len(extra) or after.st_size == before.st_size:
        raise LabError("the size did not change as planned")
    low, high = sorted((before.st_size, after.st_size))
    return {
        "where": "store", "key": _key(target.entry), **_describe(before, after),
        "ranges": [[low, high - 1]], "bytes_changed": high - low, "changes": [],
    }


def _overwrite(target: _Target) -> dict[str, Any]:
    path = target.stored
    before = os.stat(path)
    # Another size too, as unrelated content would have.
    content = target.rng.randbytes(OVERWRITE_SIZE + (before.st_size == OVERWRITE_SIZE))
    with open(path, "r+b") as f:
        f.truncate(0)
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    if path.read_bytes() != content:
        raise LabError("the damage was not written")
    return {
        "where": "store", "key": _key(target.entry), **_describe(before, os.stat(path)),
        "ranges": [[0, max(before.st_size, len(content)) - 1]],
        "bytes_changed": max(before.st_size, len(content)), "changes": [],
    }


def _missing(target: _Target) -> dict[str, Any]:
    return {"where": "store", "key": _key(target.entry), **_delete(target.stored)}


def _delete(path: Path) -> dict[str, Any]:
    before = os.stat(path)
    os.unlink(path)
    return _describe(before, None)


def _new_file(target: _Target, folder: str, relative: str) -> dict[str, Any]:
    path = long_path(target.box.folder(folder)).joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as f:
        f.write(target.rng.randbytes(1000))
    return {"where": folder, "key": relative, **_describe(None, os.stat(path))}


def _orphan(target: _Target) -> dict[str, Any]:
    folder = f"backups/{engine.DATASET}/data/v000001"
    return {**_new_file(target, "store", f"{folder}/unexpected.bin"), "file": None}


def _unprotected(target: _Target) -> dict[str, Any]:
    name = "added-after-backup.bin"
    return {**_new_file(target, "source", name), "file": name}


def _edit_source(target: _Target) -> dict[str, Any]:
    edits = [(target.offset, _flip(target.rng.randrange(8)), 1)]
    return {"where": "source", "key": target.entry.path, **_change(target.source, edits, False)}


def _source_deleted(target: _Target) -> dict[str, Any]:
    return {"where": "source", "key": target.entry.path, **_delete(target.source)}


def _stale(target: _Target) -> dict[str, Any]:
    old = target.stored
    _edit_source(target)
    target.back_up_again()
    key = _key(engine.read_manifest(target.box).files[target.entry.path])
    newest = target.box.file("store", key)
    if key == _key(target.entry):
        raise LabError("the second backup did not store a new copy")
    before = os.stat(newest)
    with open(old, "rb") as src, open(newest, "r+b") as out:
        while block := src.read(1024 * KIB):
            out.write(block)
        out.flush()
        os.fsync(out.fileno())
    return {
        "where": "store", "key": key, "older_key": _key(target.entry),
        **_describe(before, os.stat(newest)),
    }


# Trust and connection faults


def _manifest_tamper(target: _Target) -> dict[str, Any]:
    key = _manifest_key(engine.read_manifest(target.box).manifest_version)
    path = target.box.file("store", key)
    data = path.read_bytes()
    digest = target.entry.sha256.encode()
    offset = data.index(digest)
    other = b"0" if digest[:1] != b"0" else b"1"
    changed = _change(path, [(offset, lambda _: other, 1)], False)
    json.loads(path.read_bytes())  # still readable: only the signature can show it
    # The whole manifest is affected, not only the file whose hash was edited.
    return {"where": "store", "key": key, "file": None, "edited_entry": target.entry.path, **changed}


def _manifest_rollback(target: _Target) -> dict[str, Any]:
    pointer_key = _manifest_key(None)
    old_pointer = target.box.file("store", pointer_key).read_bytes()
    _edit_source(target)
    target.back_up_again()
    key = _manifest_key(engine.read_manifest(target.box).manifest_version)
    removed = _delete(target.box.file("store", key))
    target.box.file("store", pointer_key).write_bytes(old_pointer)
    return {"where": "store", "key": key, "file": None, **removed}


def _manifest_key(version: int | None) -> str:
    name = "latest" if version is None else f"v{version:06}"
    return f"backups/{engine.DATASET}/manifests/{name}.json"


def _wrong_key(target: _Target) -> dict[str, Any]:
    target.box.replace_key()
    return {"where": "key", "key": None, "file": None}


def _unreachable(target: _Target) -> dict[str, Any]:
    os.rename(target.box.folder("store"), target.box.path / "store-disconnected")
    return {"where": "store", "key": None, "file": None}


def _during_check(where: str) -> Callable[[_Target], dict[str, Any]]:
    def describe(target: _Target) -> dict[str, Any]:
        key = target.entry.path if where == "source" else _key(target.entry)
        return {"where": where, "key": key}

    return describe


_APPLY: dict[str, Callable[[_Target], dict[str, Any]]] = {
    "bit_flip": lambda t: _flip_at(t, t.offset),
    "first_byte": lambda t: _flip_at(t, 0),
    "last_byte": lambda t: _flip_at(t, t.entry.size - 1),
    "middle_byte": lambda t: _flip_at(t, t.entry.size // 2),
    "random_bits": _random_bits,
    "whole_chunk": _whole_chunk,
    "chunk_boundary": _chunk_boundary,
    "zero_fill": _zero_fill,
    "truncate": lambda t: _resize(t, t.offset),
    "append": lambda t: _resize(t, t.entry.size, t.rng.randbytes(t.spec.quantity)),
    "overwrite": _overwrite,
    "missing": _missing,
    "stale": _stale,
    "orphan": _orphan,
    "source_modified": _edit_source,
    "source_deleted": _source_deleted,
    "unprotected": _unprotected,
    "manifest_tamper": _manifest_tamper,
    "manifest_rollback": _manifest_rollback,
    "wrong_key": _wrong_key,
    "unreachable": _unreachable,
    PERMISSION_DENIED: _during_check("store"),
    INTERRUPTED: _during_check("store"),
    SOURCE_CHANGING: _during_check("source"),
}
