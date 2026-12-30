"""Tests for hashing/chunking (MVP hour 4).

Per MVP build notes:
- Chunks cover each file exactly; no gaps.
- Same input gives same output.
- Empty, one-byte, minimum-size, and larger-than-maximum files work.
- Concurrent modification, invalid parameters, incomplete reads and
  FastCDC fallback are handled correctly.
"""

from __future__ import annotations

import base64
import hashlib
import os
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backupguard.hashing import (
    Chunk,
    FASTCDC,
    FIXED_SIZE,
    NOT_APPLICABLE,
    FastCDCUnavailableError,
    Fingerprint,
    InvalidChunkParameterError,
    UnstableFileError,
    chunk_file,
    chunks_cover_file,
    fingerprint_file,
    sha256_file,
)
from backupguard.manifest import (
    KeyStore,
    Manifest,
    ManifestEntry,
    build_manifest,
)
from backupguard.storage import long_path


def test_sha256_matches_hashlib(tmp_path: Path):
    p = tmp_path / "data.bin"
    data = bytes(range(256)) * 4
    p.write_bytes(data)
    assert sha256_file(p) == hashlib.sha256(data).hexdigest()


def test_sha256_empty_file(tmp_path: Path):
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    assert sha256_file(p) == hashlib.sha256(b"").hexdigest()


def test_chunk_empty_file_returns_not_applicable(tmp_path: Path):
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    chunks, algo, reason = chunk_file(p)
    assert chunks == []
    assert algo == NOT_APPLICABLE
    assert reason is None


def test_chunk_one_byte(tmp_path: Path):
    p = tmp_path / "one.txt"
    p.write_bytes(b"x")
    chunks, algo, reason = chunk_file(p)
    assert len(chunks) == 1
    assert chunks[0].offset == 0
    assert chunks[0].length == 1
    assert chunks[0].sha256 == hashlib.sha256(b"x").hexdigest()
    assert algo in (FASTCDC, FIXED_SIZE)


def test_chunks_cover_file_exactly(tmp_path: Path):
    p = tmp_path / "big.bin"
    data = bytes(range(256)) * 100  # 25 KB
    p.write_bytes(data)

    chunks, algo, reason = chunk_file(p, min_size=1024, avg_size=4096, max_size=8192)
    assert chunks_cover_file(chunks, len(data))
    assert chunks[0].offset == 0
    assert chunks[-1].offset + chunks[-1].length == len(data)

    for prev, curr in zip(chunks, chunks[1:]):
        assert curr.offset == prev.offset + prev.length


def test_same_input_same_chunks(tmp_path: Path):
    p = tmp_path / "det.bin"
    data = bytes(range(256)) * 50
    p.write_bytes(data)

    c1, a1, _ = chunk_file(p)
    c2, a2, _ = chunk_file(p)
    assert [c.sha256 for c in c1] == [c.sha256 for c in c2]
    assert a1 == a2


def test_different_input_different_chunks(tmp_path: Path):
    p1 = tmp_path / "a.bin"
    p2 = tmp_path / "b.bin"
    p1.write_bytes(b"aaaabbbb")
    p2.write_bytes(b"aaaabbbc")
    c1, _, _ = chunk_file(p1)
    c2, _, _ = chunk_file(p2)
    assert [c.sha256 for c in c1] != [c.sha256 for c in c2]


def test_fingerprint_file(tmp_path: Path):
    p = tmp_path / "fp.bin"
    data = b"fingerprint me" * 100
    p.write_bytes(data)

    fp = fingerprint_file(p)
    assert isinstance(fp, Fingerprint)
    assert fp.size == len(data)
    assert fp.sha256 == hashlib.sha256(data).hexdigest()
    assert fp.chunking_algorithm in (FASTCDC, FIXED_SIZE)
    assert fp.fallback_reason is None or isinstance(fp.fallback_reason, str)
    if fp.chunking_algorithm == FASTCDC:
        assert fp.chunking_version is not None
    assert fp.min_size == 256 * 1024
    assert fp.avg_size == 1 * 1024 * 1024
    assert fp.max_size == 4 * 1024 * 1024
    assert chunks_cover_file(fp.chunks, fp.size)


def test_fingerprint_empty_file(tmp_path: Path):
    p = tmp_path / "fp_empty.bin"
    p.write_bytes(b"")
    fp = fingerprint_file(p)
    assert fp.size == 0
    assert fp.sha256 == hashlib.sha256(b"").hexdigest()
    assert fp.chunks == []
    assert fp.chunking_algorithm == NOT_APPLICABLE
    assert fp.fallback_reason is None
    assert fp.chunking_version is None


def test_chunks_cover_file_rejects_bad_chunks():
    assert chunks_cover_file([], 0) is True
    assert chunks_cover_file([Chunk(0, 5, "x")], 0) is False
    assert chunks_cover_file([], 10) is False
    assert chunks_cover_file([Chunk(5, 5, "x")], 10) is False  # doesn't start at 0
    assert chunks_cover_file([Chunk(0, 5, "x"), Chunk(10, 5, "x")], 15) is False  # gap
    assert chunks_cover_file([Chunk(0, 5, "x"), Chunk(5, 0, "x")], 10) is False  # zero length
    assert chunks_cover_file([Chunk(0, 5, "x"), Chunk(-1, 5, "x")], 10) is False  # negative offset
    assert chunks_cover_file([Chunk(0, 10, "x")], 10) is True
    assert chunks_cover_file([Chunk(0, 6, "x")], 5) is False  # exceeds file size


def test_invalid_chunk_parameters(tmp_path: Path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"hello")
    with pytest.raises(InvalidChunkParameterError):
        chunk_file(p, min_size=0, avg_size=10, max_size=20)
    with pytest.raises(InvalidChunkParameterError):
        chunk_file(p, min_size=10, avg_size=5, max_size=20)
    with pytest.raises(InvalidChunkParameterError):
        chunk_file(p, min_size=10, avg_size=10, max_size=5)


def test_unstable_file_detected(tmp_path: Path, monkeypatch: Any):
    p = tmp_path / "changing.bin"
    p.write_bytes(b"hello world")

    call_count = [0]

    def fake_stat(self):
        call_count[0] += 1
        if call_count[0] <= 2:
            return SimpleNamespace(st_size=11, st_mtime_ns=1000, st_ino=123, st_dev=1, st_ctime_ns=1000)
        return SimpleNamespace(st_size=11, st_mtime_ns=2000, st_ino=123, st_dev=1, st_ctime_ns=1000)

    monkeypatch.setattr(Path, "stat", fake_stat)

    with pytest.raises(UnstableFileError):
        fingerprint_file(p)


def test_incomplete_chunk_read_raises(tmp_path: Path, monkeypatch: Any):
    p = tmp_path / "short.bin"
    p.write_bytes(b"hello world")

    class FakeReadFile:
        def __init__(self, real_file):
            self._real = real_file

        def seek(self, offset, whence=0):
            return self._real.seek(offset, whence)

        def read(self, n=-1):
            data = self._real.read(n)
            return data[: max(0, len(data) // 2)]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._real.close()
            return False

    original_open = open

    def fake_open(file, mode="rb", *args, **kwargs):
        real = original_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, Path)) and str(file).endswith("short.bin"):
            return FakeReadFile(real)
        return real

    monkeypatch.setattr("builtins.open", fake_open)

    with pytest.raises(UnstableFileError):
        chunk_file(p)


def test_fastcdc_fallback_records_algorithm_and_reason(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    def boom(*args, **kwargs):
        raise RuntimeError("fastcdc blocked")

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    chunks, algo, reason = chunk_file(p)
    assert algo == FIXED_SIZE
    assert reason is not None and "fastcdc_error" in reason
    assert chunks_cover_file(chunks, p.stat().st_size)
    # Chunks are Chunk objects, not tuples
    assert all(isinstance(c, Chunk) for c in chunks)


def test_require_fastcdc_raises_on_fallback(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    def boom(*args, **kwargs):
        raise RuntimeError("fastcdc blocked")

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    with pytest.raises(FastCDCUnavailableError):
        chunk_file(p, require_fastcdc=True)


def test_require_fastcdc_raises_when_unavailable(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    monkeypatch.setattr(hashing_module, "fastcdc", None)

    with pytest.raises(FastCDCUnavailableError):
        chunk_file(p, require_fastcdc=True)

    # Non-strict mode should still fall back to fixed-size.
    chunks, algo, reason = chunk_file(p, require_fastcdc=False)
    assert algo == FIXED_SIZE
    assert reason == "fastcdc_not_installed"


def test_fingerprint_requires_fastcdc(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    def boom(*args, **kwargs):
        raise RuntimeError("fastcdc blocked")

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    with pytest.raises(FastCDCUnavailableError):
        fingerprint_file(p, require_fastcdc=True)


def test_fingerprint_records_chunking_version(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    monkeypatch.setattr(hashing_module, "FASTCDC_VERSION", "1.7.0")

    fp = fingerprint_file(p)
    if fp.chunking_algorithm == FASTCDC:
        assert fp.chunking_version == "1.7.0"
    else:
        # Fallback path: version should be None
        assert fp.chunking_version is None


def test_malformed_chunk_boundary_rejected(tmp_path: Path, monkeypatch: Any):
    """Boundary validation: gap in chunks raises ValueError before reading."""
    p = tmp_path / "boundary.bin"
    p.write_bytes(b"hello world")  # 11 bytes

    import backupguard.hashing as hashing_module

    # Mock FastCDC to return chunks with a gap (offset 5 is skipped)
    def fake_gap(path, min_size, avg_size, max_size):
        return [(0, 5), (10, 5)]  # gap between offset 5 and 10

    monkeypatch.setattr(hashing_module, "fastcdc", fake_gap)

    # Track open() calls — file must NOT be opened before boundary validation
    open_call_count = [0]
    original_open = open

    def counting_open(file, mode="rb", *args, **kwargs):
        if isinstance(file, (str, Path)) and str(file).endswith("boundary.bin"):
            open_call_count[0] += 1
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    with pytest.raises(ValueError, match="Invalid chunk coverage"):
        fingerprint_file(p)

    assert open_call_count[0] == 0, (
        "Expected no opens before boundary validation, got "
        f"{open_call_count[0]}"
    )


def test_silent_corruption_changes_hash(tmp_path: Path):
    p = tmp_path / "corrupt.bin"
    data = b"original content here"
    p.write_bytes(data)

    fp1 = fingerprint_file(p)

    # Modify content but keep size the same
    p.write_bytes(b"modified content here")

    fp2 = fingerprint_file(p)
    assert fp1.sha256 != fp2.sha256
    assert fp1.size == fp2.size


def test_reproducibility_same_config_identical(tmp_path: Path):
    p = tmp_path / "repro.bin"
    data = bytes(range(256)) * 50
    p.write_bytes(data)

    fp1 = fingerprint_file(p, min_size=4096, avg_size=8192, max_size=32768)
    fp2 = fingerprint_file(p, min_size=4096, avg_size=8192, max_size=32768)

    assert fp1.sha256 == fp2.sha256
    assert fp1.chunking_algorithm == fp2.chunking_algorithm
    assert [c.sha256 for c in fp1.chunks] == [c.sha256 for c in fp2.chunks]


def test_fingerprint_fields_present(tmp_path: Path):
    p = tmp_path / "fields.bin"
    p.write_bytes(b"test data for fields")
    fp = fingerprint_file(p)
    assert hasattr(fp, "path")
    assert hasattr(fp, "size")
    assert hasattr(fp, "sha256")
    assert hasattr(fp, "chunks")
    assert hasattr(fp, "chunking_algorithm")
    assert hasattr(fp, "fallback_reason")
    assert hasattr(fp, "chunking_version")
    assert hasattr(fp, "min_size")
    assert hasattr(fp, "avg_size")
    assert hasattr(fp, "max_size")


def test_chunk_boundary_exceeds_file_size_rejected(tmp_path: Path, monkeypatch: Any):
    """Chunk boundary exceeding file size raises ValueError before reading."""
    p = tmp_path / "boundary2.bin"
    p.write_bytes(b"hello world")  # 11 bytes

    import backupguard.hashing as hashing_module

    # Mock FastCDC to return chunks where the second exceeds file size
    # but both are within max_size
    def fake_oversized(path, min_size, avg_size, max_size):
        return [(0, 5), (5, 100)]  # second chunk exceeds 11-byte file

    monkeypatch.setattr(hashing_module, "fastcdc", fake_oversized)

    open_call_count = [0]
    original_open = open

    def counting_open(file, mode="rb", *args, **kwargs):
        if isinstance(file, (str, Path)) and str(file).endswith("boundary2.bin"):
            open_call_count[0] += 1
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    with pytest.raises(ValueError, match="Invalid chunk coverage"):
        fingerprint_file(p)

    assert open_call_count[0] == 0, (
        "Expected no opens before boundary validation, got "
        f"{open_call_count[0]}"
    )


def test_concurrent_modification_st_dev_checked(tmp_path: Path, monkeypatch: Any):
    p = tmp_path / "dev_change.bin"
    p.write_bytes(b"hello world")

    call_count = [0]

    def fake_stat(self):
        call_count[0] += 1
        if call_count[0] <= 2:
            return SimpleNamespace(st_size=11, st_mtime_ns=1000, st_ino=123, st_dev=1, st_ctime_ns=1000)
        return SimpleNamespace(st_size=11, st_mtime_ns=1000, st_ino=123, st_dev=2, st_ctime_ns=1000)

    monkeypatch.setattr(Path, "stat", fake_stat)

    with pytest.raises(UnstableFileError):
        fingerprint_file(p)


def test_large_file_smoke(tmp_path: Path):
    """Smoke test for a larger file (~1 MiB) to ensure no memory blowup."""
    p = tmp_path / "large.bin"
    data = bytes(range(256)) * 4096  # ~1 MiB
    p.write_bytes(data)

    fp = fingerprint_file(p)
    assert fp.size == len(data)
    assert fp.sha256 == hashlib.sha256(data).hexdigest()
    assert chunks_cover_file(fp.chunks, fp.size)


def test_manifest_compatible_serialization(tmp_path: Path):
    """Fingerprint fields should be JSON-serialisable for manifest storage."""
    p = tmp_path / "manifest.bin"
    p.write_bytes(b"manifest compatibility test")
    fp = fingerprint_file(p)

    import json

    serialisable = {
        "path": fp.path,
        "size": fp.size,
        "sha256": fp.sha256,
        "chunking_algorithm": fp.chunking_algorithm,
        "fallback_reason": fp.fallback_reason,
        "chunking_version": fp.chunking_version,
        "min_size": fp.min_size,
        "avg_size": fp.avg_size,
        "max_size": fp.max_size,
        "chunks": [
            {"offset": c.offset, "length": c.length, "sha256": c.sha256}
            for c in fp.chunks
        ],
    }
    json.dumps(serialisable)  # should not raise


# ------------------------------------------------------------------
# Additional edge-case tests
# ------------------------------------------------------------------


def test_chunk_file_returns_chunk_objects(tmp_path: Path):
    """chunk_file must return Chunk objects, not raw tuples."""
    p = tmp_path / "chunkobj.bin"
    p.write_bytes(bytes(range(256)) * 10)

    chunks, _, _ = chunk_file(p)
    assert all(isinstance(c, Chunk) for c in chunks)


def test_chunk_immutability(tmp_path: Path):
    """Chunk is a frozen dataclass — fields cannot be reassigned."""
    c = Chunk(0, 10, "abc")
    with pytest.raises(Exception):
        c.offset = 5


def test_fingerprint_immutability(tmp_path: Path):
    """Fingerprint is a frozen dataclass — fields cannot be reassigned."""
    p = tmp_path / "immutable.bin"
    p.write_bytes(b"test")
    fp = fingerprint_file(p)
    with pytest.raises(Exception):
        fp.size = 999


def test_fingerprint_missing_file_raises(tmp_path: Path):
    """fingerprint_file on a non-existent file raises FileNotFoundError."""
    p = tmp_path / "does_not_exist.bin"
    with pytest.raises(FileNotFoundError):
        fingerprint_file(p)


def test_custom_chunk_sizes(tmp_path: Path):
    """Custom min/avg/max sizes are accepted and recorded."""
    p = tmp_path / "custom.bin"
    p.write_bytes(bytes(range(256)) * 20)

    fp = fingerprint_file(p, min_size=1024, avg_size=2048, max_size=4096)
    assert fp.min_size == 1024
    assert fp.avg_size == 2048
    assert fp.max_size == 4096
    assert chunks_cover_file(fp.chunks, fp.size)


def test_require_fastcdc_success_when_available(tmp_path: Path, monkeypatch: Any):
    """require_fastcdc=True succeeds when FastCDC is available and works."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "success.bin"
    p.write_bytes(bytes(range(256)) * 10)

    # Mock FastCDC as available and returning one chunk covering the whole file
    def fake_fastcdc(path, min_size, avg_size, max_size):
        return [(0, p.stat().st_size)]

    monkeypatch.setattr(hashing_module, "fastcdc", fake_fastcdc)

    chunks, algo, reason = chunk_file(p, require_fastcdc=True)
    assert algo == FASTCDC
    assert reason is None
    assert len(chunks) == 1
    assert chunks[0].offset == 0
    assert chunks[0].length == p.stat().st_size


def test_fallback_reason_none_on_fastcdc_success(tmp_path: Path):
    """When FastCDC succeeds, fallback_reason is None."""
    p = tmp_path / "reason_none.bin"
    p.write_bytes(bytes(range(256)) * 10)

    _, algo, reason = chunk_file(p)
    if algo == FASTCDC:
        assert reason is None


def test_chunking_version_none_on_fixed_size(tmp_path: Path, monkeypatch: Any):
    """When fixed-size fallback is used, chunking_version is None."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "version_none.bin"
    p.write_bytes(bytes(range(256)) * 10)

    monkeypatch.setattr(hashing_module, "fastcdc", None)

    fp = fingerprint_file(p)
    assert fp.chunking_algorithm == FIXED_SIZE
    assert fp.chunking_version is None
    assert fp.fallback_reason == "fastcdc_not_installed"


def test_chunks_cover_file_unsorted_rejected():
    """Unsorted chunks (out of order) are rejected by coverage validation."""
    chunks = [Chunk(10, 5, "x"), Chunk(0, 5, "x")]
    assert chunks_cover_file(chunks, 15) is False


def test_chunks_cover_file_overlapping_rejected():
    """Overlapping chunks are rejected by coverage validation."""
    chunks = [Chunk(0, 10, "x"), Chunk(5, 5, "x")]
    assert chunks_cover_file(chunks, 15) is False


def test_fingerprint_equality_same_file(tmp_path: Path):
    """Fingerprinting the same file twice produces equal Fingerprint objects."""
    p = tmp_path / "equal.bin"
    p.write_bytes(b"equality test data")

    fp1 = fingerprint_file(p)
    fp2 = fingerprint_file(p)
    assert fp1 == fp2


def test_exact_multiple_of_max_size(tmp_path: Path):
    """File size exactly equal to max_size produces correct coverage."""
    p = tmp_path / "exact.bin"
    data = bytes(range(256)) * 256  # 65536 bytes = 64 KiB = max_size
    p.write_bytes(data)

    fp = fingerprint_file(p, min_size=65536, avg_size=65536, max_size=65536)
    assert fp.size == 65536
    assert chunks_cover_file(fp.chunks, fp.size)


def test_sha256_file_not_found(tmp_path: Path):
    """sha256_file raises FileNotFoundError for missing file."""
    p = tmp_path / "missing.bin"
    with pytest.raises(FileNotFoundError):
        sha256_file(p)


# ------------------------------------------------------------------
# Additional tests for fourth code review fixes
# ------------------------------------------------------------------


def test_conflicting_algorithm_config_rejected(tmp_path: Path):
    """require_fastcdc=True with use_fastcdc=False raises InvalidChunkParameterError."""
    p = tmp_path / "conflict.bin"
    p.write_bytes(b"hello world")

    with pytest.raises(InvalidChunkParameterError, match="Conflicting chunking configuration"):
        fingerprint_file(p, require_fastcdc=True, use_fastcdc=False)

    with pytest.raises(InvalidChunkParameterError, match="Conflicting chunking configuration"):
        chunk_file(p, require_fastcdc=True, use_fastcdc=False)


def test_boolean_chunk_parameters_rejected(tmp_path: Path):
    """Boolean values are not valid chunk sizes."""
    p = tmp_path / "bool.bin"
    p.write_bytes(b"hello world")

    with pytest.raises(InvalidChunkParameterError):
        fingerprint_file(p, min_size=True, avg_size=1024, max_size=2048)
    with pytest.raises(InvalidChunkParameterError):
        fingerprint_file(p, min_size=512, avg_size=False, max_size=2048)
    with pytest.raises(InvalidChunkParameterError):
        fingerprint_file(p, min_size=512, avg_size=1024, max_size=True)


def test_max_size_enforced_on_boundaries(tmp_path: Path, monkeypatch: Any):
    """A raw boundary exceeding max_size raises InvalidChunkParameterError before reading."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "maxsize.bin"
    p.write_bytes(b"hello world")  # 11 bytes

    # Mock FastCDC to return a chunk larger than max_size (use small max_size)
    def fake_oversized(path, min_size, avg_size, max_size):
        return [(0, 9999)]  # exceeds max_size=1024

    monkeypatch.setattr(hashing_module, "fastcdc", fake_oversized)

    # Track open() calls — nothing may be read before max_size validation.
    open_call_count = [0]
    original_open = open

    def counting_open(file, mode="rb", *args, **kwargs):
        if isinstance(file, (str, Path)) and str(file).endswith("maxsize.bin"):
            open_call_count[0] += 1
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    with pytest.raises(
        InvalidChunkParameterError, match="exceeds maximum allowed size"
    ):
        fingerprint_file(p, min_size=64, avg_size=256, max_size=1024)

    assert open_call_count[0] == 0, (
        "file must not be opened before max_size validation, "
        f"got {open_call_count[0]} opens"
    )


def test_validation_before_hashing(tmp_path: Path, monkeypatch: Any):
    """Invalid parameters are rejected before the file is opened."""
    p = tmp_path / "nohash.bin"
    p.write_bytes(b"hello world")

    open_call_count = [0]
    original_open = open

    def counting_open(file, mode="rb", *args, **kwargs):
        if isinstance(file, (str, Path)) and str(file).endswith("nohash.bin"):
            open_call_count[0] += 1
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    with pytest.raises(InvalidChunkParameterError):
        fingerprint_file(p, min_size=0, avg_size=1024, max_size=2048)

    assert open_call_count[0] == 0, (
        f"Expected 0 opens (validation before hashing), got {open_call_count[0]}"
    )


def test_os_error_propagates_during_fastcdc(tmp_path: Path, monkeypatch: Any):
    """OSError from FastCDC boundary generation propagates unchanged, not converted to fallback."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "oserror.bin"
    p.write_bytes(b"hello world")

    def boom_oserror(path, min_size, avg_size, max_size):
        raise OSError("simulated storage error")

    monkeypatch.setattr(hashing_module, "fastcdc", boom_oserror)

    # OSError must propagate, not become FixedSize fallback
    with pytest.raises(OSError, match="simulated storage error"):
        chunk_file(p, require_fastcdc=False)


def test_memory_error_propagates_during_fastcdc(tmp_path: Path, monkeypatch: Any):
    """MemoryError from FastCDC boundary generation propagates unchanged."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "memerr.bin"
    p.write_bytes(b"hello world")

    def boom_memory(path, min_size, avg_size, max_size):
        raise MemoryError("simulated memory error")

    monkeypatch.setattr(hashing_module, "fastcdc", boom_memory)

    with pytest.raises(MemoryError, match="simulated memory error"):
        chunk_file(p, require_fastcdc=False)


def test_unstable_file_error_propagates_during_fastcdc(tmp_path: Path, monkeypatch: Any):
    """UnstableFileError from FastCDC boundary generation propagates unchanged."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "unstable.bin"
    p.write_bytes(b"hello world")

    def boom_unstable(path, min_size, avg_size, max_size):
        raise UnstableFileError("simulated unstable file")

    monkeypatch.setattr(hashing_module, "fastcdc", boom_unstable)

    with pytest.raises(UnstableFileError, match="simulated unstable file"):
        chunk_file(p, require_fastcdc=False)


# ------------------------------------------------------------------
# Additional tests for Issue fixes (third code review)
# ------------------------------------------------------------------


def test_use_fastcdc_false_explicit_fixed_size(tmp_path: Path, monkeypatch: Any):
    """use_fastcdc=False selects fixed-size without simulating FastCDC failure."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "fixed.bin"
    p.write_bytes(bytes(range(256)) * 10)

    # Even if FastCDC were available, use_fastcdc=False skips it entirely.
    monkeypatch.setattr(hashing_module, "fastcdc", lambda *a, **k: [(0, 999)])

    chunks, algo, reason = chunk_file(p, use_fastcdc=False)
    assert algo == FIXED_SIZE
    assert reason == "user_selected_fixed_size"
    assert chunks_cover_file(chunks, p.stat().st_size)


def test_non_integer_chunk_parameters_rejected(tmp_path: Path):
    """Non-integer chunk sizes raise InvalidChunkParameterError before file access."""
    p = tmp_path / "typed.bin"
    p.write_bytes(b"hello")

    with pytest.raises(InvalidChunkParameterError):
        chunk_file(p, min_size="4k", avg_size=1024, max_size=2048)
    with pytest.raises(InvalidChunkParameterError):
        chunk_file(p, min_size=512, avg_size=None, max_size=2048)
    with pytest.raises(InvalidChunkParameterError):
        chunk_file(p, min_size=512, avg_size=1024, max_size="big")


def test_file_reading_error_not_converted_to_fastcdc_failure(
    tmp_path: Path, monkeypatch: Any
):
    """UnstableFileError from file reading must NOT trigger FastCDC fallback.

    FastCDC boundary generation and file reading are separate stages.
    A read error must propagate unchanged, not become FastCDCUnavailableError.
    """
    import backupguard.hashing as hashing_module

    p = tmp_path / "readerrcrash.bin"
    p.write_bytes(b"hello world")

    # Mock FastCDC to succeed with valid boundaries
    def fake_fastcdc(path, min_size, avg_size, max_size):
        return [(0, p.stat().st_size)]

    monkeypatch.setattr(hashing_module, "fastcdc", fake_fastcdc)

    # Mock open to return half the data on the read call (simulating read error)
    class HalfReadFile:
        def __init__(self, real_file):
            self._real = real_file

        def seek(self, offset, whence=0):
            return self._real.seek(offset, whence)

        def read(self, n=-1):
            data = self._real.read(n)
            return data[: max(0, len(data) // 2)]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._real.close()
            return False

    original_open = open

    def fake_open(file, mode="rb", *args, **kwargs):
        real = original_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, Path)) and str(file).endswith("readerrcrash.bin"):
            return HalfReadFile(real)
        return real

    monkeypatch.setattr("builtins.open", fake_open)

    # UnstableFileError must propagate, NOT be converted to FastCDCUnavailableError
    with pytest.raises(UnstableFileError):
        chunk_file(p, require_fastcdc=True)


def test_malformed_boundary_validated_before_reading(tmp_path: Path, monkeypatch: Any):
    """Invalid chunk boundaries raise ValueError before any chunk data is read.

    A boundary requesting more bytes than the file contains must be rejected
    during boundary validation, not after attempting to read it.
    chunk_file() does not call sha256_file(), so the file must not be opened
    at all when validation fails.
    """
    import backupguard.hashing as hashing_module

    p = tmp_path / "boundarycrash.bin"
    p.write_bytes(b"hello world")  # 11 bytes

    # Mock FastCDC to return chunks with a gap (passes max_size, fails coverage)
    def fake_gap(path, min_size, avg_size, max_size):
        return [(0, 5), (10, 5)]  # gap between offset 5 and 10

    monkeypatch.setattr(hashing_module, "fastcdc", fake_gap)

    # Track whether open() was called — it should NOT be, because validation
    # happens before reading.
    open_call_count = [0]
    original_open = open

    def counting_open(file, mode="rb", *args, **kwargs):
        if isinstance(file, (str, Path)) and str(file).endswith("boundarycrash.bin"):
            open_call_count[0] += 1
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    with pytest.raises(ValueError, match="Invalid chunk coverage"):
        chunk_file(p)

    assert open_call_count[0] == 0, (
        "chunk_file must not open the file when boundary validation fails, "
        f"got {open_call_count[0]} opens"
    )


def test_file_opened_once_for_chunk_reading(tmp_path: Path, monkeypatch: Any):
    """The file handle is opened exactly once for all chunk reads.

    Regression test for the per-chunk open/close performance issue.
    Uses use_fastcdc=False since FastCDC is not installed on this machine.
    """
    p = tmp_path / "once.bin"
    data = bytes(range(256)) * 40  # ~10 KB, multiple fixed-size chunks
    p.write_bytes(data)

    open_call_count = [0]
    original_open = open

    def counting_open(file, mode="rb", *args, **kwargs):
        if isinstance(file, (str, Path)) and str(file).endswith("once.bin"):
            open_call_count[0] += 1
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    chunks, algo, _ = chunk_file(p, use_fastcdc=False)
    assert algo == FIXED_SIZE
    assert open_call_count[0] == 1, f"Expected 1 open, got {open_call_count[0]}"
    assert chunks_cover_file(chunks, p.stat().st_size)


def test_chunking_version_none_when_fastcdc_not_used(tmp_path: Path):
    """chunking_version is None when FastCDC is not the selected algorithm."""
    p = tmp_path / "noversion.bin"
    p.write_bytes(b"hello world")

    fp = fingerprint_file(p, use_fastcdc=False)
    assert fp.chunking_algorithm == FIXED_SIZE
    assert fp.chunking_version is None
    assert fp.fallback_reason == "user_selected_fixed_size"


def test_fingerprint_requires_fastcdc_with_use_fastcdc_false_raises(
    tmp_path: Path, monkeypatch: Any
):
    """require_fastcdc=True with use_fastcdc=False is a conflicting configuration
    and must raise InvalidChunkParameterError, protecting ablation benchmark validity."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "strict.bin"
    p.write_bytes(b"hello world")

    monkeypatch.setattr(hashing_module, "fastcdc", None)

    with pytest.raises(InvalidChunkParameterError, match="Conflicting chunking configuration"):
        chunk_file(p, require_fastcdc=True, use_fastcdc=False)

    with pytest.raises(InvalidChunkParameterError, match="Conflicting chunking configuration"):
        fingerprint_file(p, require_fastcdc=True, use_fastcdc=False)


# ------------------------------------------------------------------
# Regression tests: consistent hashes, FastCDC limits, resized files
# ------------------------------------------------------------------


@pytest.mark.parametrize("rewrite_before_open", [1, 2])
def test_file_and_chunk_hashes_describe_same_bytes(
    tmp_path: Path, monkeypatch: Any, rewrite_before_open: int
):
    """A same-size rewrite with restored mtime cannot split the two hashes.

    The rewrite happens just before the Nth open, so N=2 lands between two
    passes if fingerprinting ever goes back to reading the file twice.
    """
    p = tmp_path / "rewrite.bin"
    p.write_bytes(b"A" * 5000)
    st = p.stat()

    open_call_count = [0]
    original_open = open

    def rewriting_open(file, mode="r", *args, **kwargs):
        if str(file) == str(p):
            open_call_count[0] += 1
            if open_call_count[0] == rewrite_before_open:
                with original_open(p, "wb") as fh:
                    fh.write(b"B" * 5000)
                os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", rewriting_open)

    try:
        fp = fingerprint_file(p, min_size=4096, avg_size=5000, max_size=8192, use_fastcdc=False)
    except UnstableFileError:
        return  # POSIX ctime exposes the rewrite, which is also correct

    assert len(fp.chunks) == 1
    assert fp.sha256 == fp.chunks[0].sha256


def test_file_hash_matches_sha256_file_across_many_chunks(tmp_path: Path):
    p = tmp_path / "many.bin"
    p.write_bytes(bytes(range(256)) * 1000)

    fp = fingerprint_file(p, min_size=4 * 1024, avg_size=16 * 1024, max_size=64 * 1024)
    assert len(fp.chunks) > 1
    assert fp.sha256 == sha256_file(p)


@pytest.mark.parametrize(
    "sizes, name",
    [
        ((63, 256, 1024), "min_size"),
        ((64, 255, 1024), "avg_size"),
        ((64, 256, 1023), "max_size"),
        ((67_108_865, 67_108_865, 67_108_865), "min_size"),
        ((64, 268_435_457, 268_435_457), "avg_size"),
        ((64, 256, 1_073_741_825), "max_size"),
    ],
)
def test_sizes_outside_fastcdc_limits_rejected(
    tmp_path: Path, sizes: tuple[int, int, int], name: str
):
    """Out-of-range sizes are an error, not a silent switch to fixed-size."""
    p = tmp_path / "limits.bin"
    p.write_bytes(b"hello world")

    for func in (chunk_file, fingerprint_file):
        with pytest.raises(InvalidChunkParameterError, match=f"<= {name} <="):
            func(p, *sizes)


def test_smallest_fastcdc_sizes_accepted(tmp_path: Path):
    pytest.importorskip("fastcdc")
    p = tmp_path / "smallest.bin"
    p.write_bytes(bytes(range(256)) * 20)

    _, algo, reason = chunk_file(p, 64, 256, 1024, require_fastcdc=True)
    assert algo == FASTCDC
    assert reason is None


def test_fastcdc_limits_do_not_apply_to_fixed_size(tmp_path: Path):
    p = tmp_path / "small_fixed.bin"
    p.write_bytes(b"hello world")

    chunks, algo, _ = chunk_file(p, 1, 4, 4, use_fastcdc=False)
    assert algo == FIXED_SIZE
    assert [c.length for c in chunks] == [4, 4, 3]


def test_fallback_reason_names_exception_without_message(
    tmp_path: Path, monkeypatch: Any
):
    """A bare AssertionError still leaves a usable fallback reason."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "bare.bin"
    p.write_bytes(b"hello world")

    def boom(*args, **kwargs):
        raise AssertionError

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    _, _, reason = chunk_file(p)
    assert reason == "fastcdc_error: AssertionError()"


@pytest.mark.parametrize("func", [chunk_file, fingerprint_file])
@pytest.mark.parametrize("new_size", [5, 20])
def test_file_resized_before_fastcdc_reads_it(
    tmp_path: Path, monkeypatch: Any, func: Any, new_size: int
):
    """Boundaries for a resized file raise UnstableFileError, not ValueError."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "resized.bin"
    p.write_bytes(b"hello world")  # 11 bytes

    def resizing_fastcdc(path, min_size, avg_size, max_size):
        p.write_bytes(b"x" * new_size)
        return [(0, new_size)]

    monkeypatch.setattr(hashing_module, "fastcdc", resizing_fastcdc)

    with pytest.raises(UnstableFileError):
        func(p)


def test_file_truncated_to_empty_is_not_a_fastcdc_failure(
    tmp_path: Path, monkeypatch: Any
):
    """FastCDC cannot map an empty file; the cause is the file changing."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "truncated.bin"
    p.write_bytes(b"hello world")

    def truncating_fastcdc(path, min_size, avg_size, max_size):
        p.write_bytes(b"")
        raise ValueError("cannot mmap an empty file")

    monkeypatch.setattr(hashing_module, "fastcdc", truncating_fastcdc)

    with pytest.raises(UnstableFileError):
        chunk_file(p, require_fastcdc=True)


def test_folder_is_not_fingerprinted_as_empty_file(tmp_path: Path):
    with pytest.raises(OSError):
        fingerprint_file(tmp_path)


def test_unreadable_empty_file_raises(tmp_path: Path, monkeypatch: Any):
    p = tmp_path / "locked.bin"
    p.write_bytes(b"")

    def denied(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr("builtins.open", denied)
    with pytest.raises(PermissionError):
        fingerprint_file(p)


def test_os_error_caused_by_shrinking_file_is_unstable(tmp_path: Path, monkeypatch: Any):
    """Windows reports mapping a shrinking file as "not enough memory"."""
    import backupguard.hashing as hashing_module

    p = tmp_path / "shrinking.bin"
    p.write_bytes(b"hello world")

    def shrinking_fastcdc(path, min_size, avg_size, max_size):
        p.write_bytes(b"hi")
        raise OSError(12, "Not enough memory resources are available")

    monkeypatch.setattr(hashing_module, "fastcdc", shrinking_fastcdc)
    with pytest.raises(UnstableFileError):
        fingerprint_file(p)


# ------------------------------------------------------------------
# New tests for compact JSON persistence and new default chunk sizes
# ------------------------------------------------------------------


def test_default_chunk_sizes_are_256kib_1mib_4mib(tmp_path: Path):
    """Default chunking parameters changed to 256 KiB / 1 MiB / 4 MiB."""
    p = tmp_path / "defaults.bin"
    p.write_bytes(b"hello world")

    fp = fingerprint_file(p)
    assert fp.min_size == 256 * 1024
    assert fp.avg_size == 1 * 1024 * 1024
    assert fp.max_size == 4 * 1024 * 1024


def test_chunk_file_defaults_are_256kib_1mib_4mib(tmp_path: Path):
    """chunk_file defaults match the new defaults."""
    p = tmp_path / "defaults.bin"
    p.write_bytes(b"hello world")

    chunks, algo, reason = chunk_file(p)
    assert len(chunks) == 1
    assert chunks[0].length == 11
    assert algo in (FASTCDC, FIXED_SIZE)


def test_evaluation_config_still_available(tmp_path: Path):
    """The AC-25 evaluation configuration (4 KiB / 16 KiB / 64 KiB) still works."""
    p = tmp_path / "eval.bin"
    p.write_bytes(bytes(range(256)) * 40)  # 10 KiB

    fp = fingerprint_file(p, min_size=4 * 1024, avg_size=16 * 1024, max_size=64 * 1024)
    assert fp.min_size == 4 * 1024
    assert fp.avg_size == 16 * 1024
    assert fp.max_size == 64 * 1024
    assert chunks_cover_file(fp.chunks, fp.size)


def test_fingerprint_defaults_recorded_in_manifest_entry(tmp_path: Path):
    """Fingerprint records new default chunking parameters."""
    p = tmp_path / "defaults.bin"
    p.write_bytes(b"hello world")

    fp = fingerprint_file(p)
    entry_dict = {
        "path": "defaults.bin",
        "size": fp.size,
        "mtime_ns": fp.mtime_ns,
        "sha256": fp.sha256,
        "chunks": [
            {"offset": c.offset, "length": c.length, "sha256": c.sha256}
            for c in fp.chunks
        ],
        "chunking_algorithm": fp.chunking_algorithm,
        "chunking_version": fp.chunking_version,
        "fallback_reason": fp.fallback_reason,
        "min_size": fp.min_size,
        "avg_size": fp.avg_size,
        "max_size": fp.max_size,
    }
    entry = ManifestEntry.from_dict(entry_dict)
    assert entry.min_size == 256 * 1024
    assert entry.avg_size == 1 * 1024 * 1024
    assert entry.max_size == 4 * 1024 * 1024


def test_compact_json_persistence(tmp_path: Path):
    """Manifest files are written as compact JSON (no indentation)."""
    import json

    ks = KeyStore()
    ks.add_key("k1", base64.b64encode(b"a" * 32).decode())

    p = tmp_path / "test.bin"
    p.write_bytes(b"hello world")
    fp = fingerprint_file(p)
    m = build_manifest(
        dataset_id="ds-test",
        manifest_version=1,
        previous_manifest_hash=None,
        hmac_key_id="k1",
        fingerprints={"test.bin": fp},
        keystore=ks,
    )

    manifest_path = tmp_path / "v1.json"
    from backupguard.storage import atomic_write_json

    atomic_write_json(manifest_path, m.to_dict())

    written = manifest_path.read_text(encoding="utf-8")
    assert ": " not in written
    assert ", " not in written
    parsed = json.loads(written)
    assert parsed["manifest_version"] == 1


def test_ac25_config_gives_10000_real_fastcdc_chunks(tmp_path: Path):
    """160 MiB at 4/16/64 KiB gives the 10,000 chunks AC-25 needs.

    The data must be random: on a repeating pattern FastCDC finds no
    boundaries, so every chunk is identical and has the maximum size.
    """
    p = tmp_path / "eval.bin"
    rng = random.Random(42)
    with open(p, "wb") as fh:
        for _ in range(160):
            fh.write(rng.randbytes(1024 * 1024))

    fp = fingerprint_file(p, 4 * 1024, 16 * 1024, 64 * 1024, require_fastcdc=True)
    assert fp.chunking_algorithm == FASTCDC
    assert len({c.sha256 for c in fp.chunks}) == len(fp.chunks) >= 10_000


def test_backward_compatible_reads_indented_manifest(tmp_path: Path):
    """Old indented JSON manifests are still readable."""
    import json

    p = tmp_path / "fp.bin"
    p.write_bytes(b"hello world")
    fp = fingerprint_file(p)
    ks = KeyStore()
    ks.add_key("k1", base64.b64encode(b"a" * 32).decode())
    m = build_manifest(
        dataset_id="ds-test",
        manifest_version=1,
        previous_manifest_hash=None,
        hmac_key_id="k1",
        fingerprints={"fp.bin": fp},
        keystore=ks,
    )
    indented_path = tmp_path / "old_style.json"
    indented_path.write_text(json.dumps(m.to_dict(), indent=2), encoding="utf-8")

    data = json.loads(indented_path.read_text(encoding="utf-8"))
    restored = Manifest.from_dict(data)
    assert restored.manifest_version == 1
    assert restored.dataset_id == "ds-test"


@pytest.mark.parametrize("use_fastcdc", [True, False])
def test_every_chunk_hash_matches_its_bytes(tmp_path: Path, use_fastcdc: bool):
    """L2 and L3 rely on every chunk hash, not only the first."""
    data = random.Random(42).randbytes(300_000)
    p = tmp_path / "many.bin"
    p.write_bytes(data)
    chunks, _, _ = chunk_file(p, 4096, 16384, 65536, use_fastcdc=use_fastcdc)
    assert len(chunks) > 3
    for c in chunks:
        assert c.sha256 == hashlib.sha256(data[c.offset : c.offset + c.length]).hexdigest()


def test_paths_longer_than_260_characters(tmp_path: Path):
    p = tmp_path.joinpath(*["d" * 60] * 5, "file.bin")
    long_path(p.parent).mkdir(parents=True)
    long_path(p).write_bytes(b"hello")

    fp = fingerprint_file(p, require_fastcdc=True)
    assert fp.path == str(p)  # recorded as given, without the Windows prefix
    assert fp.sha256 == sha256_file(p) == hashlib.sha256(b"hello").hexdigest()
    assert chunk_file(p)[0] == fp.chunks
