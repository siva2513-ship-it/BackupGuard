"""Tests for LocalDirStore (MVP hours 2-3).

The same suite will later run against S3Store with moto.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backupguard.storage import LocalDirStore, MARKER_FILE


@pytest.fixture
def store(tmp_path: Path) -> LocalDirStore:
    root = tmp_path / "store"
    root.mkdir()
    return LocalDirStore(root)


def test_initialize_creates_marker(tmp_path: Path):
    root = tmp_path / "store"
    store = LocalDirStore(root)
    info = store.initialize()

    marker = root / MARKER_FILE
    assert marker.exists()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert "store_id" in data
    assert data["kind"] == "local"
    assert info.reachable is True
    assert info.kind == "local"
    assert info.store_id == data["store_id"]


def test_put_and_head(store: LocalDirStore, tmp_path: Path):
    store.initialize()
    source = tmp_path / "source.txt"
    source.write_text("hello backup", encoding="utf-8")

    obj = store.put("data/v000001/file.txt", source)
    assert obj.path == "data/v000001/file.txt"
    assert obj.size == len("hello backup")
    assert obj.version_id is not None

    head = store.head("data/v000001/file.txt")
    assert head is not None
    assert head.size == obj.size
    assert head.version_id == obj.version_id


def test_put_never_overwrites(store: LocalDirStore, tmp_path: Path):
    store.initialize()
    source = tmp_path / "source.txt"
    source.write_text("first", encoding="utf-8")
    store.put("data/v000001/file.txt", source)

    source.write_text("second", encoding="utf-8")
    with pytest.raises(Exception):
        store.put("data/v000001/file.txt", source)


def test_head_missing_returns_none(store: LocalDirStore):
    store.initialize()
    assert store.head("data/v000001/missing.txt") is None


def test_list_returns_all_objects(store: LocalDirStore, tmp_path: Path):
    store.initialize()
    (store.root / "backups" / "ds1" / "data" / "v000001").mkdir(parents=True)
    (store.root / "backups" / "ds1" / "data" / "v000001" / "a.txt").write_text("a")
    (store.root / "backups" / "ds1" / "data" / "v000001" / "sub").mkdir(parents=True)
    (store.root / "backups" / "ds1" / "data" / "v000001" / "sub" / "b.txt").write_text("b")
    (store.root / "other.txt").write_text("c")

    all_objs = store.list()
    paths = {o.path for o in all_objs}
    assert "backups/ds1/data/v000001/a.txt" in paths
    assert "backups/ds1/data/v000001/sub/b.txt" in paths
    assert "other.txt" in paths

    prefixed = store.list("backups/ds1/")
    prefixed_paths = {o.path for o in prefixed}
    assert "backups/ds1/data/v000001/a.txt" in prefixed_paths
    assert "other.txt" not in prefixed_paths


def test_get_and_get_range(store: LocalDirStore, tmp_path: Path):
    store.initialize()
    content = bytes(range(256)) * 4
    source = tmp_path / "big.bin"
    source.write_bytes(content)
    store.put("data/v000001/big.bin", source)

    assert store.get("data/v000001/big.bin") == content
    assert store.get_range("data/v000001/big.bin", offset=10, length=5) == content[10:15]


def test_missing_marker_means_unreachable(tmp_path: Path):
    root = tmp_path / "store"
    root.mkdir()  # directory exists but no marker
    store = LocalDirStore(root)
    info = store.info()
    assert info.reachable is False
    assert info.store_id == ""
