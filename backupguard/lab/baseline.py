"""The checks BackupGuard is compared with: timestamps, and timestamps plus size.

They look at the same folders as L3 but only at names, times and sizes. They
never open a file, use a hash or read a manifest. As in ARCHITECTURE.md section
17.3, a backup is healthy if a copy exists and is not older than its original.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ..storage import long_path
from .sandbox import Sandbox
from .verification_adapter import DATASET

TIMESTAMP, TIMESTAMP_AND_SIZE = "timestamp", "timestamp_and_size"

NO_PROBLEM = "no problem found"
PROBLEM = "problem found"
COULD_NOT_CHECK = "could not check"

_VERSION = re.compile(r"v(\d+)")


@dataclass(frozen=True)
class BaselineResult:
    method: str
    verdict: str
    files_checked: int
    problems: list[dict[str, str]]
    seconds: float
    bytes_read: int = 0  # file contents are never read


def check(box: Sandbox, method: str) -> BaselineResult:
    if method not in (TIMESTAMP, TIMESTAMP_AND_SIZE):
        raise ValueError(f"unknown method: {method!r}")
    started = time.perf_counter()
    problems: list[dict[str, str]] = []
    checked = 0
    try:
        originals = dict(_files(box.folder("source")))
        copies = _newest_copies(box.folder("store") / "backups" / DATASET / "data")
        for path, original in sorted(originals.items()):
            checked += 1
            copy = copies.get(path)
            if copy is None:
                problems.append({"file": path, "problem": "no backup copy"})
            elif copy.st_mtime_ns < original.st_mtime_ns:
                problems.append({"file": path, "problem": "copy is older than the original"})
            elif method == TIMESTAMP_AND_SIZE and copy.st_size != original.st_size:
                problems.append({"file": path, "problem": "copy has a different size"})
        verdict = PROBLEM if problems else NO_PROBLEM
    except OSError as exc:
        verdict = COULD_NOT_CHECK
        problems.append({"file": "", "problem": f"cannot be read: {exc.strerror}"})
    return BaselineResult(method, verdict, checked, problems, time.perf_counter() - started)


def _newest_copies(data: Path) -> dict[str, os.stat_result]:
    """Return the newest copy of each file; every backup has its own folder."""
    versions = []
    for entry in os.scandir(long_path(data)):
        if match := _VERSION.fullmatch(entry.name):
            versions.append((int(match.group(1)), Path(entry.path)))
    copies: dict[str, os.stat_result] = {}
    for _, folder in sorted(versions):
        copies.update(_files(folder))
    return copies


def _files(folder: Path) -> Iterator[tuple[str, os.stat_result]]:
    """Yield the relative path and details of every file, or raise OSError."""

    def stop(error: OSError) -> None:
        raise error  # os.walk would skip the folder and hide the problem

    root = long_path(folder)
    for current, _, names in os.walk(root, onerror=stop):
        for name in names:
            path = Path(current, name)
            yield path.relative_to(root).as_posix(), path.stat()
