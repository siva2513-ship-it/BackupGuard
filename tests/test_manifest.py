"""Tests for the signed manifest module (MVP hours 5-6, M2 Trust).

Per MVP build notes:
- One function builds the signed bytes; signing and verifying both use it.
- Test: edited field, truncated file, wrong key, unknown key_id,
  manifest from another dataset, older valid manifest, missing pointer.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
from pathlib import Path

import pytest

from backupguard.hashing import Chunk, Fingerprint
from backupguard.manifest import (
    Manifest,
    ManifestEntry,
    ManifestChainError,
    ManifestError,
    ManifestForeignDataset,
    ManifestInvalid,
    ManifestInvalidKey,
    ManifestMissingPointer,
    ManifestRollback,
    ManifestStore,
    ManifestUnknownKey,
    atomic_write_json,
    build_manifest,
    decode_key,
    fingerprint_from_manifest_entry,
    manifest_hash,
    read_pointer,
    sign_pointer,
    verify_chain,
    verify_manifest,
    verify_pointer,
    write_manifest,
    write_pointer,
)
import backupguard.manifest as manifest_module
from backupguard.status import MANIFEST_INVALID

KEY_B64 = base64.b64encode(b"secret-test-key-which-is-plus-thirty-two-bytes").decode()
KEY_B64_WRONG = base64.b64encode(b"wrong-key-which-is-also-thirty-two-bytes!").decode()
SHORT_KEY_B64 = base64.b64encode(b"short").decode()
NOT_B64 = "not valid base64!!!"


def _keystore():
    from backupguard.manifest import KeyStore

    ks = KeyStore()
    ks.add_key("k1", KEY_B64)
    ks.add_key("k2", KEY_B64_WRONG)
    return ks


def _make_fingerprint(
    path: str, size: int, content: bytes, mtime_ns: int = 1000
) -> Fingerprint:
    return Fingerprint(
        path=path,
        size=size,
        mtime_ns=mtime_ns,
        sha256=hashlib.sha256(content).hexdigest(),
        chunks=[
            Chunk(
                offset=0,
                length=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
            )
        ],
        chunking_algorithm="FASTCDC",
        fallback_reason=None,
        chunking_version="1.7.0",
        min_size=4096,
        avg_size=16384,
        max_size=65536,
    )


def _replica(size: int, **changes) -> dict:
    replica = {
        "store": "local",
        "key": "backups/ds-test/data/v000001/file.txt",
        "version_id": "1000",
        "size": size,
    }
    return {**replica, **changes}


def _build_test_manifest(
    dataset_id: str = "ds-test",
    version: int = 1,
    prev_hash: str | None = None,
    hmac_key_id: str = "k1",
) -> Manifest:
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    return build_manifest(
        dataset_id=dataset_id,
        manifest_version=version,
        previous_manifest_hash=prev_hash,
        hmac_key_id=hmac_key_id,
        fingerprints={"file.txt": fp},
        keystore=_keystore(),
    )


def test_build_and_verify_manifest(tmp_path: Path):
    ks = _keystore()
    m = _build_test_manifest()
    verify_manifest(m, ks, expected_dataset_id="ds-test")


def test_edited_field_rejected(tmp_path: Path):
    ks = _keystore()
    m = _build_test_manifest()
    tampered = Manifest(
        schema_version=m.schema_version,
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
                chunking_algorithm=m.files["file.txt"].chunking_algorithm,
                min_size=m.files["file.txt"].min_size,
                avg_size=m.files["file.txt"].avg_size,
                max_size=m.files["file.txt"].max_size,
            )
        },
    )
    with pytest.raises(ManifestInvalid):
        verify_manifest(tampered, ks, expected_dataset_id="ds-test")


def test_truncated_manifest_rejected(tmp_path: Path):
    m = _build_test_manifest()
    data = m.to_dict()
    del data["hmac_tag"]
    with pytest.raises(ManifestInvalid):
        Manifest.from_dict(data)


def test_wrong_key_rejected(tmp_path: Path):
    ks = _keystore()
    m = _build_test_manifest(hmac_key_id="k1")
    # Tamper: claim a different key_id (k2) but keep the tag generated with k1.
    # verify_manifest will look up key "k2" (KEY_B64_WRONG) and fail to verify
    # the tag that was generated with KEY_B64 (key k1).
    m_wrong_key = Manifest(
        schema_version=m.schema_version,
        dataset_id=m.dataset_id,
        manifest_version=m.manifest_version,
        previous_manifest_hash=m.previous_manifest_hash,
        hmac_key_id="k2",
        hmac_tag=m.hmac_tag,
        files=m.files,
    )
    with pytest.raises(ManifestInvalid):
        verify_manifest(m_wrong_key, ks, expected_dataset_id="ds-test")


def test_unknown_key_id_rejected(tmp_path: Path):
    ks = _keystore()
    m = _build_test_manifest(hmac_key_id="k1")
    m_unknown = Manifest(
        schema_version=m.schema_version,
        dataset_id=m.dataset_id,
        manifest_version=m.manifest_version,
        previous_manifest_hash=m.previous_manifest_hash,
        hmac_key_id="k9",
        hmac_tag=m.hmac_tag,
        files=m.files,
    )
    with pytest.raises(ManifestUnknownKey):
        verify_manifest(m_unknown, ks, expected_dataset_id="ds-test")


def test_foreign_dataset_rejected(tmp_path: Path):
    ks = _keystore()
    m = _build_test_manifest(dataset_id="ds-test")
    with pytest.raises(ManifestForeignDataset):
        verify_manifest(m, ks, expected_dataset_id="ds-other")


def test_rollback_rejected(tmp_path: Path):
    ks = _keystore()
    m_old = _build_test_manifest(version=1)
    with pytest.raises(ManifestRollback):
        verify_manifest(
            m_old, ks, expected_dataset_id="ds-test", min_manifest_version=2
        )


def test_invalid_base64_key_rejected():
    with pytest.raises(ManifestInvalidKey):
        decode_key(NOT_B64)


def test_short_key_rejected():
    with pytest.raises(ManifestInvalidKey):
        decode_key(SHORT_KEY_B64)


def test_valid_key_accepted():
    key = decode_key(KEY_B64)
    assert len(key) >= 32


def test_write_manifest_never_overwrites(tmp_path: Path):
    m = _build_test_manifest(version=1)
    write_manifest(tmp_path, m)
    with pytest.raises(ManifestError, match="already exists"):
        write_manifest(tmp_path, m)


def test_sign_and_verify_pointer(tmp_path: Path):
    ks = _keystore()
    mh = manifest_hash(_build_test_manifest())
    pointer = sign_pointer("ds-test", 3, mh, KEY_B64, "k1")
    result = verify_pointer(pointer, ks, expected_dataset_id="ds-test")
    assert result["dataset_id"] == "ds-test"
    assert result["latest_manifest_version"] == 3
    assert result["latest_manifest_hash"] == mh


def test_pointer_foreign_dataset_rejected():
    ks = _keystore()
    mh = manifest_hash(_build_test_manifest())
    pointer = sign_pointer("ds-test", 3, mh, KEY_B64, "k1")
    with pytest.raises(ManifestForeignDataset):
        verify_pointer(pointer, ks, expected_dataset_id="ds-other")


def test_pointer_unknown_key_rejected():
    ks = _keystore()
    mh = manifest_hash(_build_test_manifest())
    pointer = sign_pointer("ds-test", 3, mh, KEY_B64, "k9")
    with pytest.raises(ManifestUnknownKey):
        verify_pointer(pointer, ks)


def test_pointer_tampered_rejected():
    ks = _keystore()
    pointer = sign_pointer("ds-test", 3, "abc123", KEY_B64, "k1")
    pointer["latest_manifest_hash"] = "tampered"
    with pytest.raises(ManifestInvalid):
        verify_pointer(pointer, ks)


def test_write_and_read_pointer(tmp_path: Path):
    ks = _keystore()
    mh = manifest_hash(_build_test_manifest())
    write_pointer(tmp_path, 3, "ds-test", mh, KEY_B64, "k1", ks)
    pointer = read_pointer(tmp_path, ks, expected_dataset_id="ds-test")
    assert pointer["dataset_id"] == "ds-test"
    assert pointer["latest_manifest_version"] == 3


def test_missing_pointer_raises(tmp_path: Path):
    with pytest.raises(ManifestMissingPointer):
        read_pointer(tmp_path, _keystore())


def test_manifest_hash_deterministic(tmp_path: Path):
    m1 = _build_test_manifest()
    m2 = _build_test_manifest()
    assert manifest_hash(m1) == manifest_hash(m2)


def test_manifest_hash_changes_on_tamper(tmp_path: Path):
    m1 = _build_test_manifest()
    m2 = Manifest(
        schema_version=m1.schema_version,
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
                chunking_algorithm=m1.files["file.txt"].chunking_algorithm,
                min_size=m1.files["file.txt"].min_size,
                avg_size=m1.files["file.txt"].avg_size,
                max_size=m1.files["file.txt"].max_size,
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
        replicas=[_replica(16)],
        chunking_algorithm="FASTCDC",
        chunking_version="1.7.0",
        fallback_reason=None,
        min_size=4096,
        avg_size=16384,
        max_size=65536,
    )
    fp = fingerprint_from_manifest_entry(entry)
    assert fp["path"] == "data.bin"
    assert fp["size"] == 16
    assert fp["sha256"] == "deadbeef"
    assert fp["chunks"] == [{"offset": 0, "length": 16, "sha256": "cafebabe"}]
    assert fp["chunking_algorithm"] == "FASTCDC"
    assert fp["chunking_version"] == "1.7.0"


def test_manifest_serialization_roundtrip(tmp_path: Path):
    m = _build_test_manifest()
    data = m.to_dict()
    restored = Manifest.from_dict(data)
    assert restored == m
    assert manifest_hash(restored) == manifest_hash(m)


def test_chain_verification(tmp_path: Path):
    ks = _keystore()
    m1 = _build_test_manifest(version=1, prev_hash=None)
    h1 = manifest_hash(m1)
    m2 = _build_test_manifest(version=2, prev_hash=h1)
    verify_chain([m1, m2], ks, "ds-test")


def test_chain_verification_broken(tmp_path: Path):
    ks = _keystore()
    m1 = _build_test_manifest(version=1, prev_hash=None)
    m2 = _build_test_manifest(version=2, prev_hash="0" * 64)
    with pytest.raises(ManifestChainError):
        verify_chain([m1, m2], ks, "ds-test")


def test_chain_verification_allows_skipped_versions():
    """Numbers used by interrupted runs are skipped, never reused (DR-01)."""
    m1 = _build_test_manifest(version=1)
    m3 = _build_test_manifest(version=3, prev_hash=manifest_hash(m1))
    verify_chain([m1, m3], _keystore(), "ds-test")


@pytest.mark.parametrize("version", [1, 2])
def test_chain_verification_rejects_non_increasing_versions(version: int):
    first = _build_test_manifest(version=2)
    second = _build_test_manifest(version=version, prev_hash=manifest_hash(first))
    with pytest.raises(ManifestChainError, match="must increase"):
        verify_chain([first, second], _keystore(), "ds-test")


def test_first_manifest_with_previous_hash_rejected(tmp_path: Path):
    ks = _keystore()
    m = _build_test_manifest(version=1, prev_hash="0" * 64)
    with pytest.raises(ManifestChainError):
        verify_manifest(
            m, ks, expected_dataset_id="ds-test", previous_manifest_hash=None
        )


def test_normalized_paths_reject_absolute(tmp_path: Path):
    from backupguard.manifest import _normalize_entry_path

    with pytest.raises(ManifestInvalid):
        _normalize_entry_path("/absolute/path.txt")

    with pytest.raises(ManifestInvalid):
        _normalize_entry_path("../escape.txt")

    # Windows drive paths rejected
    with pytest.raises(ManifestInvalid):
        _normalize_entry_path("C:/Users/file.txt")

    with pytest.raises(ManifestInvalid):
        _normalize_entry_path("C:\\Users\\file.txt")

    assert _normalize_entry_path("sub/dir/file.txt") == "sub/dir/file.txt"


def test_manifest_store_publish_and_read_v1_v2_v3(tmp_path: Path):
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")

    # Publish v1
    fp1 = _make_fingerprint("file.txt", 11, b"hello world")
    m1 = build_manifest(
        dataset_id="ds-test",
        manifest_version=1,
        previous_manifest_hash=None,
        
        hmac_key_id="k1",
        fingerprints={"file.txt": fp1},
        keystore=ks,
    )
    store.publish(m1, "k1", approved=True)

    # Publish v2
    fp2 = _make_fingerprint("file.txt", 12, b"hello world!")
    h1 = manifest_hash(m1)
    m2 = build_manifest(
        dataset_id="ds-test",
        manifest_version=2,
        previous_manifest_hash=h1,
        
        hmac_key_id="k1",
        fingerprints={"file.txt": fp2},
        keystore=ks,
    )
    store.publish(m2, "k1", approved=True)

    # Publish v3
    fp3 = _make_fingerprint("file.txt", 13, b"hello world!!")
    h2 = manifest_hash(m2)
    m3 = build_manifest(
        dataset_id="ds-test",
        manifest_version=3,
        previous_manifest_hash=h2,
        
        hmac_key_id="k1",
        fingerprints={"file.txt": fp3},
        keystore=ks,
    )
    store.publish(m3, "k1", approved=True)

    # Read all
    assert store.read_manifest(1).manifest_version == 1
    assert store.read_manifest(2).manifest_version == 2
    assert store.read_manifest(3).manifest_version == 3

    # Read latest via pointer
    latest = store.read_latest_manifest()
    assert latest.manifest_version == 3
    assert store.latest_approved_version() == 3


def test_manifest_store_rejects_duplicate_version(tmp_path: Path):
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")
    m = _build_test_manifest(version=1)
    store.publish(m, "k1", approved=True)
    with pytest.raises(ManifestError, match="already exists"):
        store.publish(m, "k1", approved=True)


def test_manifest_store_rejects_foreign_dataset(tmp_path: Path):
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")
    m = _build_test_manifest(dataset_id="ds-other", version=1)
    with pytest.raises(ManifestForeignDataset):
        store.publish(m, "k1", approved=True)


def test_manifest_store_approve_candidate(tmp_path: Path):
    """A manifest published unapproved can later be approved."""
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")

    m = _build_test_manifest(version=1)
    store.publish(m, "k1", approved=False)  # not approved

    # Pointer should not exist yet
    with pytest.raises(ManifestMissingPointer):
        store.read_pointer()

    # Approve it
    store.approve(1, "k1")
    latest = store.read_latest_manifest()
    assert latest.manifest_version == 1


def test_manifest_store_prevents_pointer_regression(tmp_path: Path):
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")

    m1 = _build_test_manifest(version=1)
    store.publish(m1, "k1", approved=True)

    # Publish v2 properly
    h1 = manifest_hash(m1)
    fp2 = _make_fingerprint("file.txt", 12, b"hello world!")
    m2 = build_manifest(
        dataset_id="ds-test",
        manifest_version=2,
        previous_manifest_hash=h1,
        
        hmac_key_id="k1",
        fingerprints={"file.txt": fp2},
        keystore=ks,
    )
    store.publish(m2, "k1", approved=True)

    # Try to approve v1 (regression - pointer is already at v2)
    with pytest.raises(ManifestRollback):
        store.approve(1, "k1")


def test_read_latest_manifest_verifies_pointer_hash(tmp_path: Path):
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")
    m = _build_test_manifest(version=1)
    store.publish(m, "k1", approved=True)

    # Tamper with the pointer's hash
    pointer_path = tmp_path / "latest.json"
    data = json.loads(pointer_path.read_text(encoding="utf-8"))
    data["latest_manifest_hash"] = "tamperedhash" * 8
    pointer_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    with pytest.raises(ManifestInvalid):
        store.read_latest_manifest()


def test_read_manifest_tampered_signature_rejected(tmp_path: Path):
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")
    m = _build_test_manifest(version=1)
    store.publish(m, "k1", approved=True)

    # Tamper with manifest content - HMAC signature should fail
    manifest_path = tmp_path / "v000001.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["files"]["file.txt"]["size"] = 99999
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    with pytest.raises(ManifestInvalid):
        store.read_manifest(1)


def test_read_manifest_version_mismatch_rejected(tmp_path: Path):
    """Manifest internal version must match filename version."""
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")

    # Build a manifest with version 2 but write it as v1.json
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    m = build_manifest(
        dataset_id="ds-test",
        manifest_version=2,
        previous_manifest_hash=None,
        
        hmac_key_id="k1",
        fingerprints={"file.txt": fp},
        keystore=ks,
    )
    # Write it as v1.json to create version mismatch
    manifest_path = tmp_path / "v000001.json"
    atomic_write_json(manifest_path, m.to_dict())

    with pytest.raises(ManifestChainError):
        store.read_manifest(1)


def test_json_duplicate_keys_rejected(tmp_path: Path):
    from backupguard.manifest import _loads_strict

    with pytest.raises(ManifestInvalid):
        _loads_strict('{"a": 1, "a": 2}')


def test_chunk_coverage_validation(tmp_path: Path):
    from backupguard.manifest import _validate_chunk_coverage

    # Valid coverage
    _validate_chunk_coverage(100, [
        {"offset": 0, "length": 50, "sha256": "a" * 64},
        {"offset": 50, "length": 50, "sha256": "b" * 64},
    ], 100)

    # Empty file with no chunks
    _validate_chunk_coverage(0, [], 100)

    # Gap
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(100, [
            {"offset": 0, "length": 50, "sha256": "a" * 64},
            {"offset": 60, "length": 40, "sha256": "b" * 64},
        ], 100)

    # Overlap
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(100, [
            {"offset": 0, "length": 60, "sha256": "a" * 64},
            {"offset": 50, "length": 50, "sha256": "b" * 64},
        ], 100)

    # Exceeds max_size
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(100, [
            {"offset": 0, "length": 60, "sha256": "a" * 64},
            {"offset": 60, "length": 40, "sha256": "b" * 64},
        ], 50)

    # Exceeds file size
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(100, [
            {"offset": 0, "length": 150, "sha256": "a" * 64},
        ], 100)

    # Zero length
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(100, [
            {"offset": 0, "length": 0, "sha256": "a" * 64},
        ], 100)

    # Incomplete
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(100, [
            {"offset": 0, "length": 50, "sha256": "a" * 64},
        ], 100)

    # Empty file with chunks
    with pytest.raises(ManifestInvalid):
        _validate_chunk_coverage(0, [
            {"offset": 0, "length": 10, "sha256": "a" * 64},
        ], 100)


def test_fingerprint_dict_key_used_as_identifier(tmp_path: Path):
    """The dataset-relative dictionary key, not fp.path, is the manifest identifier."""
    ks = _keystore()
    # fp.path is an absolute local path, but the dict key is relative
    fp = _make_fingerprint("C:/Users/Absolute/file.txt", 11, b"hello world")
    m = build_manifest(
        dataset_id="ds-test",
        manifest_version=1,
        previous_manifest_hash=None,
        
        hmac_key_id="k1",
        fingerprints={"relative/file.txt": fp},  # dict key is the identifier
        keystore=ks,
    )
    assert "relative/file.txt" in m.files
    assert m.files["relative/file.txt"].path == "relative/file.txt"


# ------------------------------------------------------------------
# Regression tests for fourth code review
# ------------------------------------------------------------------


def test_strict_schema_rejects_string_version(tmp_path: Path):
    """schema_version as a string must be rejected, not coerced."""
    m = _build_test_manifest()
    data = m.to_dict()
    data["schema_version"] = "1"  # string instead of int
    with pytest.raises(ManifestInvalid):
        Manifest.from_dict(data)


def test_strict_schema_rejects_float_version(tmp_path: Path):
    """schema_version as a float must be rejected."""
    m = _build_test_manifest()
    data = m.to_dict()
    data["schema_version"] = 1.5
    with pytest.raises(ManifestInvalid):
        Manifest.from_dict(data)


def test_strict_schema_rejects_bool_version(tmp_path: Path):
    """manifest_version as a boolean must be rejected."""
    m = _build_test_manifest()
    data = m.to_dict()
    data["manifest_version"] = True
    with pytest.raises(ManifestInvalid):
        Manifest.from_dict(data)


def test_strict_schema_rejects_negative_size(tmp_path: Path):
    """Negative file size must be rejected."""
    m = _build_test_manifest()
    data = m.to_dict()
    data["files"]["file.txt"]["size"] = -1
    with pytest.raises(ManifestInvalid):
        Manifest.from_dict(data)


def test_duplicate_normalized_paths_rejected(tmp_path: Path):
    """Duplicate normalized paths during deserialization must be rejected."""
    m = _build_test_manifest()
    data = m.to_dict()
    # Add a second entry with a path that normalizes to the same identifier
    data["files"]["./file.txt"] = dict(data["files"]["file.txt"])
    with pytest.raises(ManifestInvalid, match="Duplicate normalized path"):
        Manifest.from_dict(data)


def test_manifest_key_path_mismatch_rejected(tmp_path: Path):
    """Dictionary key must match entry's normalized path."""
    m = _build_test_manifest()
    data = m.to_dict()
    # Rename the key but keep the entry path unchanged
    entry_data = data["files"].pop("file.txt")
    data["files"]["other.txt"] = entry_data
    with pytest.raises(ManifestInvalid, match="does not match entry path"):
        Manifest.from_dict(data)


def test_historical_manifest_chunk_coverage_validated(tmp_path: Path):
    """verify_chain() validates chunk coverage for every historical manifest."""
    ks = _keystore()
    # Build v1 with bad chunk coverage
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    # Chunk claims length 999 but file is only 11 bytes - bad coverage
    bad_chunks = [{"offset": 0, "length": 999, "sha256": "a" * 64}]
    m1 = Manifest(
        schema_version=1,
        dataset_id="ds-test",
        manifest_version=1,
        previous_manifest_hash=None,
        hmac_key_id="k1",
        hmac_tag="placeholder",
        files={
            "file.txt": ManifestEntry(
                path="file.txt",
                size=11,
                mtime_ns=1000,
                sha256=fp.sha256,
                chunks=bad_chunks,
                replicas=[],
                chunking_algorithm="FASTCDC",
                chunking_version="1.7.0",
                fallback_reason=None,
                min_size=4096,
                avg_size=16384,
                max_size=65536,
            )
        },
    )
    # Sign it properly
    key_b64 = ks.get_key("k1")
    import backupguard.manifest as manifest_module
    _, tag = manifest_module._sign_payload(
        {
            "schema_version": 1,
            "dataset_id": "ds-test",
            "manifest_version": 1,
            "previous_manifest_hash": None,
            "hmac_key_id": "k1",
            "files": {"file.txt": m1.files["file.txt"].to_dict()},
        },
        key_b64,
        "k1",
    )
    m1 = Manifest(
        schema_version=1,
        dataset_id="ds-test",
        manifest_version=1,
        previous_manifest_hash=None,
        hmac_key_id="k1",
        hmac_tag=tag,
        files=m1.files,
    )

    h1 = manifest_hash(m1)
    fp2 = _make_fingerprint("file.txt", 12, b"hello world!")
    m2 = build_manifest(
        dataset_id="ds-test",
        manifest_version=2,
        previous_manifest_hash=h1,
        hmac_key_id="k1",
        fingerprints={"file.txt": fp2},
        keystore=ks,
    )

    # verify_chain should reject because v1 has bad chunk coverage
    with pytest.raises(ManifestInvalid):
        verify_chain([m1, m2], ks, "ds-test")


def test_pointer_manifest_chain_verified_before_publish(tmp_path: Path):
    """publish() verifies the pointer's referenced manifest chain before advancing."""
    ks = _keystore()
    store = ManifestStore(tmp_path, ks, "ds-test")

    # Publish v1 and approve it
    m1 = _build_test_manifest(version=1)
    store.publish(m1, "k1", approved=True)

    # Tamper with the pointer to reference a non-existent manifest
    pointer_path = tmp_path / "latest.json"
    data = json.loads(pointer_path.read_text(encoding="utf-8"))
    data["latest_manifest_version"] = 99
    data["latest_manifest_hash"] = "fakehash" * 8
    # Re-sign the tampered pointer
    key_b64 = ks.get_key("k1")
    _, tag = manifest_module._sign_payload(
        {
            "schema_version": 1,
            "dataset_id": "ds-test",
            "latest_manifest_version": 99,
            "latest_manifest_hash": "fakehash" * 8,
            "hmac_key_id": "k1",
        },
        key_b64,
        "k1",
    )
    data["hmac_key_id"] = "k1"
    data["hmac_tag"] = tag
    pointer_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    # Try to publish v2 - should fail because pointer references invalid manifest
    fp2 = _make_fingerprint("file.txt", 12, b"hello world!")
    h1 = manifest_hash(m1)
    m2 = build_manifest(
        dataset_id="ds-test",
        manifest_version=2,
        previous_manifest_hash=h1,
        hmac_key_id="k1",
        fingerprints={"file.txt": fp2},
        keystore=ks,
    )
    with pytest.raises((ManifestChainError, ManifestInvalid)):
        store.publish(m2, "k1", approved=True)


# ------------------------------------------------------------------
# Damaged files must be rejected as ManifestError, never crash
# ------------------------------------------------------------------


def _published(tmp_path: Path, count: int = 1) -> ManifestStore:
    store = ManifestStore(tmp_path / "new" / "manifests", _keystore(), "ds-test")
    prev = None
    for version in range(1, count + 1):
        m = _build_test_manifest(version=version, prev_hash=prev)
        store.publish(m, "k1", approved=True)
        prev = manifest_hash(m)
    return store


def _entry(data: dict) -> dict:
    return data["files"]["file.txt"]


MANIFEST_DAMAGE = {
    "extra top-level field": lambda d: d.update(note="x"),
    "extra entry field": lambda d: _entry(d).update(note="x"),
    "missing optional field": lambda d: _entry(d).pop("chunks"),
    "non-canonical path": lambda d: d.update(files={"./file.txt": _entry(d)}),
    "files not an object": lambda d: d.update(files=[]),
    "entry not an object": lambda d: d["files"].update({"file.txt": None}),
    "tag not a string": lambda d: d.update(hmac_tag=5),
    "tag not ASCII": lambda d: d.update(hmac_tag="\u00e9"),
    "key id not a string": lambda d: d.update(hmac_key_id=[]),
    "previous hash not a string": lambda d: d.update(previous_manifest_hash=5),
    "replicas not a list": lambda d: _entry(d).update(replicas=5),
    "replica not an object": lambda d: _entry(d).update(replicas=["local"]),
    "fallback reason not a string": lambda d: _entry(d).update(fallback_reason=5),
    "uppercase digest": lambda d: _entry(d).update(sha256=_entry(d)["sha256"].upper()),
}


@pytest.mark.parametrize("name", MANIFEST_DAMAGE)
def test_edited_manifest_file_rejected(tmp_path: Path, name: str):
    store = _published(tmp_path)
    path = store.manifest_dir / "v000001.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    MANIFEST_DAMAGE[name](data)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ManifestInvalid) as info:
        store.read_manifest(1)
    assert info.value.status == MANIFEST_INVALID


@pytest.mark.parametrize(
    "content", [b"", b"{", b"5", b"null", b"[]", b"\xff\xfe\x00", b"[" * 100_000]
)
@pytest.mark.parametrize("name", ["v000001.json", "latest.json"])
def test_unparseable_file_rejected(tmp_path: Path, name: str, content: bytes):
    store = _published(tmp_path)
    (store.manifest_dir / name).write_bytes(content)
    with pytest.raises(ManifestInvalid):
        store.read_latest_manifest()


def test_truncated_file_rejected(tmp_path: Path):
    store = _published(tmp_path)
    path = store.manifest_dir / "v000001.json"
    path.write_bytes(path.read_bytes()[:-20])
    with pytest.raises(ManifestInvalid):
        store.read_manifest(1)


@pytest.mark.parametrize(
    "change",
    [{"note": "x"}, {"hmac_tag": 5}, {"hmac_tag": "\u00e9"}, {"hmac_key_id": []}, {"dataset_id": 5}],
)
def test_edited_pointer_rejected(tmp_path: Path, change: dict):
    store = _published(tmp_path)
    path = store.manifest_dir / "latest.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | change), encoding="utf-8")
    with pytest.raises(ManifestInvalid):
        store.read_pointer()


def test_deleted_history_is_a_chain_error(tmp_path: Path):
    store = _published(tmp_path, count=3)
    fourth = _build_test_manifest(version=4, prev_hash=manifest_hash(store.read_manifest(3)))
    (store.manifest_dir / "v000001.json").unlink()
    for operation in (
        store.read_latest_manifest,
        lambda: store.publish(fourth, "k1"),
        lambda: store.approve(3, "k1"),
    ):
        with pytest.raises(ManifestChainError):
            operation()


def test_manifest_file_names_follow_dr02(tmp_path: Path):
    store = _published(tmp_path, count=2)
    names = {p.name for p in store.manifest_dir.glob("*.json")}
    assert names == {"v000001.json", "v000002.json", "latest.json"}


@pytest.mark.parametrize(
    "dataset_id, version",
    [("../x", 1), ("Upper", 1), ("", 1), ("a" * 64, 1), ("ds\n", 1),
     ("ds-test", 0), ("ds-test", True), ("ds-test", "1")],
)
def test_invalid_manifest_is_never_built(dataset_id, version):
    with pytest.raises(ManifestInvalid):
        _build_test_manifest(dataset_id=dataset_id, version=version)


def test_file_older_than_1970_can_be_published(tmp_path: Path):
    fp = _make_fingerprint("old.txt", 5, b"hello", mtime_ns=-5)
    m = build_manifest("ds-test", 1, None, "k1", {"old.txt": fp}, _keystore())
    store = ManifestStore(tmp_path, _keystore(), "ds-test")
    store.publish(m, "k1", approved=True)
    assert store.read_latest_manifest().files["old.txt"].mtime_ns == -5


def test_replicas_match_normalized_paths():
    fp = _make_fingerprint("b.txt", 5, b"hello")
    m = build_manifest(
        "ds-test", 1, None, "k1", {"a\\b.txt": fp}, _keystore(), {"a/b.txt": [_replica(5)]}
    )
    assert m.files["a/b.txt"].replicas == [_replica(5)]
    with pytest.raises(ManifestInvalid, match="unknown files"):
        build_manifest("ds-test", 1, None, "k1", {"b": fp}, _keystore(), {"c": [_replica(5)]})


def test_write_pointer_rejects_key_not_matching_its_id(tmp_path: Path):
    with pytest.raises(ManifestInvalidKey):
        write_pointer(tmp_path, 1, "ds-test", "a" * 64, KEY_B64_WRONG, "k1", _keystore())
    assert not (tmp_path / "latest.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_publish_waits_for_a_reader_of_the_pointer(tmp_path: Path):
    """An open reader must not leave a manifest saved but not approved."""
    store = _published(tmp_path)
    second = _build_test_manifest(version=2, prev_hash=manifest_hash(store.read_manifest(1)))

    reader = open(store.manifest_dir / "latest.json", "rb")
    timer = threading.Timer(0.1, reader.close)
    timer.start()
    try:
        store.publish(second, "k1", approved=True)
    finally:
        timer.join()
    assert store.latest_approved_version() == 2


# ------------------------------------------------------------------
# Skipped version numbers, replica records and publication checks
# ------------------------------------------------------------------


def test_publish_after_interrupted_versions(tmp_path: Path):
    """AC-20: the backup after an interrupted run uses a higher version."""
    store = ManifestStore(tmp_path, _keystore(), "ds-test")
    m2 = _build_test_manifest(version=2)  # v1 was interrupted
    store.publish(m2, "k1", approved=True)
    m5 = _build_test_manifest(version=5, prev_hash=manifest_hash(m2))
    store.publish(m5, "k1", approved=True)
    assert store.read_latest_manifest() == m5
    assert store.read_manifest(2) == m2
    with pytest.raises(ManifestError, match="not found"):
        store.read_manifest(3)


def test_publish_cannot_fill_a_gap(tmp_path: Path):
    store = _published(tmp_path)
    h1 = manifest_hash(store.read_manifest(1))
    m3 = _build_test_manifest(version=3, prev_hash=h1)
    store.publish(m3, "k1")
    with pytest.raises(ManifestChainError, match="below the newest"):
        store.publish(_build_test_manifest(version=2, prev_hash=h1), "k1")
    assert store.read_manifest(3) == m3


def test_deleted_middle_manifest_is_not_mistaken_for_a_gap(tmp_path: Path):
    store = _published(tmp_path, count=3)
    (store.manifest_dir / "v000002.json").unlink()
    with pytest.raises(ManifestChainError, match="mismatch"):
        store.read_latest_manifest()


def test_replica_details_survive_publication(tmp_path: Path):
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    replicas = [_replica(11), _replica(11, store="s3-main", version_id="abc.123")]
    m = build_manifest(
        "ds-test", 1, None, "k1", {"file.txt": fp}, _keystore(), {"file.txt": replicas}
    )
    store = ManifestStore(tmp_path, _keystore(), "ds-test")
    store.publish(m, "k1", approved=True)
    assert store.read_latest_manifest().files["file.txt"].replicas == replicas


@pytest.mark.parametrize(
    "replicas",
    [
        ["local"],
        [{"store": "local"}],
        [_replica(11, note="x")],
        [_replica(11, store="")],
        [_replica(11, version_id=1000)],
        [_replica(11, key="../file.txt")],
        [_replica(11, key="a//b")],
        [_replica("11")],
        [_replica(10)],
        [_replica(11), _replica(11)],
    ],
)
def test_invalid_replicas_rejected(replicas: list):
    fp = _make_fingerprint("file.txt", 11, b"hello world")
    with pytest.raises(ManifestInvalid, match="replica|Path traversal|Invalid file size"):
        build_manifest(
            "ds-test", 1, None, "k1", {"file.txt": fp}, _keystore(), {"file.txt": replicas}
        )


def test_signed_pointer_with_wrong_manifest_hash_rejected(tmp_path: Path):
    """The hash comparison itself must fail: the pointer's signature is valid."""
    store = _published(tmp_path)
    write_pointer(store.manifest_dir, 1, "ds-test", "0" * 64, KEY_B64, "k1", _keystore())
    with pytest.raises(ManifestInvalid, match="hash mismatch"):
        store.read_latest_manifest()


def test_publish_rejects_bad_chunk_coverage(tmp_path: Path):
    """A correctly signed manifest with a coverage gap is never written."""
    fp = _make_fingerprint("file.txt", 12, b"hello world")  # chunk covers 11 of 12
    m = build_manifest("ds-test", 1, None, "k1", {"file.txt": fp}, _keystore())
    store = ManifestStore(tmp_path, _keystore(), "ds-test")
    with pytest.raises(ManifestInvalid, match="Incomplete chunk coverage"):
        store.publish(m, "k1", approved=True)
    assert not (tmp_path / "v000001.json").exists()


def test_key_id_cannot_be_given_a_different_key():
    ks = _keystore()
    ks.add_key("k1", KEY_B64)  # the same key again is harmless
    with pytest.raises(ManifestInvalidKey, match="different key"):
        ks.add_key("k1", KEY_B64_WRONG)
    assert ks.get_key("k1") == KEY_B64


def test_manifest_folder_longer_than_260_characters(tmp_path: Path):
    store = ManifestStore(tmp_path.joinpath(*["d" * 60] * 5), _keystore(), "ds-test")
    m = _build_test_manifest()
    store.publish(m, "k1", approved=True)
    assert store.read_latest_manifest() == m
