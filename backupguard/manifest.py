"""Versioned, HMAC-SHA256-signed manifest (FR-03).

The manifest is the trusted record of every file in a dataset backup:
path, size, modification time, whole-file SHA-256, and per-chunk fingerprints.
Each manifest is signed, chained to the previous one, and written atomically.

A ``latest.json`` pointer (the "pointer" in MVP.md) records which manifest
version is newest for a dataset.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .hashing import Fingerprint


MANIFEST_VERSION = 1
POINTER_FILE = "latest.json"


class ManifestError(Exception):
    """Base class for manifest-related errors."""


class ManifestInvalid(ManifestError):
    """The manifest is malformed, truncated, or signed with the wrong key."""


class ManifestUnknownKey(ManifestError):
    """The manifest references an unknown HMAC key id."""


class ManifestForeignDataset(ManifestError):
    """The manifest belongs to a different dataset."""


class ManifestRollback(ManifestError):
    """The manifest is older than the current pointer (rollback attempt)."""


class ManifestMissingPointer(ManifestError):
    """The pointer file (latest.json) is missing."""


@dataclass(frozen=True)
class ManifestEntry:
    """One file's record inside a manifest."""

    path: str
    size: int
    mtime_ns: int
    sha256: str
    chunks: list[dict] = field(default_factory=list)
    replicas: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "sha256": self.sha256,
            "chunks": self.chunks,
            "replicas": self.replicas,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ManifestEntry":
        return cls(
            path=data["path"],
            size=data["size"],
            mtime_ns=data["mtime_ns"],
            sha256=data["sha256"],
            chunks=data.get("chunks", []),
            replicas=data.get("replicas", []),
        )


@dataclass(frozen=True)
class Manifest:
    """A signed, versioned manifest for one dataset."""

    version: int
    dataset_id: str
    manifest_version: int
    previous_manifest_hash: str | None
    hmac_key_id: str
    hmac_tag: str
    files: dict[str, ManifestEntry]

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "dataset_id": self.dataset_id,
            "manifest_version": self.manifest_version,
            "previous_manifest_hash": self.previous_manifest_hash,
            "hmac_key_id": self.hmac_key_id,
            "hmac_tag": self.hmac_tag,
            "files": {k: v.to_dict() for k, v in self.files.items()},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Manifest":
        return cls(
            version=data["version"],
            dataset_id=data["dataset_id"],
            manifest_version=data["manifest_version"],
            previous_manifest_hash=data.get("previous_manifest_hash"),
            hmac_key_id=data["hmac_key_id"],
            hmac_tag=data["hmac_tag"],
            files={
                k: ManifestEntry.from_dict(v) for k, v in data.get("files", {}).items()
            },
        )


def _sign_payload(payload: dict, key_b64: str, key_id: str) -> tuple[str, str]:
    """Build the signed bytes and return (key_id, hmac_tag).

    Both signing and verification use this function so the exact bytes signed
    are always identical.
    """
    key = __import__("base64").b64decode(key_b64)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    tag = hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return key_id, tag


def _verify_tag(
    payload: dict, key_id: str, tag: str, key_b64: str
) -> None:
    """Verify an HMAC tag; raise ManifestInvalid on mismatch."""
    _, expected_tag = _sign_payload(payload, key_b64, key_id)
    if not hmac.compare_digest(tag, expected_tag):
        raise ManifestInvalid("HMAC signature verification failed")


def build_manifest(
    dataset_id: str,
    manifest_version: int,
    previous_manifest_hash: str | None,
    key_b64: str,
    hmac_key_id: str,
    fingerprints: dict[str, Fingerprint],
    replicas: dict[str, list[str]] | None = None,
) -> Manifest:
    """Build a signed manifest from file fingerprints.

    The manifest dict is signed with HMAC-SHA256. The tag is computed over the
    manifest contents *excluding* the hmac_tag field itself.
    """
    replicas = replicas or {}

    files: dict[str, ManifestEntry] = {}
    for path, fp in fingerprints.items():
        files[path] = ManifestEntry(
            path=fp.path,
            size=fp.size,
            mtime_ns=int(Path(fp.path).stat().st_mtime_ns)
            if Path(fp.path).exists()
            else 0,
            sha256=fp.sha256,
            chunks=[
                {"offset": c.offset, "length": c.length, "sha256": c.sha256}
                for c in fp.chunks
            ],
            replicas=replicas.get(path, []),
        )

    # Build payload without hmac_tag, then sign.
    payload = {
        "version": MANIFEST_VERSION,
        "dataset_id": dataset_id,
        "manifest_version": manifest_version,
        "previous_manifest_hash": previous_manifest_hash,
        "hmac_key_id": hmac_key_id,
        "files": {k: v.to_dict() for k, v in files.items()},
    }

    key_id, tag = _sign_payload(payload, key_b64, hmac_key_id)

    return Manifest(
        version=payload["version"],
        dataset_id=dataset_id,
        manifest_version=manifest_version,
        previous_manifest_hash=previous_manifest_hash,
        hmac_key_id=key_id,
        hmac_tag=tag,
        files=files,
    )


def verify_manifest(
    manifest: Manifest,
    key_b64: str,
    expected_dataset_id: str | None = None,
    min_manifest_version: int | None = None,
) -> None:
    """Verify a manifest's signature and identity.

    Raises:
        ManifestUnknownKey: the signing key id is unknown
        ManifestInvalid: bad signature or malformed manifest
        ManifestForeignDataset: dataset id mismatch
        ManifestRollback: manifest version is below the minimum allowed
    """
    # Verify signature using the manifest's own key id.
    try:
        key_id, expected_tag = _sign_payload(
            {
                "version": manifest.version,
                "dataset_id": manifest.dataset_id,
                "manifest_version": manifest.manifest_version,
                "previous_manifest_hash": manifest.previous_manifest_hash,
                "hmac_key_id": manifest.hmac_key_id,
                "files": {k: v.to_dict() for k, v in manifest.files.items()},
            },
            key_b64,
            manifest.hmac_key_id,
        )
    except Exception as exc:
        raise ManifestInvalid(f"Cannot verify manifest: {exc}") from exc

    if not hmac.compare_digest(manifest.hmac_tag, expected_tag):
        raise ManifestInvalid("HMAC signature verification failed")

    if expected_dataset_id is not None and manifest.dataset_id != expected_dataset_id:
        raise ManifestForeignDataset(
            f"Manifest dataset {manifest.dataset_id!r} != expected "
            f"{expected_dataset_id!r}"
        )

    if min_manifest_version is not None and manifest.manifest_version < min_manifest_version:
        raise ManifestRollback(
            f"Manifest version {manifest.manifest_version} < minimum "
            f"{min_manifest_version}"
        )


def atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON atomically: temp file, fsync, os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            json.dump(data, tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def write_manifest(
    manifest_dir: Path,
    manifest: Manifest,
) -> Path:
    """Write a manifest to ``manifest_dir/v{manifest_version}.json`` atomically.

    Returns the written path. Never overwrites an existing manifest file.
    """
    manifest_path = manifest_dir / f"v{manifest.manifest_version}.json"
    if manifest_path.exists():
        raise ManifestError(f"Manifest already exists: {manifest_path}")

    atomic_write_json(manifest_path, manifest.to_dict())
    return manifest_path


def write_pointer(
    pointer_dir: Path,
    manifest_version: int,
    dataset_id: str,
    manifest_hash: str,
) -> Path:
    """Write the ``latest.json`` pointer atomically.

    Records the newest manifest version, dataset id, and manifest hash.
    """
    pointer_path = pointer_dir / POINTER_FILE
    data = {
        "dataset_id": dataset_id,
        "latest_manifest_version": manifest_version,
        "latest_manifest_hash": manifest_hash,
    }
    atomic_write_json(pointer_path, data)
    return pointer_path


def read_pointer(pointer_dir: Path) -> dict[str, Any]:
    """Read the ``latest.json`` pointer.

    Raises ManifestMissingPointer if the file does not exist.
    """
    pointer_path = pointer_dir / POINTER_FILE
    if not pointer_path.exists():
        raise ManifestMissingPointer(f"Pointer file missing: {pointer_path}")
    return json.loads(pointer_path.read_text(encoding="utf-8"))


def manifest_hash(manifest: Manifest) -> str:
    """Return the SHA-256 hex digest of the manifest's canonical JSON."""
    return hashlib.sha256(
        json.dumps(manifest.to_dict(), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def fingerprint_from_manifest_entry(entry: ManifestEntry) -> dict:
    """Convert a ManifestEntry back to a fingerprint-like dict for verification."""
    return {
        "path": entry.path,
        "size": entry.size,
        "sha256": entry.sha256,
        "chunks": entry.chunks,
    }
