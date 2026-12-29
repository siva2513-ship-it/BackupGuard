"""Tests for hashing/chunking (MVP hour 4).

Per MVP build notes:
- Chunks cover each file exactly; no gaps.
- Same input gives same output.
- Empty, one-byte, minimum-size, and larger-than-maximum files work.
- Concurrent modification, invalid parameters, incomplete reads and
  FastCDC fallback are handled correctly.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backupguard.hashing import (
    Chunk,
    FASTCDC,
    FIXED_SIZE,
    Fingerprint,
    InvalidChunkParameterError,
    UnstableFileError,
    chunk_file,
    chunks_cover_file,
    fingerprint_file,
    sha256_file,
)


def test_sha256_matches_hashlib(tmp_path: Path):
    p = tmp_path / "data.bin"
    data = bytes(range(256)) * 4
    p.write_bytes(data)
    assert sha256_file(p) == hashlib.sha256(data).hexdigest()


def test_sha256_empty_file(tmp_path: Path):
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    assert sha256_file(p) == hashlib.sha256(b"").hexdigest()


def test_chunk_empty_file_returns_none(tmp_path: Path):
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    chunks, algo = chunk_file(p)
    assert chunks == []
    assert algo == FASTCDC


def test_chunk_one_byte(tmp_path: Path):
    p = tmp_path / "one.txt"
    p.write_bytes(b"x")
    chunks, algo = chunk_file(p)
    assert len(chunks) == 1
    assert chunks[0].offset == 0
    assert chunks[0].length == 1
    assert chunks[0].sha256 == hashlib.sha256(b"x").hexdigest()
    assert algo in (FASTCDC, FIXED_SIZE)


def test_chunks_cover_file_exactly(tmp_path: Path):
    p = tmp_path / "big.bin"
    data = bytes(range(256)) * 100  # 25 KB
    p.write_bytes(data)

    chunks, algo = chunk_file(p, min_size=1024, avg_size=4096, max_size=8192)
    assert chunks_cover_file(chunks, len(data))
    assert chunks[0].offset == 0
    assert chunks[-1].offset + chunks[-1].length == len(data)

    for prev, curr in zip(chunks, chunks[1:]):
        assert curr.offset == prev.offset + prev.length


def test_same_input_same_chunks(tmp_path: Path):
    p = tmp_path / "det.bin"
    data = bytes(range(256)) * 50
    p.write_bytes(data)

    c1, a1 = chunk_file(p)
    c2, a2 = chunk_file(p)
    assert c1 == c2
    assert a1 == a2


def test_different_input_different_chunks(tmp_path: Path):
    p1 = tmp_path / "a.bin"
    p2 = tmp_path / "b.bin"
    p1.write_bytes(b"aaaabbbb")
    p2.write_bytes(b"aaaabbbc")
    c1, _ = chunk_file(p1)
    c2, _ = chunk_file(p2)
    assert c1 != c2


def test_fingerprint_file(tmp_path: Path):
    p = tmp_path / "fp.bin"
    data = b"fingerprint me" * 100
    p.write_bytes(data)

    fp = fingerprint_file(p)
    assert isinstance(fp, Fingerprint)
    assert fp.size == len(data)
    assert fp.sha256 == hashlib.sha256(data).hexdigest()
    assert fp.chunking_algorithm in (FASTCDC, FIXED_SIZE)
    assert fp.min_size == 4 * 1024
    assert fp.avg_size == 16 * 1024
    assert fp.max_size == 64 * 1024
    assert chunks_cover_file(fp.chunks, fp.size)


def test_fingerprint_empty_file(tmp_path: Path):
    p = tmp_path / "fp_empty.bin"
    p.write_bytes(b"")
    fp = fingerprint_file(p)
    assert fp.size == 0
    assert fp.sha256 == hashlib.sha256(b"").hexdigest()
    assert fp.chunks == []
    assert fp.chunking_algorithm == FASTCDC


def test_chunks_cover_file_rejects_bad_chunks():
    assert chunks_cover_file([], 0) is True
    assert chunks_cover_file([Chunk(0, 5, "x")], 0) is False
    assert chunks_cover_file([], 10) is False
    assert chunks_cover_file([Chunk(5, 5, "x")], 10) is False  # doesn't start at 0
    assert chunks_cover_file([Chunk(0, 5, "x"), Chunk(10, 5, "x")], 15) is False  # gap
    assert chunks_cover_file([Chunk(0, 5, "x"), Chunk(5, 0, "x")], 10) is False  # zero length
    assert chunks_cover_file([Chunk(0, 5, "x"), Chunk(-1, 5, "x")], 10) is False  # negative offset
    assert chunks_cover_file([Chunk(0, 10, "x")], 10) is True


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
            return SimpleNamespace(st_size=11, st_mtime_ns=1000, st_ino=123)
        return SimpleNamespace(st_size=11, st_mtime_ns=2000, st_ino=123)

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


def test_fastcdc_fallback_records_algorithm(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    def boom(*args, **kwargs):
        raise RuntimeError("fastcdc blocked")

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    chunks, algo = chunk_file(p)
    assert algo == FIXED_SIZE
    assert chunks_cover_file(chunks, p.stat().st_size)


def test_require_fastcdc_raises_on_fallback(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    def boom(*args, **kwargs):
        raise RuntimeError("fastcdc blocked")

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    with pytest.raises(RuntimeError):
        chunk_file(p, require_fastcdc=True)


def test_fingerprint_requires_fastcdc(tmp_path: Path, monkeypatch: Any):
    import backupguard.hashing as hashing_module

    p = tmp_path / "f.bin"
    p.write_bytes(bytes(range(256)) * 10)

    def boom(*args, **kwargs):
        raise RuntimeError("fastcdc blocked")

    monkeypatch.setattr(hashing_module, "fastcdc", boom)

    with pytest.raises(RuntimeError):
        fingerprint_file(p, require_fastcdc=True)
