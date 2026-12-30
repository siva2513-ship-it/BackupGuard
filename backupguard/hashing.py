"""Content fingerprinting: SHA-256 per file and per FastCDC chunk (FR-02).

``fingerprint_file`` computes the whole-file and per-chunk SHA-256 hashes from
the same bytes in a single pass, one chunk in memory at a time, so the two can
never describe different contents. FastCDC reads the file separately to find
the chunk boundaries. No memory guarantee is made for the FastCDC library
itself — its internal buffering behaviour depends on the installed version and
platform.

The ``chunking_algorithm`` recorded in every :class:`Fingerprint` tells you
whether FastCDC or fixed-size chunking actually produced the chunks. This
prevents silent algorithm substitution from invalidating research benchmarks
(MVP hour 4).
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Iterable, Iterator

from .storage import long_path

try:
    from fastcdc import fastcdc
except ImportError:  # pragma: no cover - fallback only if fastcdc is absent
    fastcdc = None

try:
    FASTCDC_VERSION: str | None = version("fastcdc")
except PackageNotFoundError:
    FASTCDC_VERSION = None

BLOCK_SIZE = 1024 * 1024  # 1 MiB

FASTCDC = "FASTCDC"
FIXED_SIZE = "FIXED_SIZE"
NOT_APPLICABLE = "NOT_APPLICABLE"

# Inclusive limits the fastcdc package asserts on its arguments.
FASTCDC_LIMITS = {
    "min_size": (64, 67_108_864),
    "avg_size": (256, 268_435_456),
    "max_size": (1024, 1_073_741_824),
}


class UnstableFileError(Exception):
    """Raised when a file changes during fingerprinting."""


class FastCDCUnavailableError(RuntimeError):
    """Raised when FastCDC is required but unavailable or fails."""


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
    ``fallback_reason`` explains why fixed-size was used (or None).
    ``chunking_version`` records the installed FastCDC package version
    (or None when not applicable / unavailable).
    The chunking parameters are stored for reproducibility.
    ``mtime_ns`` is the modification time captured during fingerprinting so
    the manifest can reference a single authoritative timestamp.
    """

    path: str
    size: int
    mtime_ns: int
    sha256: str
    chunks: list[Chunk]
    chunking_algorithm: str
    fallback_reason: str | None
    chunking_version: str | None
    min_size: int
    avg_size: int
    max_size: int


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of ``path``, streamed in blocks."""
    digest = hashlib.sha256()
    with open(long_path(path), "rb") as fh:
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


def _parse_fastcdc_iterator(iterator: Iterable[Any]) -> list[tuple[int, int]]:
    """Normalise FastCDC output into (offset, length) pairs."""
    chunks: list[tuple[int, int]] = []
    for c in iterator:
        if isinstance(c, (tuple, list)):
            chunks.append((int(c[0]), int(c[1])))
        else:
            chunks.append((int(c.offset), int(c.length)))
    return chunks


def _boundaries_cover_file(
    boundaries: list[tuple[int, int]], size: int
) -> bool:
    """Validate raw (offset, length) descriptors against ``size``.

    Checks: start at 0, no gaps, end at size, no negative offsets,
    no zero/negative lengths, no boundary exceeding file size.
    """
    if size == 0:
        return len(boundaries) == 0
    if not boundaries:
        return False

    first_offset, first_length = boundaries[0]
    if (
        first_offset < 0
        or first_length <= 0
        or first_offset != 0
        or first_offset + first_length > size
    ):
        return False

    for (prev_offset, prev_length), (curr_offset, curr_length) in zip(
        boundaries, boundaries[1:]
    ):
        if (
            curr_offset < 0
            or curr_length <= 0
            or curr_offset != prev_offset + prev_length
            or curr_offset + curr_length > size
        ):
            return False

    last_offset, last_length = boundaries[-1]
    if last_offset < 0 or last_length <= 0:
        return False
    return last_offset + last_length == size


def _stat_signature(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """Return the metadata used to detect that a file changed."""
    return (st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev, st.st_ctime_ns)


def _raise_if_changed(path: Path, before: os.stat_result) -> None:
    """Raise :class:`UnstableFileError` if ``path`` changed since ``before``."""
    if _stat_signature(path.stat()) != _stat_signature(before):
        raise UnstableFileError(f"File changed during fingerprinting: {path}")


def _validate_parameters(
    min_size: int, avg_size: int, max_size: int, use_fastcdc: bool
) -> None:
    """Validate chunking parameters before any file processing.

    The FastCDC limits apply whenever FastCDC is requested, installed or not,
    so a configuration is accepted or rejected identically on every machine.
    """
    sizes = (("min_size", min_size), ("avg_size", avg_size), ("max_size", max_size))
    for name, value in sizes:
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidChunkParameterError(
                f"Chunk size {name} must be an integer, got {value!r}"
            )
    if not (0 < min_size <= avg_size <= max_size):
        raise InvalidChunkParameterError(
            f"Invalid chunk sizes: 0 < min_size({min_size}) <= "
            f"avg_size({avg_size}) <= max_size({max_size}) required"
        )
    if use_fastcdc:
        for name, value in sizes:
            low, high = FASTCDC_LIMITS[name]
            if not (low <= value <= high):
                raise InvalidChunkParameterError(
                    f"FastCDC requires {low} <= {name} <= {high}, got {value}"
                )


def chunk_file(
    path: Path,
    min_size: int = 256 * 1024,
    avg_size: int = 1024 * 1024,
    max_size: int = 4 * 1024 * 1024,
    require_fastcdc: bool = False,
    use_fastcdc: bool = True,
) -> tuple[list[Chunk], str, str | None]:
    """Return content-defined chunks of ``path`` with SHA-256 per chunk.

    Returns ``(chunks, algorithm_used, fallback_reason)`` where
    ``algorithm_used`` is ``"FASTCDC"``, ``"FIXED_SIZE"``, or
    ``"NOT_APPLICABLE"`` (empty file). ``fallback_reason`` explains why
    fixed-size was used, or ``None`` when FastCDC succeeded or was not
    applicable.

    The file is opened exactly once for chunk reading. FastCDC boundary
    generation is separated from file reading so that storage errors
    (UnstableFileError, PermissionError, etc.) never trigger algorithm
    substitution or become FastCDC failures.

    Parameters
    ----------
    require_fastcdc:
        If True and FastCDC is unavailable or fails, raise
        :class:`FastCDCUnavailableError` instead of falling back.
    use_fastcdc:
        If False, skip FastCDC entirely and use fixed-size chunking.
        Useful for ablation benchmarks that need explicit algorithm
        selection without simulating a library failure.
    """
    chunks, algorithm, fallback_reason, _ = _chunk_and_hash(
        path, min_size, avg_size, max_size, require_fastcdc, use_fastcdc
    )
    return chunks, algorithm, fallback_reason


def _chunk_and_hash(
    path: Path,
    min_size: int,
    avg_size: int,
    max_size: int,
    require_fastcdc: bool,
    use_fastcdc: bool,
) -> tuple[list[Chunk], str, str | None, str]:
    """Implement :func:`chunk_file`, also returning the whole-file SHA-256.

    The whole-file digest is fed the same bytes as the chunk digests.
    """
    # Reject conflicting configuration before any file access.
    if require_fastcdc and not use_fastcdc:
        raise InvalidChunkParameterError(
            "Conflicting chunking configuration: require_fastcdc=True "
            "but use_fastcdc=False"
        )

    # Validate parameters before any file access.
    _validate_parameters(min_size, avg_size, max_size, use_fastcdc)

    path = long_path(path)
    before = path.stat()
    size = before.st_size

    # Empty file: no chunking algorithm was executed. Opening it still rejects
    # folders (size 0 on Windows) and files that cannot be read.
    if size == 0:
        with open(path, "rb") as fh:
            if fh.read(1):
                raise UnstableFileError(f"File changed during fingerprinting: {path}")
        return [], NOT_APPLICABLE, None, hashlib.sha256().hexdigest()

    # ------------------------------------------------------------------
    # Stage 1: Generate raw (offset, length) boundaries.
    # Only FastCDC availability/compatibility errors may trigger fallback.
    # ------------------------------------------------------------------
    raw_boundaries: list[tuple[int, int]] = []
    algorithm = FIXED_SIZE
    fallback_reason: str | None = None

    if use_fastcdc and fastcdc is not None:
        try:
            iterator = fastcdc(str(path), min_size, avg_size, max_size)
            raw_boundaries = _parse_fastcdc_iterator(iterator)
            algorithm = FASTCDC
        except (OSError, MemoryError, UnstableFileError):
            # Storage and memory errors must never trigger algorithm
            # substitution or become FastCDC failures. But mapping a file that
            # is shrinking fails with "not enough memory" on Windows, so check
            # whether the file is the real cause.
            _raise_if_changed(path, before)
            raise
        except Exception as exc:  # noqa: BLE001 - FastCDC is third-party API
            # A file truncated to empty makes FastCDC fail; blame the file.
            _raise_if_changed(path, before)
            if require_fastcdc:
                raise FastCDCUnavailableError(
                    f"FastCDC is required but failed: {exc!r}"
                ) from exc
            raw_boundaries = list(_fixed_chunks(size, avg_size))
            algorithm = FIXED_SIZE
            fallback_reason = f"fastcdc_error: {exc!r}"
    elif use_fastcdc and fastcdc is None:
        if require_fastcdc:
            raise FastCDCUnavailableError(
                "FastCDC is required but the fastcdc package is not installed"
            )
        raw_boundaries = list(_fixed_chunks(size, avg_size))
        algorithm = FIXED_SIZE
        fallback_reason = "fastcdc_not_installed"
    else:
        # Explicit fixed-size selection (use_fastcdc=False).
        raw_boundaries = list(_fixed_chunks(size, avg_size))
        algorithm = FIXED_SIZE
        fallback_reason = "user_selected_fixed_size"

    # ------------------------------------------------------------------
    # Stage 2: Validate ALL raw boundaries before reading any data.
    # Reject malformed descriptors before they can cause large reads.
    # max_size is enforced before coverage so oversized chunks are
    # caught even if they would also fail coverage validation.
    # ------------------------------------------------------------------
    for _offset, _length in raw_boundaries:
        if _length > max_size:
            raise InvalidChunkParameterError(
                f"Chunk exceeds maximum allowed size: "
                f"length={_length} > max_size={max_size}"
            )

    if not _boundaries_cover_file(raw_boundaries, size):
        # Boundaries that don't fit usually mean the file was resized after
        # ``before`` was taken, not that the chunker misbehaved.
        _raise_if_changed(path, before)
        raise ValueError(f"Invalid chunk coverage for {path}")

    # ------------------------------------------------------------------
    # Stage 3: Open the file ONCE and read all chunks through one handle.
    # File-reading errors propagate unchanged — they never trigger fallback.
    # Boundaries are contiguous and cover the file, so feeding every chunk to
    # ``file_digest`` yields the whole-file hash of exactly these bytes.
    # ------------------------------------------------------------------
    chunks: list[Chunk] = []
    file_digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for offset, length in raw_boundaries:
            fh.seek(offset)
            data = fh.read(length)
            if len(data) != length:
                raise UnstableFileError(
                    f"Incomplete chunk read at offset {offset}: "
                    f"expected {length} bytes, got {len(data)}"
                )
            file_digest.update(data)
            chunks.append(
                Chunk(
                    offset=offset,
                    length=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )

    return chunks, algorithm, fallback_reason, file_digest.hexdigest()


def chunks_cover_file(chunks: list[Chunk], size: int) -> bool:
    """Validate that :class:`Chunk` objects start at 0, have no gaps, and end
    at ``size``. Also rejects negative offsets, zero-length chunks, negative
    lengths, and chunk boundaries that exceed the file size.
    """
    boundaries = [(c.offset, c.length) for c in chunks]
    return _boundaries_cover_file(boundaries, size)


def fingerprint_file(
    path: Path,
    min_size: int = 256 * 1024,
    avg_size: int = 1024 * 1024,
    max_size: int = 4 * 1024 * 1024,
    require_fastcdc: bool = False,
    use_fastcdc: bool = True,
) -> Fingerprint:
    """Return the full fingerprint (whole-file hash + chunk list) for ``path``.

    Captures file metadata before and after hashing to detect concurrent
    modification. Raises :class:`UnstableFileError` if the file changed.

    These checks are best-effort, not a filesystem snapshot: a file could
    change mid-read and restore its metadata. Even then, the whole-file and
    chunk hashes agree, because both come from the same bytes.

    All parameters and the algorithm configuration are validated before
    any file access or hashing occurs, so a large file with invalid
    parameters is rejected immediately without wasting processing time.
    """
    # Reject conflicting configuration before any file access.
    if require_fastcdc and not use_fastcdc:
        raise InvalidChunkParameterError(
            "Conflicting chunking configuration: require_fastcdc=True "
            "but use_fastcdc=False"
        )

    # Validate parameters before any file access or hashing.
    _validate_parameters(min_size, avg_size, max_size, use_fastcdc)

    source = long_path(path)
    before = source.stat()

    chunks, algorithm, fallback_reason, file_sha = _chunk_and_hash(
        source,
        min_size=min_size,
        avg_size=avg_size,
        max_size=max_size,
        require_fastcdc=require_fastcdc,
        use_fastcdc=use_fastcdc,
    )

    _raise_if_changed(source, before)

    size = before.st_size

    # Final safety net: validate chunk objects before returning.
    if not chunks_cover_file(chunks, size):
        raise ValueError(f"Invalid chunk coverage for {path}")

    return Fingerprint(
        path=str(path),
        size=size,
        mtime_ns=before.st_mtime_ns,
        sha256=file_sha,
        chunks=chunks,
        chunking_algorithm=algorithm,
        fallback_reason=fallback_reason,
        chunking_version=FASTCDC_VERSION if algorithm == FASTCDC else None,
        min_size=min_size,
        avg_size=avg_size,
        max_size=max_size,
    )
