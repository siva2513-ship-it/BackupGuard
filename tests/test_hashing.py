"""Tests for hashing/chunking (MVP hour 4).

Per MVP build notes:
- Chunks cover each file exactly; no gaps.
- Same input gives same output.
- Empty, one-byte, minimum-size, and larger-than-maximum files work.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from backupguard.hashing import (
    BLOCK_SIZE,
    Chunk,
    Fingerprint,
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
    assert chunk_file(p) == []


def test_chunk_one_byte(tmp_path: Path):
    p = tmp_path / "one.txt"
    p.write_bytes(b"x")
    chunks = chunk_file(p)
    assert len(chunks) == 1
    assert chunks[0].offset == 0
    assert chunks[0].length == 1
    assert chunks[0].sha256 == hashlib.sha256(b"x").hexdigest()


def test_chunks_cover_file_exactly(tmp_path: Path):
    # File larger than max chunk size to force multiple chunks.
    p = tmp_path / "big.bin"
    data = bytes(range(256)) * 100  # 25 KB
    p.write_bytes(data)

    chunks = chunk_file(p, min_size=1024, avg_size=4096, max_size=8192)
    assert chunks_cover_file(chunks, len(data))
    assert chunks[0].offset == 0
    assert chunks[-1].offset + chunks[-1].length == len(data)

    # No gaps between consecutive chunks
    for prev, curr in zip(chunks, chunks[1:]):
        assert curr.offset == prev.offset + prev.length


def test_same_input_same_chunks(tmp_path: Path):
    p = tmp_path / "det.bin"
    data = bytes(range(256)) * 50
    p.write_bytes(data)

    c1 = chunk_file(p)
    c2 = chunk_file(p)
    assert c1 == c2


def test_different_input_different_chunks(tmp_path: Path):
    p1 = tmp_path / "a.bin"
    p2 = tmp_path / "b.bin"
    p1.write_bytes(b"aaaabbbb")
    p2.write_bytes(b"aaaabbbc")
    assert chunk_file(p1) != chunk_file(p2)


def test_fingerprint_file(tmp_path: Path):
    p = tmp_path / "fp.bin"
    data = b"fingerprint me" * 100
    p.write_bytes(data)

    fp = fingerprint_file(p)
    assert isinstance(fp, Fingerprint)
    assert fp.size == len(data)
    assert fp.sha256 == hashlib.sha256(data).hexdigest()
    assert chunks_cover_file(fp.chunks, fp.size)


def test_fingerprint_empty_file(tmp_path: Path):
    p = tmp_path / "fp_empty.bin"
    p.write_bytes(b"")
    fp = fingerprint_file(p)
    assert fp.size == 0
    assert fp.sha256 == hashlib.sha256(b"").hexdigest()
    assert fp.chunks == []
