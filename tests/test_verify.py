"""Tests for the L3 deep check (FR-07; AC-05, AC-06, AC-07, AC-10, AC-20)."""

from __future__ import annotations

import base64
import errno
import json
import os
import random
import re
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import backupguard.backup as backup_module
import backupguard.verify as verify_module
from backupguard.cli import main
from backupguard.manifest import KeyStore, ManifestStore, build_manifest, manifest_hash
from backupguard.storage import LocalDirStore, StoreError, StorePermissionDenied, StoreUnreachable

KEY_B64 = base64.b64encode(b"a" * 32).decode()
MIB = 1024 * 1024


def damage(path: Path, offset: int = 0) -> None:
    """Flip one bit and restore the times, as silent corruption would look."""
    times = path.stat()
    with open(path, "r+b") as fh:
        fh.seek(offset)
        byte = fh.read(1)[0]
        fh.seek(offset)
        fh.write(bytes([byte ^ 1]))
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


def snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def env(tmp_path: Path, monkeypatch, capsys) -> SimpleNamespace:
    """A backed-up source with a small, a large and an empty file."""
    work, source, store = tmp_path / "work", tmp_path / "my source", tmp_path / "store"
    work.mkdir()
    source.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HMAC_KEY_ID", "k1")
    monkeypatch.setenv("HMAC_KEY_B64", KEY_B64)
    monkeypatch.setattr(verify_module, "RETRY_DELAY", 0)
    (source / "a.txt").write_bytes(b"aaa")
    (source / "big.bin").write_bytes(random.Random(42).randbytes(5 * MIB))
    (source / "empty").write_bytes(b"")
    root = store / "backups" / "ds"

    def backup(*options: str) -> int:
        return main(["backup", str(source), str(store), "--dataset", "ds", *options])

    def verify() -> tuple[int, str]:
        capsys.readouterr()
        code = main(["verify", "ds", "--level", "L3"])
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    def manifest():
        keystore = KeyStore()
        keystore.add_key("k1", KEY_B64)
        return ManifestStore(root / "manifests", keystore, "ds").read_latest_manifest()

    def findings() -> list[dict]:
        newest = sorted((work / "state/audits/ds").glob("*.json"))[-1]
        return json.loads(newest.read_text())["findings"]

    assert backup() == 0
    return SimpleNamespace(
        source=source, store=store, root=root, work=work, data=root / "data/v000001",
        backup=backup, verify=verify, manifest=manifest, findings=findings,
        status=lambda name: [f["status"] for f in findings() if f["file"] == name],
    )


# ------------------------------------------------------------------ detection


def test_healthy_backup_is_verified_and_nothing_is_written_to_it(env):
    before = snapshot(env.store), snapshot(env.source)
    code, out = env.verify()
    assert code == 0
    assert "3 VERIFIED" in out and "5.0 MiB read" in out
    assert (snapshot(env.store), snapshot(env.source)) == before


def test_silent_damage_is_found_in_the_right_chunk(env):
    chunks = env.manifest().files["big.bin"].chunks
    assert len(chunks) > 2
    target = env.data / "big.bin"
    before = target.stat()
    damage(target, chunks[1]["offset"] + 10)
    after = target.stat()
    # A timestamp check sees nothing, and neither does the next backup.
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert env.backup() == 0

    code, out = env.verify()
    assert code == 1
    end = chunks[1]["offset"] + chunks[1]["length"] - 1
    assert f"CORRUPTED: big.bin: 1 of {len(chunks)} chunks damaged" in out
    assert f"chunk 1: bytes {chunks[1]['offset']}-{end}" in out
    assert "Do not delete your original or other copies" in out
    assert env.status("a.txt") == ["VERIFIED"]


def test_every_random_bit_flip_is_located(env):
    chunks = env.manifest().files["big.bin"].chunks
    target = env.data / "big.bin"
    rng = random.Random(7)
    offsets = [0, 5 * MIB - 1, chunks[1]["offset"], chunks[1]["offset"] - 1, MIB, MIB - 1]
    for offset in offsets + [rng.randrange(5 * MIB) for _ in range(14)]:
        damage(target, offset)
        assert env.verify()[0] == 1
        (finding,) = [f for f in env.findings() if f["file"] == "big.bin"]
        start, end = map(int, finding["byte_range"].split("-"))
        chunk = chunks[int(finding["chunk_id"])]
        assert (start, end - start + 1) == (chunk["offset"], chunk["length"])
        assert start <= offset <= end
        damage(target, offset)  # flip it back
    assert env.verify()[0] == 0


@pytest.mark.parametrize("size", [0, 100, 5 * MIB + 9])
def test_wrong_size_is_reported(env, size: int):
    os.truncate(env.data / "big.bin", size)
    code, out = env.verify()
    assert code == 1
    assert "CONTENT_MISMATCH: big.bin: " in out
    assert f"size is {size} bytes instead of {5 * MIB}" in out
    (finding,) = [f for f in env.findings() if f["file"] == "big.bin"]
    every_chunk = ",".join(str(i) for i in range(len(env.manifest().files["big.bin"].chunks)))
    assert finding["chunk_id"] == (every_chunk if size < 5 * MIB else None)


def test_missing_copy(env):
    (env.data / "a.txt").unlink()
    code, out = env.verify()
    assert code == 1 and "MISSING: a.txt" in out


def test_older_version_put_back_is_stale(env):
    (env.source / "a.txt").write_bytes(b"new")
    assert env.backup() == 0
    shutil.copyfile(env.data / "a.txt", env.root / "data/v000002/a.txt")
    code, out = env.verify()
    assert code == 1 and "STALE: a.txt" in out


def test_replaced_and_rewritten_copies(env):
    (env.data / "a.txt").write_bytes(b"zzz")
    os.utime(env.data / "big.bin", ns=(1, 10**18))
    assert env.verify()[0] == 1
    assert env.status("a.txt") == ["CONTENT_MISMATCH"]
    assert env.status("big.bin") == ["VERIFIED"]


# ------------------------------------------------------------------ what to do


def test_printed_command_stores_a_fresh_copy_and_keeps_the_damaged_one(env):
    damage(env.data / "a.txt")
    damaged = (env.data / "a.txt").read_bytes()
    code, out = env.verify()
    assert code == 1 and "Your original is healthy" in out
    command = re.search(r"python -m backupguard (.*)", out)[1]
    assert main(shlex.split(command.replace("\\", "/"))) == 0

    assert (env.root / "data/v000002/a.txt").read_bytes() == b"aaa"
    assert (env.data / "a.txt").read_bytes() == damaged  # never deleted or changed
    assert env.verify()[0] == 0


def test_damaged_original_is_never_offered_as_the_repair(env):
    damage(env.data / "a.txt")
    damage(env.source / "a.txt")
    code, out = env.verify()
    assert code == 1
    assert "Your original does not match either" in out
    assert "--force-file" not in out
    assert env.backup("--force-file", "a.txt") == 2


def test_silently_damaged_original_is_reported(env):
    damage(env.source / "a.txt")
    code, out = env.verify()
    assert code == 1 and "OUTDATED: a.txt: source_changed_silently" in out
    assert env.status("a.txt") == ["VERIFIED", "OUTDATED"]


def test_edited_original(env):
    (env.source / "a.txt").write_bytes(b"edited")
    code, out = env.verify()
    assert code == 1 and "OUTDATED: a.txt" in out
    assert "Stored copies:   INTACT" in out and "Source coverage: INCOMPLETE" in out
    damage(env.data / "a.txt")
    code, out = env.verify()
    assert code == 1 and "edited after this backup" in out and "--force-file" not in out


def test_lost_original_points_to_an_earlier_version(env):
    (env.source / "a.txt").write_bytes(b"new")
    env.backup()
    damage(env.root / "data/v000002/a.txt")
    shutil.rmtree(env.source)
    code, out = env.verify()
    assert code == 1
    assert "source not available" in out
    assert "An earlier version is stored at backups/ds/data/v000001/a.txt" in out


def test_last_intact_time_comes_from_earlier_checks(env):
    damage(env.data / "a.txt")
    assert "no earlier check found it intact" in env.verify()[1]
    damage(env.data / "a.txt")
    env.verify()
    started = json.loads(sorted((env.work / "state/audits/ds").glob("*"))[-1].read_text())["started"]
    (env.work / "state/audits/ds/99999999-broken.json").write_text("{")
    damage(env.data / "a.txt")
    assert f"last intact: {started}" in env.verify()[1]


# ------------------------------------------------------------------ coverage


def test_new_source_file_is_unprotected(env):
    (env.source / "sub").mkdir()
    (env.source / "sub/new.txt").write_bytes(b"new")
    code, out = env.verify()
    assert code == 1 and "UNPROTECTED: sub/new.txt" in out
    assert "Stored copies:   INTACT" in out and "Source coverage: INCOMPLETE" in out
    assert env.backup() == 0
    code, out = env.verify()
    assert code == 0 and "Source coverage: COMPLETE" in out


def test_deleted_source_file_is_information(env):
    (env.source / "a.txt").unlink()
    code, out = env.verify()
    assert code == 0 and "SOURCE_DELETED: a.txt" in out


def test_new_time_with_the_same_content_is_not_outdated(env):
    os.utime(env.source / "a.txt", ns=(10**18, 10**18))
    assert env.verify()[0] == 0


def test_missing_source_folder_reports_no_deletions(env):
    shutil.rmtree(env.source)
    code, out = env.verify()
    assert code == 0 and "SOURCE_DELETED" not in out
    assert "Source coverage: NOT FULLY COMPARED" in out


def test_unreadable_source_file_and_folder(env, monkeypatch):
    (env.source / "sub").mkdir()
    real_hash, real_scan = verify_module.sha256_file, verify_module.scan_source

    def sha256_file(path):
        if path.name == "a.txt":
            raise PermissionError("in use")
        return real_hash(path)

    def scan_source(source):
        scan = real_scan(source)
        scan.unreadable.append("sub")
        return scan

    monkeypatch.setattr(verify_module, "sha256_file", sha256_file)
    monkeypatch.setattr(verify_module, "scan_source", scan_source)
    code, out = env.verify()
    assert code == 2
    assert "NOT_VERIFIED: a.txt: the original could not be read" in out
    assert "PERMISSION_DENIED: sub" in out
    assert "Stored copies:   INTACT" in out
    assert "Source coverage: NOT FULLY COMPARED" in out


def test_files_no_manifest_mentions_are_orphaned(env):
    extra = env.root / "data/v000007/left.txt"
    extra.parent.mkdir()
    extra.write_bytes(b"x")
    code, out = env.verify()
    assert code == 0 and "ORPHANED: backups/ds/data/v000007/left.txt" in out


def test_older_versions_are_not_orphaned(env):
    (env.source / "a.txt").write_bytes(b"new")
    env.backup()
    assert "ORPHANED" not in env.verify()[1]


def test_missing_copy_is_not_complete_coverage(env):
    assert "COMPLETE (3 of 3 source files" in env.verify()[1]
    (env.data / "a.txt").unlink()
    assert "Source coverage: INCOMPLETE (2 of 3 source files" in env.verify()[1]


def _change_source_after_hashing(env, monkeypatch, times: int) -> None:
    real, calls = verify_module.sha256_file, []

    def sha256_file(path):
        digest = real(path)
        if path.name == "a.txt" and len(calls) < times:
            calls.append(1)
            os.utime(env.source / "a.txt", ns=(10**9 * len(calls),) * 2)
        return digest

    monkeypatch.setattr(verify_module, "sha256_file", sha256_file)


def test_source_that_keeps_changing_is_unstable(env, monkeypatch):
    _change_source_after_hashing(env, monkeypatch, 99)
    code, out = env.verify()
    assert code == 2 and "UNSTABLE_FILE: a.txt: the original kept changing" in out
    assert "NOT FULLY COMPARED (2 of 3" in out


def test_source_that_changes_once_is_read_again(env, monkeypatch):
    _change_source_after_hashing(env, monkeypatch, 1)
    assert env.verify()[0] == 0


def test_unstable_source_is_never_offered_as_the_repair(env, monkeypatch):
    damage(env.data / "a.txt")
    _change_source_after_hashing(env, monkeypatch, 99)
    assert "--force-file" not in env.verify()[1]


def test_strict_needs_the_source(env, capsys):
    strict = ["verify", "ds", "--level", "L3", "--strict"]
    assert main(strict) == 0
    shutil.rmtree(env.source)
    assert main(strict) == 2
    assert env.verify()[0] == 0
    damage(env.data / "a.txt")
    assert main(strict) == 1


def test_audit_record_identifies_the_checked_copy(env):
    env.verify()
    audit = json.loads(sorted((env.work / "state/audits/ds").glob("*"))[-1].read_text())
    assert (audit["source_compared"], audit["source_files"]) == (True, 3)
    assert audit["source_files_protected"] == audit["files_verified"] == 3
    assert audit["store_id"] == LocalDirStore(env.store).store_id
    (finding,) = [f for f in audit["findings"] if f["file"] == "a.txt"]
    replica = env.manifest().files["a.txt"].replicas[0]
    assert finding["key"] == replica["key"] and finding["bytes_read"] == 3
    assert finding["expected_version_id"] == finding["observed_version_id"] == replica["version_id"]


# ------------------------------------------------------------------ could not check


def test_disconnected_store_marks_no_file(env):
    env.store.rename(env.store.with_name("away"))
    code, out = env.verify()
    assert code == 2 and "UNREACHABLE" in out
    assert "MISSING" not in out and "CORRUPTED" not in out


def test_another_store_at_the_same_path(env):
    env.store.rename(env.store.with_name("away"))
    LocalDirStore(env.store).initialize()
    code, out = env.verify()
    assert code == 2 and "UNREACHABLE" in out


def test_store_disconnected_during_the_check(env, monkeypatch):
    damage(env.data / "a.txt")
    real = LocalDirStore.iter_blocks

    def iter_blocks(self, key, version_id):
        if key.endswith("big.bin"):
            raise StoreUnreachable("unplugged")
        yield from real(self, key, version_id)

    monkeypatch.setattr(LocalDirStore, "iter_blocks", iter_blocks)
    code, out = env.verify()
    assert code == 1  # the damage found before that is still reported
    assert "UNREACHABLE: backup records: unplugged; 2 of 3 files were not checked" in out
    assert env.status("big.bin") == []


def test_store_disconnected_while_reading_manifests(env, monkeypatch):
    real = verify_module.check_trust

    def unplug_first(*args):
        env.store.rename(env.store.with_name("away"))
        return real(*args)

    monkeypatch.setattr(verify_module, "check_trust", unplug_first)
    code, out = env.verify()
    assert code == 2 and "UNREACHABLE" in out and "ROLLBACK" not in out


def _fail_reads(monkeypatch, make_error, times: int = 99) -> list[int]:
    calls: list[int] = []
    real = LocalDirStore.iter_blocks

    def iter_blocks(self, key, version_id):
        if key.endswith("a.txt") and len(calls) < times:
            calls.append(1)
            raise make_error()
        yield from real(self, key, version_id)

    monkeypatch.setattr(LocalDirStore, "iter_blocks", iter_blocks)
    return calls


def _io_error(code: int) -> StoreError:
    error = StoreError("store I/O error")
    error.__cause__ = OSError(code, "failed")
    return error


@pytest.mark.parametrize(
    "make_error, attempts, status, exit_code",
    [
        (lambda: StorePermissionDenied("denied"), 1, "PERMISSION_DENIED", 2),
        (lambda: _io_error(errno.EIO), 3, "CORRUPTED", 1),
        (lambda: _io_error(errno.ENOMEM), 3, "NOT_VERIFIED", 2),
    ],
)
def test_read_errors(env, monkeypatch, make_error, attempts, status, exit_code):
    calls = _fail_reads(monkeypatch, make_error)
    assert env.verify()[0] == exit_code
    assert env.status("a.txt") == [status]
    assert len(calls) == attempts


def test_short_interruption_is_retried(env, monkeypatch):
    _fail_reads(monkeypatch, lambda: StoreUnreachable("blip"), times=2)
    assert env.verify()[0] == 0


def test_copy_changing_while_it_is_read(env, monkeypatch):
    real = LocalDirStore.iter_blocks

    def iter_blocks(self, key, version_id):
        yield from real(self, key, version_id)
        if key.endswith("a.txt"):
            with open(env.data / "a.txt", "ab") as fh:
                fh.write(b"x")

    monkeypatch.setattr(LocalDirStore, "iter_blocks", iter_blocks)
    assert env.verify()[0] == 2
    assert env.status("a.txt") == ["UNSTABLE_FILE"]


# ------------------------------------------------------------------ trust


def test_tampered_store_manifest_uses_the_local_copy(env):
    path = env.root / "manifests/v000001.json"
    original = path.read_bytes()
    path.write_bytes(original.replace(b'"size":3', b'"size":4', 1))
    damage(env.data / "a.txt")
    tampered = path.read_bytes()
    assert tampered != original
    code, out = env.verify()
    assert code == 3 and "MANIFEST_INVALID" in out
    assert env.status("a.txt") == ["CORRUPTED"]  # files are still checked
    assert path.read_bytes() == tampered  # never signed again


def test_tampered_local_manifest_uses_the_store_copy(env):
    path = env.work / "state/manifests/ds/v000001.json"
    path.write_bytes(path.read_bytes().replace(b'"size":3', b'"size":4', 1))
    assert env.verify()[0] == 3
    assert env.status("a.txt") == ["VERIFIED"]


def test_store_rolled_back_to_an_older_backup(env):
    manifests = env.root / "manifests"
    old = {p.name: p.read_bytes() for p in manifests.glob("*.json")}
    env.backup()
    (manifests / "v000002.json").unlink()
    (manifests / "latest.json").write_bytes(old["latest.json"])
    code, out = env.verify()
    assert code == 3 and "MANIFEST_ROLLBACK" in out


def _local_pointer_put_back(env, backups: int) -> None:
    pointer = env.work / "state/manifests/ds/latest.json"
    old = pointer.read_bytes()
    for _ in range(backups):
        env.backup()
    pointer.write_bytes(old)


def test_local_pointer_one_version_behind_is_repaired(env):
    _local_pointer_put_back(env, 1)  # what an interrupted backup leaves
    assert env.verify()[0] == 0
    assert env.backup() == 0
    pointer = json.loads((env.work / "state/manifests/ds/latest.json").read_text())
    assert pointer["latest_manifest_version"] == 3


def test_local_pointer_is_repaired_before_the_next_backup_starts(env, monkeypatch):
    """Two interruptions in a row must not look like a rollback."""
    _local_pointer_put_back(env, 1)
    with monkeypatch.context() as m:
        m.setattr(backup_module, "build_manifest", lambda **kwargs: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            env.backup()
    pointer = json.loads((env.work / "state/manifests/ds/latest.json").read_text())
    assert pointer["latest_manifest_version"] == 2


def test_local_pointer_far_behind_is_a_rollback(env):
    _local_pointer_put_back(env, 2)
    code, out = env.verify()
    assert code == 3 and "MANIFEST_ROLLBACK" in out
    assert env.backup() == 3


def test_no_good_manifest_stops_the_check(env):
    for folder in (env.root / "manifests", env.work / "state/manifests/ds"):
        (folder / "v000001.json").write_text("{}")
    assert env.verify()[0] == 3
    assert [f["file"] for f in env.findings()] == [None]


def _publish(env, version: int, fingerprints: dict, approved: bool) -> None:
    keystore = KeyStore()
    keystore.add_key("k1", KEY_B64)
    store = ManifestStore(env.root / "manifests", keystore, "ds")
    previous = store.read_latest_manifest()
    manifest = build_manifest(
        dataset_id="ds", manifest_version=version, hmac_key_id="k1", keystore=keystore,
        previous_manifest_hash=manifest_hash(previous), fingerprints=fingerprints,
        replicas={path: list(previous.files[path].replicas) for path in fingerprints},
    )
    store.publish(manifest, "k1", approved=approved)


def test_unapproved_manifest_never_hides_a_missing_file(env):
    _publish(env, 2, {}, approved=False)
    (env.data / "a.txt").unlink()
    code, out = env.verify()
    assert code == 1 and "MISSING: a.txt" in out
    assert "version 2 was interrupted before it was approved, so version 1 was checked" in out


def test_signed_chunk_hashes_must_match_too(env):
    entry = env.manifest().files["a.txt"]
    fp = backup_module._entry_to_fingerprint(entry)
    wrong = replace(fp, chunks=[replace(fp.chunks[0], sha256="0" * 64)])
    _publish(env, 2, {"a.txt": wrong}, approved=True)
    code, out = env.verify()
    assert code == 3 and "MANIFEST_INVALID: a.txt" in out


def test_first_backup_interrupted_before_approval(env):
    (env.root / "manifests/latest.json").unlink()
    shutil.rmtree(env.work / "state/manifests")
    code, out = env.verify()
    assert code == 2 and "first backup was interrupted" in out


def test_last_intact_time_is_for_the_same_copy(env):
    env.verify()
    (env.source / "a.txt").write_bytes(b"new")
    env.backup()
    damage(env.root / "data/v000002/a.txt")
    assert "no earlier check found it intact" in env.verify()[1]


def test_backup_interrupted_after_publishing_is_reported_and_not_changed(env, monkeypatch):
    (env.source / "a.txt").write_bytes(b"new")
    real = ManifestStore.publish

    def publish(self, *args, **kwargs):
        if "state" in self.manifest_dir.parts:
            raise KeyboardInterrupt
        real(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(ManifestStore, "publish", publish)
        with pytest.raises(KeyboardInterrupt):
            env.backup()
    before = snapshot(env.store)
    code, out = env.verify()
    assert code == 0 and "version 2" in out  # the store's own pointer approves it
    assert snapshot(env.store) == before


# ------------------------------------------------------------------ command


def test_unknown_dataset_and_unbuilt_levels(env, capsys):
    assert main(["verify", "other", "--level", "L3"]) == 2
    assert "run backup first" in capsys.readouterr().err
    assert main(["verify", "../ds", "--level", "L3"]) == 2
    for level in ("L1", "L2"):
        assert main(["verify", "ds", "--level", level]) == 2
        assert "not implemented yet" in capsys.readouterr().err


def test_moved_store_is_found_after_the_next_backup(env):
    moved = env.store.with_name("moved")
    env.store.rename(moved)
    assert main(["backup", str(env.source), str(moved), "--dataset", "ds"]) == 0
    assert env.verify()[0] == 0


def test_audit_records_contain_no_key(env):
    env.verify()
    text = "".join(p.read_text() for p in (env.work / "state").rglob("*.json"))
    assert KEY_B64 not in text


def test_file_names_the_console_cannot_show(env):
    name = "caf\u00e9 \u65e5\u672c.txt"
    (env.source / name).write_bytes(b"x")
    env.backup()
    damage(env.root / "data/v000002" / name)
    code, out = env.verify()
    assert code == 1 and out.isascii()
