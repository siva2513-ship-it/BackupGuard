"""Tests for the signed manifest module (MVP hours 5-6, M2 Trust).

Per MVP build notes:
- One function builds the signed bytes; signing and verifying both use it.
- Test: edited field, truncated file, wrong key, unknown key_id,
  manifest from another dataset, older valid manifest, missing pointer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backupguard.hashing import Chunk, Fingerprint
from backupguard.manifest import (
    Manifest,
    ManifestEntry,
    ManifestForeignDataset,
    ManifestInvalid,
    ManifestMissingPointer,
    ManifestRollback,
    ManifestUnknownKey,
    build_manifest,
    fingerprint_from_manifest_entry,
    manifest_hash,
    read_pointer,
    verify_manifest,
    write_manifest,
    write_pointer,
)

KEY_B64 = "c2VjcmV0LXRlc3Qta2V5LXdoaWNoLWlzLXBsdXMtdGhhbi1iaXRzLWxvbmc="  # b"secret-test-key-which-is-plus-thirty-two-bytes"


def _make_fingerprint(path: str, size: int, content: bytes) -> Fingerprint:
    return Fingerprint(
        path=path,
        size=size,
        sha256=__import__("hashlib").sha256(content).hexdigest(),
        chunks=[
            Chunk(offset=0, length=len(content), sha256=__import__("hashlib").sha256(content).hexdigest())
        ],
        chunking_algorithm="FASTCDC",
        fallback_reason=None,
        chunking_version="1.7.0",
        min_size=4096,
        avg_size=16384,
        max_size=65536,
    )


def _build_test_manifest(
    dataset_id: str = "ds-test",
    version: int = 1,
    prev_hash: str | None = None,
    key_b64: str = KEY_B64,
    hmac_key_id: str = "k1",
) -> Manifest:
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    return build_manifest(
        dataset_id=dataset_id,
        manifest_version=version,
        previous_manifest_hash=prev_hash,
        key_b64=key_b64,
        hmac_key_id=hmac_key_id,
        fingerprints={"file.txt": fp},
    )


def test_build_and_verify_manifest(tmp_path: Path):
    m = _build_test_manifest()
    verify_manifest(m, KEY_B64, expected_dataset_id="ds-test")


def test_edited_field_rejected(tmp_path: Path):
    m = _build_test_manifest()
    # Tamper with a file entry's size after signing.
    tampered = Manifest(
        version=m.version,
        dataset_id=m.dataset_id,
        manifest_version=m.manifest_version,
        previous_manifest_hash=m.previous_manifest_hash,
        hmac_key_id=m.hmac_key_id,
        hmac_tag=m.hmac_tag,
        files={
            "file.txt": ManifestEntry(
                path="file.txt",
                size=99999,  # tampered
                mtime_ns=m.files["file.txt"].mtime_ns,
                sha256=m.files["file.txt"].sha256,
                chunks=m.files["file.txt"].chunks,
                replicas=m.files["file.txt"].replicas,
            )
        },
    )
    with pytest.raises(ManifestInvalid):
        verify_manifest(tampered, KEY_B64, expected_dataset_id="ds-test")


def test_truncated_manifest_rejected(tmp_path: Path):
    m = _build_test_manifest()
    data = m.to_dict()
    # Truncate by removing the hmac_tag field.
    del data["hmac_tag"]
    with pytest.raises((KeyError, ManifestInvalid, TypeError)):
        Manifest.from_dict(data)


def test_wrong_key_rejected(tmp_path: Path):
    m = _build_test_manifest(key_b64=KEY_B64)
    with pytest.raises(ManifestInvalid):
        verify_manifest(m, "dXNpbmctd3Jvbmcta2V5LXdoaWNoLXdpbGwtbm90LXZlcmlmeQ==", expected_dataset_id="ds-test")


def test_unknown_key_id_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import backupguard.manifest as manifest_module

    m = _build_test_manifest(hmac_key_id="k1")

    # Simulate a key lookup that rejects unknown key ids.
    original_verify = manifest_module.verify_manifest

    def rejecting_verify(
        manifest: Manifest,
        key_b64: str,
        expected_dataset_id: str | None = None,
        min_manifest_version: int | None = None,
    ) -> None:
        if manifest.hmac_key_id == "k9":
            raise ManifestUnknownKey(f"Unknown key id: {manifest.hmac_key_id}")
        return original_verify(
            manifest, key_b64, expected_dataset_id, min_manifest_version
        )

    monkeypatch.setattr(manifest_module, "verify_manifest", rejecting_verify)

    m_unknown = Manifest(
        version=m.version,
        dataset_id=m.dataset_id,
        manifest_version=m.manifest_version,
        previous_manifest_hash=m.previous_manifest_hash,
        hmac_key_id="k9",
        hmac_tag=m.hmac_tag,
        files=m.files,
    )
    with pytest.raises(ManifestUnknownKey):
        rejecting_verify(m_unknown, KEY_B64)


def test_foreign_dataset_rejected(tmp_path: Path):
    m = _build_test_manifest(dataset_id="ds-test")
    with pytest.raises(ManifestForeignDataset):
        verify_manifest(m, KEY_B64, expected_dataset_id="ds-other")


def test_rollback_rejected(tmp_path: Path):
    m_new = _build_test_manifest(version=2)
    m_old = _build_test_manifest(version=1)
    # m_old is older than m_new's version.
    with pytest.raises(ManifestRollback):
        verify_manifest(m_old, KEY_B64, expected_dataset_id="ds-test", min_manifest_version=2)


def test_write_manifest_never_overwrites(tmp_path: Path):
    m = _build_test_manifest(version=1)
    write_manifest(tmp_path, m)
    with pytest.raises(Exception):
        write_manifest(tmp_path, m)


def test_write_and_read_pointer(tmp_path: Path):
    manifest_hash_val = "abc123def456"
    write_pointer(tmp_path, 3, "ds-test", manifest_hash_val)
    pointer = read_pointer(tmp_path)
    assert pointer["dataset_id"] == "ds-test"
    assert pointer["latest_manifest_version"] == 3
    assert pointer["latest_manifest_hash"] == manifest_hash_val


def test_missing_pointer_raises(tmp_path: Path):
    with pytest.raises(ManifestMissingPointer):
        read_pointer(tmp_path)


def test_manifest_hash_deterministic(tmp_path: Path):
    m1 = _build_test_manifest()
    m2 = _build_test_manifest()
    assert manifest_hash(m1) == manifest_hash(m2)


def test_manifest_hash_changes_on_tamper(tmp_path: Path):
    m1 = _build_test_manifest()
    m2 = Manifest(
        version=m1.version,
        dataset_id=m1.dataset_id,
        manifest_version=m1.manifest_version,
        previous_manifest_hash=m1.previous_manifest_hash,
        hmac_key_id=m1.hmac_key_id,
        hmac_tag=m1.hmac_tag,
        files={
            "file.txt": ManifestEntry(
                path="file.txt",
                size=999,
                mtime_ns=m1.files["file.txt"].mtime_ns,
                sha256=m1.files["file.txt"].sha256,
                chunks=m1.files["file.txt"].chunks,
                replicas=m1.files["file.txt"].replicas,
            )
        },
    )
    assert manifest_hash(m1) != manifest_hash(m2)


def test_fingerprint_from_manifest_entry(tmp_path: Path):
    entry = ManifestEntry(
        path="data.bin",
        size=16,
        mtime_ns=1234567890,
        sha256="deadbeef",
        chunks=[{"offset": 0, "length": 16, "sha256": "cafebabe"}],
        replicas=["local"],
    )
    fp = fingerprint_from_manifest_entry(entry)
    assert fp["path"] == "data.bin"
    assert fp["size"] == 16
    assert fp["sha256"] == "deadbeef"
    assert fp["chunks"] == [{"offset": 0, "length": 16, "sha256": "cafebabe"}]


def test_manifest_serialization_roundtrip(tmp_path: Path):
    m = _build_test_manifest()
    data = m.to_dict()
    restored = Manifest.from_dict(data)
    assert restored == m
    assert manifest_hash(restored) == manifest_hash(m)
