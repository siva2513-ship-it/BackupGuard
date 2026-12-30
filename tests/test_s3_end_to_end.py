"""Backup and L3 verify against S3, simulated with moto (no AWS account needed)."""

from __future__ import annotations

import base64
import random
import re
import shlex
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError, IncompleteReadError
from moto import mock_aws

import backupguard.storage_s3 as s3_module
import backupguard.verify as verify_module
from backupguard.cli import main
from backupguard.manifest import (
    KeyStore,
    ManifestChainError,
    ManifestStore,
    RemoteManifestStore,
    build_manifest,
)
from backupguard.storage import StoreError, open_store
from backupguard.storage_s3 import S3Store

MIB = 1024 * 1024
DATA = "backups/ds/data/v000001/"


@pytest.fixture
def env(tmp_path: Path, monkeypatch, capsys):
    work, source = tmp_path / "work", tmp_path / "source"
    work.mkdir()
    source.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HMAC_KEY_B64", base64.b64encode(b"a" * 32).decode())
    monkeypatch.setattr(verify_module, "RETRY_DELAY", 0)
    (source / "a.txt").write_bytes(b"aaa")
    (source / "big.bin").write_bytes(random.Random(1).randbytes(3 * MIB))
    (source / "empty").write_bytes(b"")

    def run(*args: str) -> tuple[int, str]:
        capsys.readouterr()
        code = main(list(args))
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="bucket-one")
        client.put_bucket_versioning(
            Bucket="bucket-one", VersioningConfiguration={"Status": "Enabled"}
        )
        backup = lambda *options: run(  # noqa: E731
            "backup", str(source), "s3://bucket-one", "--dataset", "ds", *options
        )
        code, out = backup()
        assert code == 0, out
        yield SimpleNamespace(
            source=source, work=work, client=client, run=run, backup=backup,
            verify=lambda: run("verify", "ds", "--level", "L3"),
            keys=lambda: [o.path for o in S3Store("bucket-one").list()],
            replace=lambda key, body: client.put_object(Bucket="bucket-one", Key=key, Body=body),
        )


def test_backup_and_verify(env):
    assert env.keys() == [
        DATA + "a.txt", DATA + "big.bin", DATA + "empty", "backups/ds/manifests/v000001.json",
    ]
    code, out = env.verify()
    assert code == 0 and "3 VERIFIED" in out and "3.0 MiB read" in out


def test_second_backup_copies_only_changes(env):
    (env.source / "a.txt").write_bytes(b"new")
    code, out = env.backup()
    assert code == 0 and "1 copied, 2 unchanged" in out
    assert "backups/ds/data/v000002/a.txt" in env.keys()
    assert "backups/ds/data/v000002/big.bin" not in env.keys()
    assert env.verify()[0] == 0


def test_replaced_object_is_found_and_a_fresh_copy_fixes_it(env):
    body = bytearray((env.source / "big.bin").read_bytes())
    body[2 * MIB] ^= 1
    env.replace(DATA + "big.bin", bytes(body))
    code, out = env.verify()
    assert code == 1 and "CONTENT_MISMATCH: big.bin: 1 of" in out
    start, end = map(int, re.search(r"bytes (\d+)-(\d+)", out).groups())
    assert start <= 2 * MIB <= end

    command = re.search(r"python -m backupguard (.*)", out)[1]
    assert env.run(*shlex.split(command.replace("\\", "/")))[0] == 0
    assert env.verify()[0] == 0


def test_damage_with_the_same_version_id_is_corruption(env, monkeypatch):
    real = S3Store.iter_blocks

    def iter_blocks(self, key, version_id):
        data = b"".join(real(self, key, version_id))
        yield b"aab" if key.endswith("a.txt") else data

    monkeypatch.setattr(S3Store, "iter_blocks", iter_blocks)
    code, out = env.verify()
    assert code == 1 and "CORRUPTED: a.txt" in out


def test_deleted_object_and_tampered_manifest(env):
    env.client.delete_object(Bucket="bucket-one", Key=DATA + "a.txt")
    code, out = env.verify()
    assert code == 1 and "MISSING: a.txt" in out
    env.replace("backups/ds/manifests/v000001.json", b"{}")
    code, out = env.verify()
    assert code == 3 and "MANIFEST_INVALID" in out and "MISSING: a.txt" in out
    assert env.backup()[0] == 3


@pytest.mark.parametrize("version", [1, 2])
def test_manifest_that_does_not_follow_the_last_one_is_not_uploaded(env, version):
    keystore = KeyStore()
    keystore.add_key("k1", base64.b64encode(b"a" * 32).decode())
    store = RemoteManifestStore(S3Store("bucket-one"), "backups/ds/manifests", keystore, "ds")
    manifest = build_manifest(
        dataset_id="ds", manifest_version=version, previous_manifest_hash=None,
        hmac_key_id="k1", fingerprints={}, keystore=keystore,
    )
    before = env.keys()
    with pytest.raises(ManifestChainError):
        store.publish(manifest, "k1")
    assert env.keys() == before


def test_local_pointer_decides_which_version_is_approved(env):
    pointer = env.work / "state/manifests/ds/latest.json"
    old = pointer.read_bytes()
    (env.source / "a.txt").unlink()
    env.backup()
    pointer.write_bytes(old)
    env.client.delete_object(Bucket="bucket-one", Key=DATA + "a.txt")
    code, out = env.verify()
    assert code == 1 and "MISSING: a.txt" in out and "so version 1 was checked" in out
    assert env.backup()[0] == 0  # finishes the interrupted backup
    assert env.verify()[0] == 0


def test_damaged_local_manifest_uses_the_copy_on_s3(env):
    (env.work / "state/manifests/ds/v000001.json").write_text("{}")
    code, out = env.verify()
    assert code == 3 and "3 VERIFIED" in out


def test_replaced_object_says_if_the_recorded_version_is_left(env):
    version = env.client.head_object(Bucket="bucket-one", Key=DATA + "a.txt")["VersionId"]
    env.replace(DATA + "a.txt", b"zzz")
    code, out = env.verify()
    assert code == 1 and f"version {version} is still in the bucket and intact" in out
    env.client.delete_object(Bucket="bucket-one", Key=DATA + "a.txt", VersionId=version)
    assert f"version {version} is no longer in the bucket" in env.verify()[1]
    env.replace(DATA + "a.txt", b"aaa")
    code, out = env.verify()
    assert code == 0 and "VERIFIED: a.txt: rewritten with the same content" in out
    assert "no longer in the bucket" in out


def test_damaged_recorded_version_is_not_called_intact(env, monkeypatch):
    env.replace(DATA + "a.txt", b"zzz")
    monkeypatch.setattr(S3Store, "iter_blocks", lambda self, key, version_id: iter([b"zzz"]))
    monkeypatch.setattr(verify_module, "check_trust", _trust_local_copy)
    out = env.verify()[1]
    assert "is damaged too" in out and "still in the bucket and intact" not in out


def _trust_local_copy(published, state):
    chain = state.read_chain()
    return chain, chain, chain[-1].manifest_version


def test_newest_manifest_removed_is_a_rollback(env):
    env.backup()
    env.client.delete_object(Bucket="bucket-one", Key="backups/ds/manifests/v000002.json")
    code, out = env.verify()
    assert code == 3 and "MANIFEST_ROLLBACK" in out


def test_interrupted_backup_is_reported_and_then_finished(env, monkeypatch):
    real = ManifestStore.publish

    def publish(self, *args, **kwargs):
        if self.has_pointer:
            raise KeyboardInterrupt
        real(self, *args, **kwargs)

    (env.source / "a.txt").write_bytes(b"new")
    with monkeypatch.context() as m:
        m.setattr(ManifestStore, "publish", publish)
        with pytest.raises(KeyboardInterrupt):
            env.backup()
    code, out = env.verify()
    assert "version 2 was interrupted before it was approved, so version 1 was checked" in out
    assert code == 1  # a.txt is newer than version 1
    assert env.backup()[0] == 0
    code, out = env.verify()
    assert code == 0 and "version 3" in out


def test_backup_from_a_computer_without_state(env, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    code, out = env.backup()
    assert code == 0 and "no local record" in out and "version 2" in out


def test_connection_lost(env, monkeypatch):
    def fail(*args, **kwargs):
        raise EndpointConnectionError(endpoint_url="x")

    real_client = boto3.client

    def client(*args, **kwargs):
        s3 = real_client(*args, **kwargs)
        s3.head_bucket = fail
        return s3

    monkeypatch.setattr(s3_module.boto3, "client", client)
    for code, out in (env.verify(), env.backup()):
        assert code == 2 and "UNREACHABLE" in out and "MISSING" not in out


def test_download_cut_short_is_retried(env, monkeypatch):
    real, failures = S3Store.iter_blocks, []

    def iter_blocks(self, key, version_id):
        if key.endswith("big.bin") and len(failures) < 2:
            failures.append(1)
            with self._translate_errors(key):
                raise IncompleteReadError(actual_bytes=1, expected_bytes=2)
        yield from real(self, key, version_id)

    monkeypatch.setattr(S3Store, "iter_blocks", iter_blocks)
    assert env.verify()[0] == 0 and len(failures) == 2


def test_reads_are_one_request_for_the_recorded_version(env, monkeypatch):
    requests = []
    real_client = boto3.client

    def client(*args, **kwargs):
        s3 = real_client(*args, **kwargs)
        real_get = s3.get_object
        s3.get_object = lambda **kw: requests.append(kw) or real_get(**kw)
        return s3

    monkeypatch.setattr(s3_module.boto3, "client", client)
    assert env.verify()[0] == 0
    big = [r for r in requests if r["Key"].endswith("big.bin")]
    assert len(big) == 1 and big[0]["VersionId"] and "Range" not in big[0]


def test_file_too_large_for_s3_does_not_stop_the_backup(env, monkeypatch):
    monkeypatch.setattr(s3_module, "MAX_UPLOAD_BYTES", 50_000)  # manifests are smaller
    (env.source / "huge.bin").write_bytes(b"1" * 50_001)
    (env.source / "small").write_bytes(b"1")
    code, out = env.backup()
    assert code == 1 and "huge.bin: larger than 5 GiB" in out and "1 copied" in out


def test_dataset_cannot_silently_move_to_another_store(env, tmp_path):
    code, out = env.run("backup", str(env.source), str(tmp_path / "local"), "--dataset", "ds")
    assert code == 2 and "UNREACHABLE" in out


def test_bucket_without_versioning_is_refused(env):
    env.client.create_bucket(Bucket="bucket-two")
    code, out = env.run("backup", str(env.source), "s3://bucket-two", "--dataset", "other")
    assert code == 2 and "versioning" in out


@pytest.mark.parametrize("location", ["s3://", "s3:///x", "s3://Bad_Bucket", "s3://ab"])
def test_invalid_locations(location):
    with pytest.raises(StoreError, match="invalid S3 location"):
        open_store(location)
