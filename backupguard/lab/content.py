"""Reads parts of an original or of a stored copy, for previews and comparisons.

Nothing here decides whether a file is healthy: that is L3's job. Reads are
bounded by the caller and never load a whole file.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..manifest import ManifestEntry
from ..storage import Store, StoreError, long_path
from .cloud_store import READ_FAULT, STORED_FAULT, apply_edits, read_edits
from .sandbox import LabError


@dataclass(frozen=True)
class Content:
    size: int
    read: Callable[[int, int], bytes]  # (offset, length); fewer bytes at the end
    path: Path | None = None  # if it is an ordinary file


def open_file(path: Path) -> Content:
    path = long_path(path)
    try:
        size = os.stat(path).st_size
    except OSError as exc:
        raise LabError("this file is not there now") from exc

    def read(offset: int, length: int) -> bytes:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                return f.read(length)
        except OSError as exc:
            raise LabError("this file cannot be read now") from exc

    return Content(size, read, path)


def open_copy(
    store: Store, entry: ManifestEntry, cloud_fault: dict[str, Any] | None = None
) -> Content:
    """Open an S3 copy as the verifier sees it, with the Lab's fault if it has one."""
    replica = entry.replicas[0]
    key, version = replica["key"], replica["version_id"]
    fault = cloud_fault if cloud_fault and cloud_fault["key"] == key else {"kind": None}
    if fault["kind"] == STORED_FAULT:
        key, version = fault["variant_key"], fault["variant_version"]
    edits = read_edits(fault) if fault["kind"] == READ_FAULT else []
    try:
        found = store.head(key)
    except StoreError as exc:
        raise LabError("S3 could not be asked about this file") from exc
    if found is None:
        raise LabError("this object is not in the bucket")

    def read(offset: int, length: int) -> bytes:
        length = min(length, found.size - offset)
        if length <= 0:
            return b""
        try:
            data = store.get_range(key, offset, length, version)
        except StoreError as exc:
            raise LabError("this object could not be read from S3") from exc
        return apply_edits(data, offset, edits)

    return Content(found.size, read)


def next_difference(
    a: Content, b: Content, start: int, budget: int, block: int
) -> tuple[int | None, int]:
    """Look for the first differing byte from ``start`` on.

    Returns ``(offset or None, where to continue)``. At most ``budget`` bytes
    of each are read, so a search in a huge file takes several calls.
    """
    end = max(a.size, b.size)
    position, limit = start, min(end, start + budget)
    while position < limit:
        length = min(block, limit - position)
        left, right = a.read(position, length), b.read(position, length)
        if left != right:
            same = min(len(left), len(right))
            low, high = 0, same  # the first difference is in low..high
            if left[:same] == right[:same]:
                return position + same, position + same  # one of them ends here
            while high - low > 1:
                middle = (low + high) // 2
                if left[low:middle] != right[low:middle]:
                    high = middle
                else:
                    low = middle
            return position + low, position + low
        position += length
    return None, position


def previous_difference(
    a: Content, b: Content, before: int, budget: int, block: int
) -> tuple[int | None, int]:
    """Look backwards for the last differing byte below ``before``."""
    position, limit = min(before, max(a.size, b.size)), max(0, before - budget)
    while position > limit:
        start = max(limit, position - block)
        length = position - start
        left, right = a.read(start, length), b.read(start, length)
        if left != right:
            if len(left) != len(right):
                return start + max(len(left), len(right)) - 1, start
            low, high = 0, length
            while high - low > 1:
                middle = (low + high) // 2
                if left[middle:high] != right[middle:high]:
                    low = middle
                else:
                    high = middle
            return start + low, start + low
        position = start
    return None, position
