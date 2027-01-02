"""Reproducible test files for an experiment.

The same settings and seed always give the same names and bytes. The data is
random and the files are named ``.bin``: they are not pretend photos or videos.
Files are written in blocks, so memory use does not grow with file size.
"""

from __future__ import annotations

import random
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..storage import long_path
from .sandbox import LabError, SandboxError

KIB, MIB, GIB = 1024, 1024**2, 1024**3
BLOCK = MIB
DEFAULT_SEED = 42

MAX_FILE_SIZE = 64 * GIB  # the free disk space is checked as well
MAX_TOTAL_SIZE = 64 * GIB
MAX_FILES = 10_000
MAX_UPLOAD_SIZE = 100 * MIB

SINGLE_SIZES = (MIB, 10 * MIB, 100 * MIB, 500 * MIB, GIB, 2 * GIB, 4 * GIB, 10 * GIB)
MIXED_SIZES = (0, 1, 4 * KIB, 100 * KIB, MIB, 5 * MIB, 10 * MIB)
FILES_PER_FOLDER = 500

# Sizes around the chunk limits of the backup (256 KiB to 4 MiB).
EDGE_FILES = (
    ("empty.bin", 0),
    ("one-byte.bin", 1),
    ("chunk-minimum.bin", 256 * KIB),
    ("chunk-minimum-plus-one.bin", 256 * KIB + 1),
    ("chunk-maximum.bin", 4 * MIB),
    ("name with spaces.bin", 2 * KIB),
    ("unicode-తెలుగు-文件-é.bin", 3 * KIB),
    ("/".join(f"level-{n:02}" for n in range(1, 31)) + "/deep.bin", 4 * KIB),
)

Progress = Callable[[int, int], None]


class Cancelled(LabError):
    """The user stopped the operation."""


@dataclass(frozen=True)
class DatasetSpec:
    """What to generate. ``size`` is per file and ``count`` the number of files."""

    kind: str  # single, many, mixed or edge
    size: int = MIB
    count: int = 1
    seed: int = DEFAULT_SEED

    def __post_init__(self) -> None:
        for name in ("size", "count", "seed"):
            if type(getattr(self, name)) is not int:
                raise LabError(f"{name} must be a whole number")
        if self.kind not in ("single", "many", "mixed", "edge"):
            raise LabError(f"unknown kind of dataset: {self.kind!r}")
        if not 0 <= self.size <= MAX_FILE_SIZE:
            raise LabError(f"file size must be 0 to {MAX_FILE_SIZE} bytes")
        if not 1 <= self.count <= MAX_FILES:
            raise LabError(f"number of files must be 1 to {MAX_FILES}")
        if not 0 <= self.seed < 2**63:
            raise LabError("seed must be 0 or a positive number")
        if self.total_size > MAX_TOTAL_SIZE:
            raise LabError(f"dataset is larger than the limit of {MAX_TOTAL_SIZE / GIB:.0f} GiB")

    def files(self) -> list[tuple[str, int]]:
        """Return every ``(relative path, size)``."""
        if self.kind == "edge":
            return list(EDGE_FILES)
        if self.kind == "single":
            return [("synthetic.bin", self.size)]
        sizes = MIXED_SIZES if self.kind == "mixed" else (self.size,)
        return [
            (f"part-{n // FILES_PER_FOLDER:02}/synthetic-{n:05}.bin", sizes[n % len(sizes)])
            for n in range(self.count)
        ]

    @property
    def total_size(self) -> int:
        return sum(size for _, size in self.files())


def space_needed(files: list[tuple[str, int]]) -> int:
    """Disk space for the source, its backup, and the backup's staging copy."""
    sizes = [size + 4 * KIB for _, size in files]  # rounded up to disk clusters
    return 2 * sum(sizes) + max(sizes, default=0)


def generate(
    spec: DatasetSpec, source: Path, cancel: threading.Event, progress: Progress | None = None
) -> None:
    """Write the dataset into the empty folder ``source``."""
    source = long_path(source)
    if any(source.iterdir()):
        raise SandboxError("the source folder is not empty")
    done, total = 0, spec.total_size
    for relative, size in spec.files():
        path = source.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        # Each file has its own generator, so its bytes do not depend on the others.
        data = random.Random(f"{spec.seed}:{relative}")
        with open(path, "xb") as out:
            for start in range(0, size, BLOCK):
                _stop_if(cancel)
                block = data.randbytes(min(BLOCK, size - start))
                out.write(block)
                done += len(block)
                if progress:
                    progress(done, total)
        _stop_if(cancel)


def save_upload(name: str, stream: BinaryIO, source: Path, cancel: threading.Event) -> str:
    """Save a copy of an uploaded file under a name chosen here; return that name.

    Only a short, plain extension is kept from ``name``.
    """
    match = re.search(r"\.[A-Za-z0-9]{1,8}\Z", name)
    folder = long_path(source)
    number = sum(1 for _ in folder.iterdir()) + 1
    saved = f"upload-{number:04}{match.group().lower() if match else '.bin'}"
    path = folder / saved
    size = 0
    with open(path, "xb") as out:
        try:
            while block := stream.read(BLOCK):
                _stop_if(cancel)
                size += len(block)
                if size > MAX_UPLOAD_SIZE:
                    raise LabError(f"upload is larger than {MAX_UPLOAD_SIZE // MIB} MiB")
                out.write(block)
        except BaseException:
            out.close()
            path.unlink()
            raise
    return saved


def _stop_if(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise Cancelled("cancelled")
