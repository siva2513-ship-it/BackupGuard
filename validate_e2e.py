"""End-to-end validation of BackupGuard FR-02 + FR-03 with raw data.

Creates real files, fingerprints them, builds signed manifests,
verifies integrity, and tests silent-corruption detection.
"""

from __future__ import annotations

import base64
import hashlib
import os
import random
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from backupguard.hashing import (
    NOT_APPLICABLE,
    fingerprint_file,
)
from backupguard.manifest import (
    KeyStore,
    ManifestInvalid,
    ManifestStore,
    build_manifest,
    manifest_hash,
    verify_manifest,
)


def make_test_files(root: Path) -> dict[str, bytes]:
    """Create test files of various sizes and return their expected content."""
    files = {}

    # Empty file
    files["empty.txt"] = b""

    # One byte
    files["one_byte.txt"] = b"x"

    # Small text file
    files["hello.txt"] = b"hello world\n"

    # Medium file (one chunk at the default sizes)
    files["medium.bin"] = bytes(range(256)) * 40  # ~10 KB

    # Larger than the 4 MiB maximum chunk size, so it always has several chunks
    files["large.bin"] = random.Random(42).randbytes(10 * 1024 * 1024)

    # Binary file with all byte values
    files["binary.bin"] = bytes(range(256)) * 100  # 25.6 KB

    # Write all files
    for name, content in files.items():
        (root / name).write_bytes(content)

    return files


def fingerprint_all(files_dir: Path, file_map: dict[str, bytes]) -> dict:
    """Fingerprint every file and return a dict keyed by relative path."""
    fingerprints = {}
    for name, content in file_map.items():
        fp = fingerprint_file(files_dir / name)
        # Verify the fingerprint matches expected content
        assert fp.size == len(content), f"{name}: size mismatch"
        assert fp.sha256 == hashlib.sha256(content).hexdigest(), f"{name}: hash mismatch"
        assert fp.mtime_ns > 0, f"{name}: missing mtime"
        if fp.size > 0:
            assert fp.chunks, f"{name}: no chunks for non-empty file"
        # Validate chunk coverage
        total = sum(c.length for c in fp.chunks)
        assert total == fp.size, f"{name}: chunks don't cover file ({total} != {fp.size})"
        fingerprints[name] = fp
        print(f"  Fingerprinted: {name} ({fp.size} bytes, {len(fp.chunks)} chunks, algo={fp.chunking_algorithm})")
    return fingerprints


def main() -> None:
    print("=" * 60)
    print("BackupGuard End-to-End Validation (FR-02 + FR-03)")
    print("=" * 60)

    tmp = Path(tempfile.mkdtemp(prefix="bg-validate-"))
    try:
        source = tmp / "source"
        source.mkdir()
        store_dir = tmp / "store"
        store_dir.mkdir()
        manifest_dir = tmp / "manifests"
        manifest_dir.mkdir()

        # 1. Create test files
        print("\n1. Creating test files...")
        file_map = make_test_files(source)
        print(f"   Created {len(file_map)} files")

        # 2. Fingerprint all files
        print("\n2. Fingerprinting files (FR-02)...")
        fingerprints = fingerprint_all(source, file_map)

        # Verify empty file handling
        empty_fp = fingerprints["empty.txt"]
        assert empty_fp.size == 0
        assert empty_fp.chunks == []
        assert empty_fp.chunking_algorithm == NOT_APPLICABLE
        print(f"   Empty file correctly classified as NOT_APPLICABLE")

        # Verify algorithm recording
        algo_set = {fp.chunking_algorithm for fp in fingerprints.values()}
        print(f"   Algorithms used: {algo_set}")

        # 3. Setup keystore and build manifest
        print("\n3. Building signed manifest (FR-03)...")
        ks = KeyStore()
        key_b64 = base64.b64encode(b"a" * 32).decode()
        ks.add_key("k1", key_b64)

        manifest = build_manifest(
            dataset_id="ds-validation",
            manifest_version=1,
            previous_manifest_hash=None,
            hmac_key_id="k1",
            fingerprints=fingerprints,
            keystore=ks,
            replicas={
                name: [{
                    "store": "local",
                    "key": f"backups/ds-validation/data/v000001/{name}",
                    "version_id": str(fp.mtime_ns),
                    "size": fp.size,
                }]
                for name, fp in fingerprints.items()
            },
        )
        print(f"   Manifest v{manifest.manifest_version} built")
        print(f"   Algorithm: {manifest.files['hello.txt'].chunking_algorithm}")
        print(f"   Files in manifest: {len(manifest.files)}")

        # 4. Verify manifest signature
        print("\n4. Verifying manifest signature...")
        verify_manifest(manifest, ks, expected_dataset_id="ds-validation")
        print("   Signature verified OK")

        # 5. Test tamper detection
        print("\n5. Testing tamper detection...")
        entry = manifest.files["hello.txt"]
        tampered = replace(
            manifest,
            files={**manifest.files, "hello.txt": replace(entry, mtime_ns=entry.mtime_ns + 1)},
        )
        try:
            verify_manifest(tampered, ks, expected_dataset_id="ds-validation")
        except ManifestInvalid as e:
            print(f"   Tamper correctly detected: {e}")
        else:
            raise AssertionError("tampered manifest was accepted")

        # 6. Test version chain (v1 -> v3, as after an interrupted v2)
        print("\n6. Testing version chain...")
        fp_v3 = fingerprint_all(source, file_map)  # same files, new manifest
        manifest_v3 = build_manifest(
            dataset_id="ds-validation",
            manifest_version=3,
            previous_manifest_hash=manifest_hash(manifest),
            hmac_key_id="k1",
            fingerprints=fp_v3,
            keystore=ks,
        )
        verify_manifest(
            manifest_v3,
            ks,
            expected_dataset_id="ds-validation",
            previous_manifest_hash=manifest_hash(manifest),
        )
        print(f"   Chain v1 -> v3 verified OK")

        # 7. Test store publication
        print("\n7. Testing ManifestStore publication...")
        store = ManifestStore(store_dir, ks, "ds-validation")
        store.publish(manifest, "k1", approved=True)
        store.publish(manifest_v3, "k1", approved=True)

        # Read back
        latest = store.read_latest_manifest()
        assert latest.manifest_version == 3
        print(f"   Published and read back v{latest.manifest_version}")

        # Pointer hash verification
        pointer = store.read_pointer()
        assert manifest_hash(latest) == pointer["latest_manifest_hash"]
        print("   Pointer-to-manifest hash verified OK")

        # 8. Test chunk coverage on large file
        print("\n8. Testing chunk coverage validation...")
        large_fp = fingerprints["large.bin"]
        assert len(large_fp.chunks) > 1, "large.bin must have several chunks"
        total = sum(c.length for c in large_fp.chunks)
        assert total == large_fp.size
        offsets = [c.offset for c in large_fp.chunks]
        assert offsets[0] == 0
        assert offsets[-1] + large_fp.chunks[-1].length == large_fp.size
        print(f"   Large file ({large_fp.size} bytes): {len(large_fp.chunks)} chunks, coverage OK")

        # 9. Test reproducibility
        print("\n9. Testing reproducibility...")
        fp_a = fingerprint_file(source / "medium.bin")
        fp_b = fingerprint_file(source / "medium.bin")
        assert fp_a == fp_b
        print("   Same file produces identical fingerprints")

        # 10. Test silent corruption detection
        print("\n10. Testing silent corruption detection...")
        corrupt_file = source / "large.bin"
        recorded = latest.files["large.bin"]
        damaged = len(recorded.chunks) - 1  # not the first chunk
        # Flip one byte and put the old time back, as silent corruption would
        with open(corrupt_file, "r+b") as fh:
            fh.seek(recorded.chunks[damaged]["offset"] + 100)
            byte = fh.read(1)[0]
            fh.seek(-1, os.SEEK_CUR)
            fh.write(bytes([byte ^ 0xFF]))
        os.utime(corrupt_file, ns=(recorded.mtime_ns, recorded.mtime_ns))
        st = corrupt_file.stat()
        assert (st.st_size, st.st_mtime_ns) == (recorded.size, recorded.mtime_ns)

        # Check the stored chunk ranges, as L3 will
        content = corrupt_file.read_bytes()
        assert hashlib.sha256(content).hexdigest() != recorded.sha256
        bad = [
            i for i, c in enumerate(recorded.chunks)
            if hashlib.sha256(content[c["offset"]:c["offset"] + c["length"]]).hexdigest() != c["sha256"]
        ]
        assert bad == [damaged], f"expected chunk {damaged}, found {bad}"
        print(f"   Size and time unchanged; damage found in chunk {damaged} only")

        print("\n" + "=" * 60)
        print("ALL VALIDATIONS PASSED")
        print("=" * 60)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
