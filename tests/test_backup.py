"""Tests for the backup command (MVP hours 7-8).

Tests the backup workflow: register source+store, fingerprint files,
stage copies atomically, build signed manifest, publish with pointer.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

import backupguard.backup as backup_module
import backupguard.manifest as manifest_module
from backupguard.backup import run_backup
from backupguard.config import load_signing_key
from backupguard.hashing import Chunk, Fingerprint, fingerprint_file
from backupguard.manifest import (
    Manifest,
    ManifestEntry,
    ManifestStore,
    build_manifest,
    KeyStore,
)
from backupguard.storage import LocalDirStore, long_path


KEY_B64 = base64.b64encode(b"a" * 32).decode()


def _keystore():
    ks = KeyStore()
    ks.add_key("k1", KEY_B64)
    return ks


def _make_fingerprint(path: str, size: int, content: bytes) -> Fingerprint:
    return Fingerprint(
        path=path,
        size=size,
        mtime_ns=1000,
        sha256=hashlib.sha256(content).hexdigest(),
        chunks=[
            Chunk(offset=0, length=len(content), sha256=hashlib.sha256(content).hexdigest())
        ],
        chunking_algorithm="FASTCDC",
        fallback_reason=None,
        chunking_version="1.7.0",
        min_size=4 * 1024,
        avg_size=16 * 1024,
        max_size=64 * 1024,
    )


def _build_test_manifest(
    dataset_id: str = "ds-test",
    version: int = 1,
    prev_hash: str | None = None,
) -> Manifest:
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    return build_manifest(
        dataset_id=dataset_id,
        manifest_version=version,
        previous_manifest_hash=prev_hash,
        hmac_key_id="k1",
        fingerprints={"file.txt": fp},
        keystore=_keystore(),
    )


def _make_args(source: Path, store: Path, dataset_id: str = "ds-test", force_file: str | None = None):
    """Create a simple args object for run_backup."""
    return SimpleNamespace(
        source=str(source),
        store=str(store),
        dataset=dataset_id,
        force_file=force_file,
    )


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch):
    """Keep ``state/`` and the key out of the real project and environment."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HMAC_KEY_ID", "k1")
    monkeypatch.setenv("HMAC_KEY_B64", KEY_B64)


def test_backup_creates_manifest_and_pointer(tmp_path: Path):
    """Backing up a folder creates a signed manifest and pointer."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")
    ret = run_backup(args)
    assert ret == 0

    # Manifest file exists
    manifest_path = store / "backups" / "ds-test" / "manifests" / "v000001.json"
    assert manifest_path.exists()

    # Pointer file exists
    pointer_path = store / "backups" / "ds-test" / "manifests" / "latest.json"
    assert pointer_path.exists()

    # Data object exists
    data_path = store / "backups" / "ds-test" / "data" / "v000001" / "hello.txt"
    assert data_path.exists()
    assert data_path.read_bytes() == b"hello world\n"


def test_backup_creates_new_version(tmp_path: Path):
    """Second backup creates a new version folder; first version intact."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")

    # First backup
    ret = run_backup(args)
    assert ret == 0

    # Change the file and back up again
    (source / "hello.txt").write_bytes(b"hello world!\n")
    ret = run_backup(args)
    assert ret == 0

    # Both versions exist
    v1 = store / "backups" / "ds-test" / "data" / "v000001" / "hello.txt"
    v2 = store / "backups" / "ds-test" / "data" / "v000002" / "hello.txt"
    assert v1.exists()
    assert v2.exists()
    assert v1.read_bytes() == b"hello world\n"  # first version intact
    assert v2.read_bytes() == b"hello world!\n"

    # Pointer points to v2
    pointer_path = store / "backups" / "ds-test" / "manifests" / "latest.json"
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    assert pointer["latest_manifest_version"] == 2


def test_backup_skips_unchanged_files(tmp_path: Path):
    """Unchanged files are not re-copied (but still appear in manifest)."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_text("hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")

    # First backup
    ret = run_backup(args)
    assert ret == 0

    # Count files in v1 data dir
    v1_data = store / "backups" / "ds-test" / "data" / "v000001"
    v1_files = list(v1_data.rglob("*"))
    assert len(v1_files) == 1  # just hello.txt

    # Second backup - same content
    ret = run_backup(args)
    assert ret == 0

    # v2 data dir should not exist (no changes, nothing copied)
    v2_data = store / "backups" / "ds-test" / "data" / "v000002"
    assert not v2_data.exists()

    # But manifest v2 still exists with the file recorded
    manifest_path = store / "backups" / "ds-test" / "manifests" / "v000002.json"
    assert manifest_path.exists()


def test_backup_force_file(tmp_path: Path):
    """--force-file re-backs up a specific file even if unchanged."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")

    # First backup
    ret = run_backup(args)
    assert ret == 0

    # Force-file the same file (no content change)
    args.force_file = "hello.txt"
    ret = run_backup(args)
    assert ret == 0

    # v2 data dir should now exist because we forced the file
    v2_data = store / "backups" / "ds-test" / "data" / "v000002"
    assert v2_data.exists()
    assert (v2_data / "hello.txt").exists()


def test_backup_version_numbers_increment(tmp_path: Path):
    """Version numbers increment on each backup."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")

    for expected_version in range(1, 4):
        ret = run_backup(args)
        assert ret == 0
        manifest_path = (
            store / "backups" / "ds-test" / "manifests" / f"v{expected_version:06d}.json"
        )
        assert manifest_path.exists(), f"manifest v{expected_version} missing"

        # Pointer should point to latest
        pointer_path = store / "backups" / "ds-test" / "manifests" / "latest.json"
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        assert pointer["latest_manifest_version"] == expected_version


def test_backup_missing_source(tmp_path: Path):
    """Backing up a non-existent source fails."""
    store = tmp_path / "store"

    args = _make_args(tmp_path / "nonexistent", store, "ds-test")
    ret = run_backup(args)
    assert ret == 2


def test_backup_missing_hmac_key(tmp_path: Path, monkeypatch):
    """Missing HMAC key in environment fails."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    monkeypatch.delenv("HMAC_KEY_B64")

    args = _make_args(source, store, "ds-test")
    ret = run_backup(args)
    assert ret == 2


def test_backup_invalid_dataset_id(tmp_path: Path):
    """Invalid dataset id is rejected."""
    source = tmp_path / "source"
    source.mkdir()
    store = tmp_path / "store"

    args = _make_args(source, store, "Invalid Dataset!!")
    ret = run_backup(args)
    assert ret == 2


def test_backup_multiple_files(tmp_path: Path):
    """Backing up multiple files creates all versioned objects."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_bytes(b"aaa")
    (source / "b.txt").write_bytes(b"bbb")
    (source / "sub").mkdir()
    (source / "sub" / "c.txt").write_bytes(b"ccc")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")

    ret = run_backup(args)
    assert ret == 0

    # All three files exist in v1
    assert (store / "backups" / "ds-test" / "data" / "v000001" / "a.txt").read_bytes() == b"aaa"
    assert (store / "backups" / "ds-test" / "data" / "v000001" / "b.txt").read_bytes() == b"bbb"
    assert (store / "backups" / "ds-test" / "data" / "v000001" / "sub" / "c.txt").read_bytes() == b"ccc"


def test_manifest_is_signed_and_verifiable(tmp_path: Path):
    """The manifest produced by backup can be verified."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")

    ret = run_backup(args)
    assert ret == 0

    # Read and verify the manifest
    manifest_path = store / "backups" / "ds-test" / "manifests" / "v000001.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))

    from backupguard.manifest import Manifest
    manifest = Manifest.from_dict(data)
    assert manifest.manifest_version == 1
    assert manifest.dataset_id == "ds-test"
    assert "hello.txt" in manifest.files
    assert manifest.files["hello.txt"].size == 12  # "hello world\n"


# ------------------------------------------------------------------
# Regression tests for code review issues
# ------------------------------------------------------------------


def test_backup_replica_info_in_manifest(tmp_path: Path):
    """Replica information is recorded in manifest entries."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")
    ret = run_backup(args)
    assert ret == 0

    manifest_path = store / "backups" / "ds-test" / "manifests" / "v000001.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))

    from backupguard.manifest import Manifest
    manifest = Manifest.from_dict(data)

    entry = manifest.files["hello.txt"]
    assert len(entry.replicas) == 1
    replica = entry.replicas[0]
    assert replica["store"] == "local"
    assert replica["key"] == f"backups/ds-test/data/v000001/hello.txt"
    assert replica["size"] == 12  # len(b"hello world\n")
    assert replica["version_id"] is not None


def test_backup_rejects_corrupted_replica(tmp_path: Path):
    """If a stored backup copy is corrupted, the file is re-backed up."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    args = _make_args(source, store, "ds-test")
    ret = run_backup(args)
    assert ret == 0

    # Corrupt the stored backup file
    stored_file = store / "backups" / "ds-test" / "data" / "v000001" / "hello.txt"
    stored_file.write_bytes(b"corrupted data\n")

    # Running backup again should re-copy the file because the replica is corrupt
    args2 = _make_args(source, store, "ds-test")
    ret = run_backup(args2)
    assert ret == 0

    # The file should have been re-copied (v000002 should exist)
    v2 = store / "backups" / "ds-test" / "data" / "v000002" / "hello.txt"
    assert v2.exists()
    assert v2.read_bytes() == b"hello world\n"


def test_backup_source_inside_store_rejected(tmp_path: Path):
    """Source folder inside store is rejected."""
    store = tmp_path / "store"
    store.mkdir()
    source = store / "source"  # source inside store
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")

    args = _make_args(source, store, "ds-test")
    ret = run_backup(args)
    assert ret == 2


def test_cli_backup_command(tmp_path: Path):
    """CLI backup command works end-to-end."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    from backupguard.cli import main

    ret = main([
        "backup",
        str(source),
        str(store),
        "--dataset", "ds-test",
    ])
    assert ret == 0

    # Verify manifest was created
    manifest_path = store / "backups" / "ds-test" / "manifests" / "v000001.json"
    assert manifest_path.exists()

    # Verify pointer was created
    pointer_path = store / "backups" / "ds-test" / "manifests" / "latest.json"
    assert pointer_path.exists()


def test_cli_force_file(tmp_path: Path):
    """CLI --force-file re-backs up a specific file."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hello.txt").write_bytes(b"hello world\n")
    store = tmp_path / "store"

    # First backup
    args = _make_args(source, store, "ds-test")
    ret = run_backup(args)
    assert ret == 0

    # Force-file the same file (no content change)
    args.force_file = "hello.txt"
    ret = run_backup(args)
    assert ret == 0

    # v2 data dir should now exist because we forced the file
    v2_data = store / "backups" / "ds-test" / "data" / "v000002"
    assert v2_data.exists()
    assert (v2_data / "hello.txt").exists()


# ------------------------------------------------------------------
# Failure cases
# ------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> SimpleNamespace:
    """A source with two files, and helpers to back it up and inspect it."""
    source, store = tmp_path / "source", tmp_path / "store"
    source.mkdir()
    (source / "a.txt").write_bytes(b"aaa")
    (source / "b.txt").write_bytes(b"bbb")
    root = store / "backups" / "ds-test"
    return SimpleNamespace(
        source=source,
        store=store,
        root=root,
        run=lambda force=None: run_backup(_make_args(source, store, force_file=force)),
        latest=lambda: ManifestStore(root / "manifests", _keystore(), "ds-test").read_latest_manifest(),
        objects=lambda: sorted(
            p.relative_to(root / "data").as_posix() for p in (root / "data").rglob("*") if p.is_file()
        ),
    )


def test_unchanged_files_are_never_copied_again(env):
    for _ in range(4):
        assert env.run() == 0
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt"]
    assert env.latest().manifest_version == 4


def test_new_time_with_same_content_is_not_copied(env):
    env.run()
    os.utime(env.source / "a.txt", ns=(10**18, 10**18))
    assert env.run() == 0
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt"]
    assert env.latest().files["a.txt"].mtime_ns == 10**18


def test_backup_after_interrupted_run_uses_a_new_version(env, monkeypatch):
    """AC-20: the interrupted number is skipped and its files stay as they are."""
    env.run()
    (env.source / "a.txt").write_bytes(b"second")
    with monkeypatch.context() as m:
        m.setattr(backup_module, "build_manifest", _interrupt)
        with pytest.raises(KeyboardInterrupt):
            env.run()
    assert env.latest().manifest_version == 1

    (env.source / "a.txt").write_bytes(b"third!!")
    assert env.run() == 0
    assert env.latest().manifest_version == 3
    data = env.root / "data"
    assert (data / "v000001/a.txt").read_bytes() == b"aaa"
    assert (data / "v000002/a.txt").read_bytes() == b"second"
    assert (data / "v000003/a.txt").read_bytes() == b"third!!"


@pytest.mark.parametrize("step", ["store pointer", "state manifest", "state pointer"])
def test_interrupted_publication_is_completed(env, monkeypatch, step: str):
    env.run()
    (env.source / "a.txt").write_bytes(b"second")
    real_write = manifest_module.atomic_write_json

    def write(path, data):
        place = "store" if env.store in Path(str(path).removeprefix("\\\\?\\")).parents else "state"
        kind = "pointer" if path.name == "latest.json" else "manifest"
        if f"{place} {kind}" == step:
            _interrupt()
        real_write(path, data)

    with monkeypatch.context() as m:
        m.setattr(manifest_module, "atomic_write_json", write)
        with pytest.raises(KeyboardInterrupt):
            env.run()
    assert env.run() == 0
    assert env.latest().manifest_version == 3
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt", "v000002/a.txt"]


def _interrupt(*args, **kwargs):
    raise KeyboardInterrupt


@pytest.mark.parametrize("place", ["store", "state"])
def test_damaged_manifest_stops_before_copying(env, capsys, place: str):
    env.run()
    folder = env.root / "manifests" if place == "store" else Path("state/manifests/ds-test")
    path = folder / "v000001.json"
    path.write_text(path.read_text().replace('"size":3', '"size":4'))
    (env.source / "new.txt").write_bytes(b"new")
    assert env.run() == 3
    assert "MANIFEST_INVALID" in capsys.readouterr().err
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt"]


@pytest.mark.parametrize("rollback", ["older copy", "manifests deleted", "newest deleted"])
def test_rolled_back_store_is_detected(env, tmp_path: Path, capsys, rollback: str):
    env.run()
    shutil.copytree(env.root, tmp_path / "old")
    (env.source / "a.txt").write_bytes(b"second")
    env.run()
    if rollback == "newest deleted":
        (env.root / "manifests/v000002.json").unlink()
    else:
        shutil.rmtree(env.root)
        if rollback == "older copy":
            shutil.copytree(tmp_path / "old", env.root)
    assert env.run() == 3
    assert "MANIFEST_ROLLBACK" in capsys.readouterr().err


def test_deleted_pointer_and_manifest_detected_without_local_record(env, capsys):
    """Even with state/ lost, a pointer to a missing manifest is a rollback."""
    env.run()
    env.run()
    shutil.rmtree("state")
    (env.root / "manifests/v000002.json").unlink()
    assert env.run() == 3
    assert "MANIFEST_ROLLBACK" in capsys.readouterr().err


def test_lost_local_record_is_rebuilt(env):
    env.run()
    env.run()
    shutil.rmtree("state")
    assert env.run() == 0
    assert len(list(Path("state/manifests/ds-test").glob("v*.json"))) == 3


def test_unplugged_store_is_unreachable_not_recreated(env, tmp_path: Path, capsys):
    env.run()
    env.store.rename(tmp_path / "unplugged")
    env.store.mkdir()  # an empty mount point
    assert env.run() == 2
    assert "UNREACHABLE" in capsys.readouterr().err
    assert list(env.store.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows file locking")
def test_locked_file_does_not_stop_the_others(env, capsys):
    import msvcrt

    env.run()
    (env.source / "a.txt").write_bytes(b"locked edit")
    (env.source / "b.txt").write_bytes(b"second")
    (env.source / "c.txt").write_bytes(b"locked and new")
    with open(env.source / "a.txt", "r+b") as a, open(env.source / "c.txt", "r+b") as c:
        for fh in (a, c):
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        assert env.run() == 1
        for fh in (a, c):
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    err = capsys.readouterr().err
    assert "PERMISSION_DENIED: a.txt" in err and "earlier backup is kept" in err
    assert "PERMISSION_DENIED: c.txt" in err and "NOT backed up" in err
    files = env.latest().files
    assert files["a.txt"].sha256 == hashlib.sha256(b"aaa").hexdigest()
    assert files["b.txt"].sha256 == hashlib.sha256(b"second").hexdigest()
    assert "c.txt" not in files


@pytest.mark.parametrize("grows", [True, False])
def test_file_that_keeps_changing_is_unstable(env, monkeypatch, capsys, grows: bool):
    """AC-13: a file changing during backup is not falsely protected."""
    real_open = open

    def changing_open(path, mode="r", *args, **kwargs):
        if Path(path).name == "a.txt" and mode == "rb":
            changing_open.calls += 1
            with real_open(path, "ab" if grows else "wb") as fh:
                fh.write(b"xyz")
            os.utime(path, ns=(0, changing_open.calls * 10**9))
        return real_open(path, mode, *args, **kwargs)

    changing_open.calls = 0
    monkeypatch.setattr(backup_module, "open", changing_open, raising=False)
    monkeypatch.setattr(backup_module, "RETRY_DELAY", 0)
    assert env.run() == 1
    assert changing_open.calls == backup_module.COPY_ATTEMPTS
    assert "UNSTABLE_FILE: a.txt" in capsys.readouterr().err
    assert list(env.latest().files) == ["b.txt"]


def test_unreadable_folder_keeps_its_earlier_entries(env, monkeypatch, capsys):
    (env.source / "sub").mkdir()
    (env.source / "sub/c.txt").write_bytes(b"ccc")
    env.run()
    real_scandir = os.scandir

    def denied(path):
        # On Linux, temporary folder cleanup passes an integer descriptor.
        if not isinstance(path, int) and Path(path).name == "sub" and "source" in Path(path).parts:
            raise PermissionError("denied")
        return real_scandir(path)

    with monkeypatch.context() as m:
        m.setattr(backup_module.os, "scandir", denied)
        assert env.run() == 1
    assert "PERMISSION_DENIED: sub" in capsys.readouterr().err
    assert sorted(env.latest().files) == ["a.txt", "b.txt", "sub/c.txt"]


def test_silently_changed_source_does_not_replace_the_backup(env, capsys):
    """Damage to the source must not become the new good copy."""
    env.run()
    path = env.source / "a.txt"
    times = path.stat()
    path.write_bytes(b"aXa")
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    (env.root / "data/v000001/a.txt").unlink()  # forces a new copy
    assert env.run() == 1
    assert "CONTENT_MISMATCH: a.txt" in capsys.readouterr().err
    assert env.latest().files["a.txt"].sha256 == hashlib.sha256(b"aaa").hexdigest()


def test_store_damaged_while_writing_is_not_signed(env, monkeypatch, capsys):
    monkeypatch.setattr(LocalDirStore, "iter_blocks", lambda self, key, version_id: [b"bad"])
    assert env.run() == 2
    assert "commit check failed" in capsys.readouterr().err
    assert not (env.root / "manifests/latest.json").exists()


@pytest.mark.parametrize("inside", ["store", "state folder"])
def test_store_and_state_inside_source_rejected(env, monkeypatch, capsys, inside: str):
    store = env.store
    if inside == "store":
        store = env.source / "store"
    else:
        monkeypatch.chdir(env.source)
    assert run_backup(_make_args(env.source, store)) == 2
    assert f"{inside} and source" in capsys.readouterr().err
    assert not store.exists()


def test_force_file_must_exist(env, capsys):
    env.run()
    assert env.run("typo.txt") == 2
    assert "no such file" in capsys.readouterr().err
    assert env.latest().manifest_version == 1


def test_force_file_refuses_a_changed_source(env, capsys):
    env.run()
    (env.source / "a.txt").write_bytes(b"aXa")
    assert env.run("a.txt") == 2
    assert "recorded hash" in capsys.readouterr().err
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt"]


def test_force_file_replaces_a_silently_damaged_copy(env):
    env.run()
    stored = env.root / "data/v000001/a.txt"
    times = stored.stat()
    stored.write_bytes(b"aXa")
    os.utime(stored, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert env.run("a.txt") == 0
    replica = env.latest().files["a.txt"].replicas[0]
    assert (env.store / replica["key"]).read_bytes() == b"aaa"


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_junction_is_not_followed(env, tmp_path: Path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(env.source / "link"), str(outside)],
        check=True, capture_output=True,
    )
    assert env.run() == 0
    assert "skipped link: 'link'" in capsys.readouterr().out
    assert sorted(env.latest().files) == ["a.txt", "b.txt"]


def test_large_file_is_not_loaded_into_memory(env):
    """NFR-14. The largest single read is one chunk of at most 4 MiB."""
    with open(env.source / "big.bin", "wb") as fh:
        for _ in range(40):
            fh.write(os.urandom(1024 * 1024))
    tracemalloc.start()
    try:
        assert env.run() == 0
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024


def test_unicode_empty_and_long_paths(env):
    names = ["empty.txt", "ph\u00f6to \u65e5\u672c \U0001f600.txt", "/".join(["d" * 60] * 5) + "/deep.txt"]
    for name in names:
        path = long_path(env.source / name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"" if name == "empty.txt" else name.encode())
    assert env.run() == 0
    assert set(names) <= set(env.latest().files)


def test_key_is_read_from_env_file(env, monkeypatch, capsys):
    monkeypatch.delenv("HMAC_KEY_B64")
    monkeypatch.delenv("HMAC_KEY_ID")
    Path(".env").write_text(f'# signing key\nHMAC_KEY_ID = k7\nHMAC_KEY_B64="{KEY_B64}"\n', "utf-8-sig")
    assert env.run() == 0
    assert json.loads((env.root / "manifests/v000001.json").read_text())["hmac_key_id"] == "k7"
    output = capsys.readouterr()
    assert KEY_B64 not in output.out + output.err


def test_environment_wins_over_env_file(monkeypatch):
    Path(".env").write_text("HMAC_KEY_B64=from-file\n")
    assert load_signing_key() == ("k1", KEY_B64)


def test_unreadable_env_file_is_reported(env, monkeypatch, capsys):
    monkeypatch.delenv("HMAC_KEY_B64")
    Path(".env").write_text("HMAC_KEY_B64=x", encoding="utf-16")
    assert env.run() == 2
    assert "UTF-8" in capsys.readouterr().err


def test_s3_store_is_not_mistaken_for_a_folder(env, capsys):
    assert run_backup(_make_args(env.source, "s3://bucket/prefix")) == 2
    assert "no usable AWS credentials" in capsys.readouterr().err


def test_unchanged_files_are_not_read(env, monkeypatch):
    env.run()
    monkeypatch.setattr(backup_module, "_stage", lambda *args: pytest.fail("file was read"))
    assert env.run() == 0


def test_damaged_staging_copy_is_not_backed_up(env, monkeypatch, capsys):
    def damaging(path):
        Path(path).write_bytes(b"bad")  # same size as the source
        return fingerprint_file(path)

    monkeypatch.setattr(backup_module, "fingerprint_file", damaging)
    monkeypatch.setattr(backup_module, "RETRY_DELAY", 0)
    assert env.run() == 1
    assert "NOT backed up" in capsys.readouterr().err
    assert not env.latest().files


def test_validly_signed_but_different_history_is_a_rollback(env, tmp_path: Path, capsys):
    env.run()
    shutil.copytree(env.root, tmp_path / "v1")
    (env.source / "a.txt").write_bytes(b"real second")
    env.run()
    shutil.move("state", "real-state")
    shutil.rmtree(env.root)
    shutil.copytree(tmp_path / "v1", env.root)
    (env.source / "a.txt").write_bytes(b"other")
    env.run()  # another v2, signed with the same key
    shutil.rmtree("state")
    shutil.move("real-state", "state")
    assert env.run() == 3
    assert "MANIFEST_ROLLBACK" in capsys.readouterr().err


def test_pointer_to_a_different_manifest_is_rejected(env, capsys):
    env.run()
    manifest_module.write_pointer(
        env.root / "manifests", 1, "ds-test", "0" * 64, KEY_B64, "k1", _keystore()
    )
    (env.source / "new.txt").write_bytes(b"new")
    assert env.run() == 3
    assert "hash mismatch" in capsys.readouterr().err
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt"]  # stopped before copying


# ------------------------------------------------------------------
# Findings from the project audit
# ------------------------------------------------------------------


def _junction(link: Path, target: Path) -> None:
    target.mkdir(exist_ok=True)
    if os.name == "nt":  # symbolic links need extra rights on Windows
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_two_sources_with_the_same_name_are_not_mixed(tmp_path: Path, capsys):
    for owner in ("first", "second"):
        (tmp_path / owner / "photos").mkdir(parents=True)
        (tmp_path / owner / "photos/a.txt").write_text(owner)
    store = tmp_path / "store"
    assert run_backup(_make_args(tmp_path / "first/photos", store, None)) == 0
    assert run_backup(_make_args(tmp_path / "second/photos", store, None)) == 2
    assert "--dataset" in capsys.readouterr().err
    assert not (store / "backups/photos/data/v000002").exists()


def test_a_different_store_at_the_same_path_is_unreachable(env, tmp_path: Path, capsys):
    env.run()
    env.store.rename(tmp_path / "real")
    LocalDirStore(env.store).initialize()
    assert env.run() == 2
    assert "UNREACHABLE" in capsys.readouterr().err


@pytest.mark.parametrize("replay", ["older", "deleted"])
def test_replayed_store_pointer_is_a_rollback(env, capsys, replay: str):
    env.run()
    pointer = env.root / "manifests/latest.json"
    old = pointer.read_bytes()
    env.run()
    if replay == "older":
        pointer.write_bytes(old)
    else:
        pointer.unlink()
    assert env.run() == 3
    assert "MANIFEST_ROLLBACK" in capsys.readouterr().err
    assert not (env.root / "manifests/v000003.json").exists()


def test_interruption_during_recovery_is_not_a_rollback(env, monkeypatch):
    """The store pointer must be repaired before state/ moves past it."""
    env.run()
    real_write = manifest_module.atomic_write_json

    def write(path, data):
        if path.name == "latest.json":
            _interrupt()
        real_write(path, data)

    with monkeypatch.context() as m:
        m.setattr(manifest_module, "atomic_write_json", write)
        with pytest.raises(KeyboardInterrupt):
            env.run()
    with monkeypatch.context() as m:
        m.setattr(backup_module, "build_manifest", _interrupt)
        with pytest.raises(KeyboardInterrupt):
            env.run()
    assert env.run() == 0
    assert env.latest().manifest_version == 3


def test_interrupted_version_is_found_for_a_dataset_named_data(env, monkeypatch):
    args = _make_args(env.source, env.store, "data")
    with monkeypatch.context() as m:
        m.setattr(backup_module, "build_manifest", _interrupt)
        with pytest.raises(KeyboardInterrupt):
            run_backup(args)
    assert run_backup(args) == 0
    assert (env.store / "backups/data/manifests/v000002.json").exists()


def test_deleted_source_file_is_reported(env, capsys):
    env.run()
    (env.source / "a.txt").unlink()
    assert env.run() == 0
    assert "SOURCE_DELETED: a.txt" in capsys.readouterr().err
    assert (env.root / "data/v000001/a.txt").exists()


@pytest.mark.parametrize("store", ["gs://bucket", "S3://bucket", "https://example.com/x"])
def test_store_urls_are_not_treated_as_folders(env, capsys, store: str):
    assert run_backup(_make_args(env.source, store)) == 2
    assert "not supported" in capsys.readouterr().err


def test_file_replaced_with_same_size_and_time_while_read_is_unstable(env, monkeypatch, capsys):
    real_open = open

    def swapping_open(path, mode="r", *args, **kwargs):
        if Path(path).name == "a.txt" and mode == "rb":
            times = os.stat(path)
            other = Path(path).with_name("a.new")
            with real_open(other, "wb") as fh:
                fh.write(b"xyz")
            os.utime(other, ns=(times.st_atime_ns, times.st_mtime_ns))
            os.replace(other, path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(backup_module, "open", swapping_open, raising=False)
    monkeypatch.setattr(backup_module, "RETRY_DELAY", 0)
    assert env.run() == 1
    assert "UNSTABLE_FILE: a.txt" in capsys.readouterr().err


def test_forced_file_changed_after_the_check_is_not_copied(env, monkeypatch, capsys):
    env.run()
    real_check = backup_module._check_force_file

    def check_then_edit(*args):
        result = real_check(*args)
        (env.source / "a.txt").write_bytes(b"edited")
        return result

    monkeypatch.setattr(backup_module, "_check_force_file", check_then_edit)
    assert env.run("a.txt") == 1
    assert "CONTENT_MISMATCH: a.txt" in capsys.readouterr().err
    assert env.objects() == ["v000001/a.txt", "v000001/b.txt"]


def test_stored_copy_changed_after_reading_back_is_not_signed(env, monkeypatch, capsys):
    real_read = LocalDirStore.iter_blocks

    def read_then_change(self, key, version_id):
        yield from real_read(self, key, version_id)
        (env.store / key).write_bytes(b"changed")

    monkeypatch.setattr(LocalDirStore, "iter_blocks", read_then_change)
    assert env.run() == 2
    assert "commit check failed" in capsys.readouterr().err
    assert not (env.root / "manifests/latest.json").exists()


@pytest.mark.parametrize("folder", ["backups", "backups/ds-test/data", "backups/ds-test/manifests"])
def test_link_inside_the_store_is_refused(env, tmp_path: Path, capsys, folder: str):
    LocalDirStore(env.store).initialize()
    link = env.store / folder
    link.parent.mkdir(parents=True, exist_ok=True)
    _junction(link, tmp_path / "outside")
    assert env.run() == 2
    assert "link inside the store" in capsys.readouterr().err
    assert list((tmp_path / "outside").iterdir()) == []


def test_second_backup_of_a_dataset_at_the_same_time_is_refused(env, monkeypatch, capsys):
    codes = []
    real_scan = backup_module.scan_source

    def scan_during_another_run(source):
        monkeypatch.setattr(backup_module, "scan_source", real_scan)
        codes.append(env.run())
        return real_scan(source)

    monkeypatch.setattr(backup_module, "scan_source", scan_during_another_run)
    assert env.run() == 0
    assert codes == [2]
    assert "already running" in capsys.readouterr().err


def test_summary_does_not_claim_unchanged_files_were_checked(env, capsys):
    env.run()
    env.run()
    assert "2 unchanged and not re-read" in capsys.readouterr().out


def test_file_removed_after_the_scan_does_not_stop_the_backup(env, monkeypatch, capsys):
    real_scan = backup_module.scan_source

    def scan_then_remove(source):
        scan = real_scan(source)
        (env.source / "a.txt").unlink()
        return scan

    monkeypatch.setattr(backup_module, "scan_source", scan_then_remove)
    assert env.run() == 1
    assert "UNSTABLE_FILE: a.txt" in capsys.readouterr().err
    assert list(env.latest().files) == ["b.txt"]


def test_file_removed_during_the_scan_is_skipped(env, monkeypatch):
    results = [FileNotFoundError("removed"), False]

    def is_link(st):
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(backup_module, "is_link", is_link)
    assert list(backup_module.scan_source(env.source).files) == ["b.txt"]
