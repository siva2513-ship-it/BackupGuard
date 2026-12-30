"""Tests for LocalDirStore (MVP hours 2-3).

The same suite will later run against S3Store with moto.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from backupguard.status import MISSING, PERMISSION_DENIED, UNREACHABLE
from backupguard.storage import (
    MARKER_FILE,
    TEMP_PREFIX,
    InvalidObjectPath,
    LocalDirStore,
    ObjectNotFound,
    SourceReadError,
    StoreError,
    StorePermissionDenied,
    StoreUnreachable,
    long_path,
    retry_if_in_use,
)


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
    with pytest.raises(StoreError, match="already exists"):
        store.put("data/v000001/file.txt", source)
    assert store.get("data/v000001/file.txt") == b"first"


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


@pytest.fixture
def filled(store: LocalDirStore, tmp_path: Path) -> LocalDirStore:
    """A store holding one object, ``data/file.txt``."""
    store.initialize()
    source = tmp_path / "source.txt"
    source.write_bytes(b"hello")
    store.put("data/file.txt", source)
    return store


OPERATIONS = {
    "head": lambda s, src: s.head("data/file.txt"),
    "list": lambda s, src: s.list(),
    "get": lambda s, src: s.get("data/file.txt"),
    "get_range": lambda s, src: s.get_range("data/file.txt", 0, 1),
    "iter_blocks": lambda s, src: list(s.iter_blocks("data/file.txt", "1")),
    "put": lambda s, src: s.put("data/new.txt", src),
}


@pytest.mark.parametrize("name", OPERATIONS)
def test_unplugged_store_is_unreachable(filled: LocalDirStore, tmp_path: Path, name: str):
    """SYS-02: never report an unreachable store as missing files."""
    shutil.move(filled.root, tmp_path / "unplugged")

    with pytest.raises(StoreUnreachable) as info:
        OPERATIONS[name](filled, tmp_path / "source.txt")
    assert info.value.status == UNREACHABLE
    assert not filled.root.exists()  # put must not recreate it


@pytest.mark.parametrize("name", OPERATIONS)
def test_different_store_at_same_path_is_unreachable(
    filled: LocalDirStore, tmp_path: Path, name: str
):
    shutil.move(filled.root, tmp_path / "unplugged")
    LocalDirStore(filled.root).initialize()

    assert filled.info().reachable is False
    with pytest.raises(StoreUnreachable):
        OPERATIONS[name](filled, tmp_path / "source.txt")


@pytest.mark.parametrize("content", [b"[]", b"{}", b"{bad", b"\xff\xfe", b'{"store_id": 1}'])
def test_invalid_marker_is_unreachable_and_kept(tmp_path: Path, content: bytes):
    (tmp_path / MARKER_FILE).write_bytes(content)
    store = LocalDirStore(tmp_path)

    assert store.info().reachable is False
    with pytest.raises(StoreUnreachable):
        store.initialize()
    assert (tmp_path / MARKER_FILE).read_bytes() == content


def test_initialize_keeps_existing_identity(filled: LocalDirStore):
    assert LocalDirStore(filled.root).initialize().store_id == filled.store_id


@pytest.mark.parametrize("path", ["", ".", "../x", "data/../../x", "/x", MARKER_FILE,
             "a//x", "./x", "a/x/"])
def test_invalid_paths_rejected(filled: LocalDirStore, tmp_path: Path, path: str):
    for operation in (
        lambda: filled.put(path, tmp_path / "source.txt"),
        lambda: filled.head(path),
        lambda: filled.get(path),
        lambda: filled.get_range(path, 0, 1),
    ):
        with pytest.raises(InvalidObjectPath):
            operation()
    assert not (tmp_path / "x").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows path syntax")
@pytest.mark.parametrize("path", ["C:/x", "C:x", "..\\x", "data/file.txt:stream",
             "a\\\\x", "a/NUL", "con.txt", "a/x.", "a /x", "a?"])
def test_invalid_windows_paths_rejected(filled: LocalDirStore, path: str):
    with pytest.raises(InvalidObjectPath):
        filled.get(path)


def test_missing_object_is_reported_as_missing(filled: LocalDirStore):
    with pytest.raises(ObjectNotFound) as info:
        filled.get("data/none.txt")
    assert info.value.status == MISSING


def test_permission_error_is_reported_as_denied(filled: LocalDirStore, monkeypatch):
    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(StorePermissionDenied) as info:
        filled.get("data/file.txt")
    assert info.value.status == PERMISSION_DENIED


def test_unreadable_folder_is_not_silently_skipped(filled: LocalDirStore, monkeypatch):
    real_scandir = os.scandir

    def scandir(path):
        if Path(path).name == "data":
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(StorePermissionDenied):
        filled.list()


def test_missing_source_leaves_nothing_behind(filled: LocalDirStore, tmp_path: Path):
    with pytest.raises(SourceReadError):
        filled.put("new/file.txt", tmp_path / "absent.txt")
    assert not (filled.root / "new").exists()


def test_failed_write_removes_temp_file(filled: LocalDirStore, tmp_path: Path, monkeypatch):
    def broken(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(StoreError, match="disk full"):
        filled.put("data/new.txt", tmp_path / "source.txt")
    assert os.listdir(filled.root / "data") == ["file.txt"]


def test_list_skips_only_store_internals(filled: LocalDirStore):
    data = filled.root / "data"
    (data / f"{TEMP_PREFIX}abc").write_text("unfinished")
    (data / MARKER_FILE).write_text("a user file that shares the marker name")
    assert [o.path for o in filled.list()] == [f"data/{MARKER_FILE}", "data/file.txt"]


@pytest.mark.parametrize(
    "prefix, found", [("data/file.txt", 1), ("da", 1), ("data/", 1), ("file", 0), ("no/", 0)]
)
def test_list_prefix_matches_like_s3(filled: LocalDirStore, prefix: str, found: int):
    assert len(filled.list(prefix)) == found


def test_head_on_folder_returns_none(filled: LocalDirStore):
    assert filled.head("data") is None


@pytest.mark.parametrize("offset, length", [(-1, 1), (0, -1)])
def test_negative_range_rejected(filled: LocalDirStore, offset: int, length: int):
    with pytest.raises(ValueError):
        filled.get_range("data/file.txt", offset, length)


def test_reinitialize_does_not_replace_unplugged_store(filled: LocalDirStore, tmp_path: Path):
    shutil.move(filled.root, tmp_path / "unplugged")
    with pytest.raises(StoreUnreachable):
        filled.initialize()
    assert not filled.root.exists()


def test_absent_drive_is_unreachable(tmp_path: Path, monkeypatch):
    def absent(self, *args, **kwargs):
        raise FileNotFoundError("no such drive")

    monkeypatch.setattr(Path, "mkdir", absent)
    with pytest.raises(StoreUnreachable):
        LocalDirStore(tmp_path / "store").initialize()


def test_paths_longer_than_260_characters(filled: LocalDirStore, tmp_path: Path):
    path = "/".join(["d" * 60] * 5) + "/file.txt"
    stored = filled.put(path, tmp_path / "source.txt")
    assert filled.head(path) == stored
    assert filled.get(path) == b"hello"
    assert filled.list("ddd") == [stored]


def test_file_dated_before_1970(filled: LocalDirStore):
    os.utime(filled.root / "data" / "file.txt", ns=(-10**18, -10**18))
    stored = filled.head("data/file.txt")
    assert stored is not None and stored.last_modified.year == 1938
    assert filled.list() == [stored]


def test_reading_a_folder_is_not_found(filled: LocalDirStore):
    with pytest.raises(ObjectNotFound):
        filled.get("data")
    with pytest.raises(ObjectNotFound):
        filled.get_range("data", 0, 1)
    assert filled.head("data/file.txt/x") is None


def test_real_permission_error_is_not_retried_forever(monkeypatch):
    calls = []

    def denied():
        calls.append(1)
        raise PermissionError("denied")

    monkeypatch.setattr("backupguard.storage.time.sleep", lambda seconds: None)
    with pytest.raises(PermissionError):
        retry_if_in_use(denied)
    assert 1 <= len(calls) < 20


def test_put_reads_source_path_longer_than_260_characters(filled: LocalDirStore, tmp_path: Path):
    source = tmp_path.joinpath(*["s" * 60] * 5, "file.txt")
    long_path(source.parent).mkdir(parents=True)
    long_path(source).write_bytes(b"deep")
    filled.put("deep.txt", source)
    assert filled.get("deep.txt") == b"deep"


def test_put_rejects_names_that_list_would_hide(filled: LocalDirStore, tmp_path: Path):
    with pytest.raises(InvalidObjectPath, match="reserved"):
        filled.put(f"data/{TEMP_PREFIX}x", tmp_path / "source.txt")


def test_short_write_is_rejected(filled: LocalDirStore, tmp_path: Path, monkeypatch):
    real_stat = os.stat

    def short_stat(path, *args, **kwargs):
        if TEMP_PREFIX in str(path):
            return SimpleNamespace(st_size=1)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", short_stat)
    with pytest.raises(StoreError, match="incomplete write"):
        filled.put("data/new.txt", tmp_path / "source.txt")
    assert os.listdir(filled.root / "data") == ["file.txt"]


def test_links_inside_the_store_are_never_followed(filled: LocalDirStore, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    link = filled.root / "data" / "link"
    if os.name == "nt":  # symbolic links need extra rights on Windows
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    for operation in (
        lambda: filled.put("data/link/new.txt", tmp_path / "source.txt"),
        lambda: filled.head("data/link/secret.txt"),
        lambda: filled.get("data/link/secret.txt"),
        lambda: filled.get_range("data/link/secret.txt", 0, 1),
        lambda: list(filled.iter_blocks("data/link/secret.txt", "1")),
        lambda: filled.list("data/"),
        lambda: filled.list("data/link/"),
    ):
        with pytest.raises(StoreError, match="link inside the store"):
            operation()
    assert os.listdir(outside) == ["secret.txt"]


def test_publishing_never_replaces_a_file_created_meanwhile(tmp_path: Path):
    """os.rename replaces an existing file on Linux and macOS."""
    from backupguard.storage import rename_without_replacing

    staged, target = tmp_path / "staged", tmp_path / "target"
    # os.rename itself only refuses an existing target on Windows.
    for portable in (True, False) if os.name == "nt" else (True,):
        staged.write_bytes(b"loser")
        target.write_bytes(b"winner")
        with pytest.raises(FileExistsError):
            rename_without_replacing(staged, target, portable=portable)
        assert target.read_bytes() == b"winner"
        target.unlink()
        rename_without_replacing(staged, target, portable=portable)
        assert target.read_bytes() == b"loser" and not staged.exists()
        target.unlink()
