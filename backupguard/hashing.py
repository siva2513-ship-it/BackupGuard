"""Content fingerprinting: SHA-256 per file and per FastCDC chunk (FR-02).

Files are hashed in 1 MiB blocks and never loaded whole into memory.
Empty files are handled before calling the chunker because FastCDC returns
no chunks for them.

The ``chunking_algorithm`` recorded in every :class:`Fingerprint` tells you
whether FastCDC or the fixed-size fallback actually produced the chunks.
This prevents silent algorithm substitution from invalidating research
benchmarks (MVP hour 4).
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

FASTCDC = "FASTCDC"
FIXED_SIZE = "FIXED_SIZE"


class UnstableFileError(Exception):
    """Raised when a file changes during fingerprinting."""


class InvalidChunkParameterError(ValueError):
    """Raised when chunking parameters are invalid."""


@dataclass(frozen=True)
class Chunk:
    """One content-defined chunk of a file."""

    offset: int
    length: int
    sha256: str


@dataclass(frozen=True)
class Fingerprint:
    """SHA-256 fingerprint of a file and its chunks.

    ``chunking_algorithm`` records which chunker actually produced the chunks
    so benchmarks cannot silently substitute fixed-size for FastCDC.
    The chunking parameters are stored for reproducibility.
    """

    path: str
    size: int
    sha256: str
    chunks: list[Chunk]
    chunking_algorithm: str
    min_size: int
    avg_size: int
    max_size: int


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


def _parse_fastcdc_iterator(iterator) -> list[tuple[int, int]]:
    """Normalise FastCDC output into (offset, length) pairs."""
    chunks: list[tuple[int, int]] = []
    for c in iterator:
        if isinstance(c, (tuple, list)):
            chunks.append((int(c[0]), int(c[1])))
        else:
            chunks.append((int(c.offset), int(c.length)))
    return chunks


def chunk_file(
    path: Path,
    min_size: int = 4 * 1024,
    avg_size: int = 16 * 1024,
    max_size: int = 64 * 1024,
    require_fastcdc: bool = False,
) -> tuple[list[Chunk], str]:
    """Return content-defined chunks of ``path`` with SHA-256 per chunk.

    Returns ``(chunks, algorithm_used)`` where ``algorithm_used`` is
    ``"FASTCDC"`` or ``"FIXED_SIZE"``.

    If FastCDC is unavailable or raises, the fixed-size fallback is used
    unless ``require_fastcdc`` is ``True``, in which case the error is
    re-raised instead of silently substituting another algorithm.
    """
    # Validate chunking parameters up front.
    if not (0 < min_size <= avg_size <= max_size):
        raise InvalidChunkParameterError(
            f"Invalid chunk sizes: 0 < min_size({min_size}) <= "
            f"avg_size({avg_size}) <= max_size({max_size}) required"
        )

    size = path.stat().st_size

    # Empty file: no chunks needed.
    if size == 0:
        return [], FASTCDC

    raw_chunks: list[tuple[int, int]] = []
    algorithm = FIXED_SIZE

    if fastcdc is not None:
        try:
            iterator = fastcdc(str(path), min_size, avg_size, max_size)
            raw_chunks = _parse_fastcdc_iterator(iterator)
            algorithm = FASTCDC
        except Exception as exc:  # noqa: BLE001 - FastCDC is a third-party API
            if require_fastcdc:
                raise

    if algorithm != FASTCDC:
        raw_chunks = list(_fixed_chunks(size, avg_size))
        algorithm = FIXED_SIZE

    chunks: list[Chunk] = []
    with open(path, "rb") as fh:
        for offset, length in raw_chunks:
            if offset < 0 or length <= 0:
                raise InvalidChunkParameterError(
                    f"Invalid chunk at offset {offset}: length {length}"
                )
            fh.seek(offset)
            data = fh.read(length)
            if len(data) != length:
                raise UnstableFileError(
                    f"Incomplete chunk read at offset {offset}: "
                    f"expected {length} bytes, got {len(data)}"
                )
            chunks.append(
                Chunk(
                    offset=offset,
                    length=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )

    return chunks, algorithm


def chunks_cover_file(chunks: list[Chunk], size: int) -> bool:
    """Validate that chunks start at 0, have no gaps, and end at ``size``.

    Also rejects negative offsets, zero-length chunks and negative lengths.
    """
    if size == 0:
        return len(chunks) == 0
    if not chunks:
        return False

    first = chunks[0]
    if first.offset < 0 or first.length <= 0 or first.offset != 0:
        return False

    for prev, curr in zip(chunks, chunks[1:]):
        if curr.offset < 0 or curr.length <= 0:
            return False
        if curr.offset != prev.offset + prev.length:
            return False

    last = chunks[-1]
    if last.offset < 0 or last.length <= 0:
        return False
    return last.offset + last.length == size


def fingerprint_file(
    path: Path,
    min_size: int = 4 * 1024,
    avg_size: int = 16 * 1024,
    max_size: int = 64 * 1024,
    require_fastcdc: bool = False,
) -> Fingerprint:
    """Return the full fingerprint (whole-file hash + chunk list) for ``path``.

    Captures file metadata before and after hashing to detect concurrent
    modification. Raises :class:`UnstableFileError` if the file changed.
    """
    before = path.stat()

    file_sha = sha256_file(path)
    chunks, algorithm = chunk_file(
        path,
        min_size=min_size,
        avg_size=avg_size,
        max_size=max_size,
        require_fastcdc=require_fastcdc,
    )

    after = path.stat()

    if (
        before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ino != after.st_ino
    ):
        raise UnstableFileError(f"File changed during fingerprinting: {path}")

    size = before.st_size

    if not chunks_cover_file(chunks, size):
        raise ValueError(f"Invalid chunk coverage for {path}")

    return Fingerprint(
        path=str(path),
        size=size,
        sha256=file_sha,
        chunks=chunks,
        chunking_algorithm=algorithm,
        min_size=min_size,
        avg_size=avg_size,
        max_size=max_size,
    )
