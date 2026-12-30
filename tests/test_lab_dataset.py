"""Generated datasets are reproducible, bounded and written in blocks."""

import hashlib
import io
import os
import threading
import tracemalloc

import pytest

from backupguard.lab import dataset_generator as gen
from backupguard.lab.dataset_generator import MIB, Cancelled, DatasetSpec, generate, save_upload
from backupguard.lab.sandbox import LabError
from backupguard.storage import long_path


def _write(spec, folder, **kwargs):
    folder.mkdir()
    generate(spec, folder, threading.Event(), **kwargs)
    root = long_path(folder)
    return {
        p.relative_to(root).as_posix(): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in root.rglob("*") if p.is_file()
    }


@pytest.mark.parametrize("spec", [
    DatasetSpec("single", size=MIB + 7), DatasetSpec("many", size=100, count=1200),
    DatasetSpec("mixed", count=9), DatasetSpec("edge"),
])
def test_files_match_the_description_and_repeat(tmp_path, spec):
    one = _write(spec, tmp_path / "one")
    assert {path: size for path, (size, _) in one.items()} == dict(spec.files())
    assert one == _write(spec, tmp_path / "two")


def test_the_content_for_seed_42_never_changes(tmp_path):
    files = _write(DatasetSpec("single", size=1000), tmp_path / "s")
    assert files["synthetic.bin"][1] == "b4ee8b4b67ea8e07071c76638298f311737f8a8162c4070fb6ac89353b35e966"


def test_another_seed_gives_other_bytes(tmp_path):
    one = _write(DatasetSpec("single", size=100, seed=1), tmp_path / "one")
    assert one != _write(DatasetSpec("single", size=100, seed=2), tmp_path / "two")


def test_files_differ_from_each_other(tmp_path):
    files = _write(DatasetSpec("many", size=100, count=50), tmp_path / "s")
    assert len({digest for _, digest in files.values()}) == 50


def test_edge_files_cover_the_hard_names(tmp_path):
    paths = _write(DatasetSpec("edge"), tmp_path / "s")
    assert any(size == 0 for size, _ in paths.values()) and any(size == 1 for size, _ in paths.values())
    assert any(not path.isascii() for path in paths)
    assert max(map(len, paths)) > 260


@pytest.mark.parametrize("bad", [
    {"kind": "video"}, {"kind": "single", "size": -1}, {"kind": "single", "size": gen.MAX_FILE_SIZE + 1},
    {"kind": "many", "count": 0}, {"kind": "many", "count": gen.MAX_FILES + 1},
    {"kind": "many", "size": 50 * MIB, "count": 2000}, {"kind": "single", "seed": -1},
    {"kind": "single", "size": 1.5}, {"kind": "single", "size": "1"}, {"kind": "many", "count": True},
])
def test_bad_settings_are_refused(bad):
    with pytest.raises(LabError):
        DatasetSpec(**bad)


@pytest.mark.parametrize("size", gen.SINGLE_SIZES)
def test_every_offered_size_is_allowed(size):
    assert DatasetSpec("single", size=size).total_size == size


def test_memory_does_not_grow_with_file_size(tmp_path):
    (tmp_path / "s").mkdir()
    tracemalloc.start()
    try:
        generate(DatasetSpec("single", size=40 * MIB), tmp_path / "s", threading.Event())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * MIB


def test_progress_counts_real_bytes(tmp_path):
    seen = []
    _write(DatasetSpec("single", size=2 * MIB + 5), tmp_path / "s",
           progress=lambda done, total: seen.append((done, total)))
    assert seen == [(MIB, 2 * MIB + 5), (2 * MIB, 2 * MIB + 5), (2 * MIB + 5, 2 * MIB + 5)]


def test_cancel_stops_part_way(tmp_path):
    (tmp_path / "s").mkdir()
    cancel = threading.Event()
    with pytest.raises(Cancelled):
        generate(DatasetSpec("single", size=10 * MIB), tmp_path / "s", cancel,
                 lambda done, total: cancel.set())
    assert os.path.getsize(tmp_path / "s" / "synthetic.bin") <= 2 * MIB


def test_existing_files_are_never_overwritten(tmp_path):
    (tmp_path / "mine.txt").write_text("keep")
    with pytest.raises(LabError):
        generate(DatasetSpec("single"), tmp_path, threading.Event())
    assert os.listdir(tmp_path) == ["mine.txt"]


@pytest.mark.parametrize("name, saved", [
    ("photo.JPG", "upload-0001.jpg"), ("../../evil.exe", "upload-0001.exe"),
    ("C:\\Windows\\win.ini", "upload-0001.ini"), ("noext", "upload-0001.bin"),
    ("a.b:stream", "upload-0001.bin"), ("", "upload-0001.bin"), ("x.txt\n", "upload-0001.bin"),
])
def test_uploads_get_a_safe_name(tmp_path, name, saved):
    assert save_upload(name, io.BytesIO(b"abc"), tmp_path, threading.Event()) == saved
    assert os.listdir(tmp_path) == [saved]
    assert (tmp_path / saved).read_bytes() == b"abc"


def test_uploads_do_not_replace_each_other(tmp_path):
    names = [save_upload("a.txt", io.BytesIO(b"x"), tmp_path, threading.Event()) for _ in range(3)]
    assert names == ["upload-0001.txt", "upload-0002.txt", "upload-0003.txt"]


def test_large_upload_is_refused_and_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(gen, "MAX_UPLOAD_SIZE", 10)
    with pytest.raises(LabError, match="larger"):
        save_upload("a.txt", io.BytesIO(b"x" * 11), tmp_path, threading.Event())
    assert os.listdir(tmp_path) == []


def test_space_covers_source_backup_and_staging():
    assert gen.space_needed([("a", 100 * MIB), ("b", MIB)]) >= 2 * 101 * MIB + 100 * MIB
