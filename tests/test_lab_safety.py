"""The Lab may only write to and delete folders it created."""

import json
import os
import shutil
import subprocess

import pytest

from backupguard.lab import sandbox as sandbox_module
from backupguard.lab.sandbox import (
    MARKER,
    LabError,
    Sandbox,
    SandboxError,
    delete_abandoned,
    require_space,
)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "lab"


@pytest.fixture
def box(root):
    box = Sandbox.create(root)
    (box.folder("store") / "a").mkdir()
    (box.folder("store") / "a" / "f.bin").write_bytes(b"data")
    yield box
    box.lock.release()


def _junction(link, target):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                       capture_output=True)
    else:
        os.symlink(target, link)


def test_experiments_do_not_share_ids_folders_or_keys(root):
    one, two = Sandbox.create(root), Sandbox.create(root)
    assert one.experiment_id != two.experiment_id
    assert one.path != two.path and one.key_b64 != two.key_b64


def test_the_key_is_not_on_disk_or_in_repr(box):
    assert box.key_b64 not in repr(box)
    for path in box.path.rglob("*"):
        if path.is_file():
            assert box.key_b64.encode() not in path.read_bytes()


def test_file_returns_a_file_inside_the_folder(box):
    assert box.file("store", "a/f.bin").read_bytes() == b"data"


@pytest.mark.parametrize("path", [
    "", ".", "..", "../store/a/f.bin", "a/../a/f.bin", "/a/f.bin", "a//f.bin", "./a/f.bin",
    "a/f.bin/", "a\\f.bin", "C:/Windows/win.ini", "a/f.bin:stream", "a/f\0.bin", "a", "missing",
])
def test_unsafe_paths_are_refused(box, path):
    with pytest.raises(SandboxError):
        box.file("store", path)


@pytest.mark.parametrize("name", ["", "..", "store/a", "other"])
def test_only_known_folders(box, name):
    with pytest.raises(SandboxError):
        box.file(name, "a/f.bin")


def test_file_behind_a_junction_is_refused(box, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.txt").write_text("keep")
    _junction(box.folder("store") / "link", outside)
    with pytest.raises(SandboxError, match="link"):
        box.file("store", "link/real.txt")


def test_store_replaced_by_a_junction_is_refused(box, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.txt").write_text("keep")
    shutil.rmtree(box.folder("store"))
    _junction(box.folder("store"), outside)
    with pytest.raises(SandboxError, match="link"):
        box.file("store", "real.txt")


def test_hard_link_to_an_outside_file_is_refused(box, tmp_path):
    outside = tmp_path / "real.txt"
    outside.write_text("keep")
    os.link(outside, box.folder("store") / "same.txt")
    with pytest.raises(SandboxError, match="hard link"):
        box.file("store", "same.txt")


def test_delete_removes_links_without_following_them(box, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.txt").write_text("keep")
    _junction(box.folder("store") / "link", outside)
    _junction(box.path / "top-link", outside)
    box.delete()
    assert not box.path.exists()
    assert (outside / "real.txt").read_text() == "keep"


def test_delete_handles_read_only_files(box):
    os.chmod(box.folder("store") / "a" / "f.bin", 0o444)
    box.delete()
    assert not box.path.exists() and not list(box.path.parent.iterdir())


@pytest.mark.parametrize("marker", [None, "{}", "[]", "broken", '{"experiment_id": "other"}'])
def test_folder_without_its_marker_is_never_touched(box, marker):
    (box.path / MARKER).unlink()
    if marker is not None:
        (box.path / MARKER).write_text(marker)
    with pytest.raises(SandboxError):
        box.file("store", "a/f.bin")
    with pytest.raises(SandboxError):
        box.delete()
    box.lock.release()
    assert delete_abandoned(box.path.parent) == []
    assert (box.folder("store") / "a" / "f.bin").exists()


def test_abandoned_experiments_are_deleted_and_active_ones_kept(root):
    active, crashed = Sandbox.create(root), Sandbox.create(root)
    other = root / "my-files"
    other.mkdir()
    (other / MARKER).write_text(json.dumps({"experiment_id": "my-files"}))
    crashed.lock.release()  # what the system does when a program ends
    assert delete_abandoned(root) == [crashed.experiment_id]
    assert active.path.exists() and other.exists() and not crashed.path.exists()


def test_interrupted_delete_can_be_finished(box, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(sandbox_module.shutil, "rmtree", lambda *a, **k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            box.delete()
    box.delete()
    assert not box.path.exists()


def test_a_linked_lab_root_is_refused(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    _junction(tmp_path / "lab", target)
    with pytest.raises(SandboxError):
        Sandbox.create(tmp_path / "lab")


def test_disk_space_is_checked_with_a_reserve(root, monkeypatch):
    usage = shutil.disk_usage(root.parent)._replace(free=sandbox_module.DISK_RESERVE + 100)
    monkeypatch.setattr(sandbox_module.shutil, "disk_usage", lambda path: usage)
    require_space(100, root)
    with pytest.raises(LabError, match="not enough disk space"):
        require_space(101, root)
