"""Content fingerprinting: SHA-256 per file and per FastCDC chunk (FR-02).

Files are hashed in 1 MiB blocks and never loaded whole into memory.
Empty files are handled before calling the chunker because FastCDC returns
no chunks for them.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

try:
    from fastcdc import fastcdc
except ImportError:  # pragma: no cover - fallback only if fastcdc is absent
    fastcdc = None  # type: ignore[assignment]

BLOCK_SIZE = 1024 * 1024  # 1 MiB


@dataclass(frozen=True)
class Chunk:
    """One content-defined chunk of a file."""

    offset: int
    length: int
    sha256: str


@dataclass(frozen=True)
class Fingerprint:
    """SHA-256 fingerprint of a file and its chunks."""

    path: str
    size: int
    sha256: str
    chunks: list[Chunk]


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of ``path``, streamed in blocks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(BLOCK_SIZE)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _fixed_chunks(size: int, avg_size: int) -> Iterator[tuple[int, int]]:
    """Pure-Python fixed-size chunking fallback when fastcdc is unavailable."""
    offset = 0
    while offset < size:
        length = min(avg_size, size - offset)
        yield offset, length
        offset += length


def chunk_file(
    path: Path,
    min_size: int = 4 * 1024,
    avg_size: int = 16 * 1024,
    max_size: int = 64 * 1024,
) -> list[Chunk]:
    """Return content-defined chunks of ``path`` with SHA-256 per chunk.

    Falls back to fixed-size blocks if the fastcdc package is not installed
    or its compiled module is blocked (common on Windows).
    """
    size = path.stat().st_size

    # Empty file: FastCDC returns no chunks; handle explicitly.
    if size == 0:
        return []

    raw_chunks: list[tuple[int, int]]
    if fastcdc is not None:
        # fastcdc yields (offset, length) pairs; signature varies by build,
        # so accept both iterables of tuples and objects with offset/length.
        try:
            iterator = fastcdc(str(path), min_size, avg_size, max_size)
            raw_chunks = [
                (int(c[0]), int(c[1])) if isinstance(c, (tuple, list))
                else (int(c.offset), int(c.length))
                for c in iterator
            ]
        except Exception:
            raw_chunks = list(_fixed_chunks(size, avg_size))
    else:
        raw_chunks = list(_fixed_chunks(size, avg_size))

    chunks: list[Chunk] = []
    with open(path, "rb") as fh:
        for offset, length in raw_chunks:
            fh.seek(offset)
            data = fh.read(length)
            chunks.append(
                Chunk(
                    offset=offset,
                    length=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
    return chunks


def fingerprint_file(
    path: Path,
    min_size: int = 4 * 1024,
    avg_size: int = 16 * 1024,
    max_size: int = 64 * 1024,
) -> Fingerprint:
    """Return the full fingerprint (whole-file hash + chunk list) for ``path``."""
    size = path.stat().st_size
    file_sha = sha256_file(path)
    chunks = chunk_file(path, min_size, avg_size, max_size) if size > 0 else []
    return Fingerprint(
        path=str(path),
        size=size,
        sha256=file_sha,
        chunks=chunks,
    )


def chunks_cover_file(chunks: list[Chunk], size: int) -> bool:
    """Validate that chunks start at 0, have no gaps, and end at ``size``."""
    if size == 0:
        return len(chunks) == 0
    if not chunks:
        return False
    if chunks[0].offset != 0:
        return False
    for prev, curr in zip(chunks, chunks[1:]):
        if curr.offset != prev.offset + prev.length:
            return False
    last = chunks[-1]
    return last.offset + last.length == size
