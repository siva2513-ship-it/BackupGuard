"""Versioned, HMAC-SHA256-signed manifest (FR-03).

The manifest is the trusted record of every file in a dataset backup:
path, size, modification time, whole-file SHA-256, and per-chunk fingerprints
(complete with FR-02 chunking metadata for reproducibility).

Each manifest is signed with HMAC-SHA256, chained to the previous manifest via
its content hash, and written atomically. A ``latest.json`` pointer records
the newest manifest version and is itself HMAC-authenticated.

HMAC authentication proves content has not changed without the key, but does
NOT prevent replay of an older signed pointer. Strong rollback protection
requires an externally trusted latest-version record; this limitation is
documented in the pointer verification function.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from filelock import FileLock

from .hashing import Fingerprint
from .status import MANIFEST_INVALID, MANIFEST_ROLLBACK, NOT_VERIFIED
from .storage import Store, atomic_write_json, long_path, retry_if_in_use


MANIFEST_SCHEMA_VERSION = 1
MIN_HMAC_KEY_BYTES = 32
POINTER_FILE = "latest.json"
LOCK_FILE = ".manifest.lock"
DATASET_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")  # DR-08
MANIFEST_FILE_PATTERN = re.compile(r"v([0-9]{6,})\.json")
REPLICA_FIELDS = {"store", "key", "version_id", "size"}


class ManifestError(Exception):
    """Base class for manifest-related errors.

    ``status`` is the shared status a caller should report.
    """

    status = NOT_VERIFIED


class ManifestInvalid(ManifestError):
    """The manifest is malformed, truncated, or signed with the wrong key."""

    status = MANIFEST_INVALID


class ManifestUnknownKey(ManifestError):
    """The manifest references an HMAC key id that is not in the key store."""

    status = MANIFEST_INVALID


class ManifestInvalidKey(ManifestError):
    """The HMAC key material is invalid (bad encoding or too short)."""


class ManifestForeignDataset(ManifestError):
    """The manifest belongs to a different dataset."""

    status = MANIFEST_INVALID


class ManifestRollback(ManifestError):
    """The manifest is older than the current pointer (rollback attempt)."""

    status = MANIFEST_ROLLBACK


class ManifestMissingPointer(ManifestError):
    """The pointer file (latest.json) is missing."""


class ManifestChainError(ManifestError):
    """The manifest hash chain is broken."""

    status = MANIFEST_INVALID


class ManifestApprovalError(ManifestError):
    """The manifest has not been approved as a trusted baseline."""


@dataclass(frozen=True)
class ManifestEntry:
    """One file's record inside a manifest.

    All paths are normalized, dataset-relative POSIX paths.
    """

    path: str
    size: int
    mtime_ns: int
    sha256: str
    # FR-02 chunking metadata for reproducible research - all required,
    # no silent defaults.
    chunking_algorithm: str
    min_size: int
    avg_size: int
    max_size: int
    chunking_version: str | None = None
    fallback_reason: str | None = None
    chunks: list[dict[str, Any]] = field(default_factory=list)
    # Where each copy is stored: {"store", "key", "version_id", "size"}.
    replicas: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "sha256": self.sha256,
            "chunks": self.chunks,
            "replicas": self.replicas,
            "chunking_algorithm": self.chunking_algorithm,
            "chunking_version": self.chunking_version,
            "fallback_reason": self.fallback_reason,
            "min_size": self.min_size,
            "avg_size": self.avg_size,
            "max_size": self.max_size,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManifestEntry":
        _validate_entry_schema(data)
        # No silent defaults for mandatory FR-02 metadata fields.
        return cls(
            path=_normalize_entry_path(data["path"]),
            size=_validate_size(data["size"]),
            mtime_ns=_validate_mtime(data["mtime_ns"]),
            sha256=_validate_sha256(data["sha256"]),
            chunks=_validate_chunks(data.get("chunks", [])),
            replicas=list(data.get("replicas", [])),
            chunking_algorithm=str(data["chunking_algorithm"]),
            chunking_version=data.get("chunking_version"),
            fallback_reason=data.get("fallback_reason"),
            min_size=int(data["min_size"]),
            avg_size=int(data["avg_size"]),
            max_size=int(data["max_size"]),
        )


@dataclass(frozen=True)
class Manifest:
    """A signed, versioned manifest for one dataset."""

    schema_version: int
    dataset_id: str
    manifest_version: int
    previous_manifest_hash: str | None
    hmac_key_id: str
    hmac_tag: str
    files: dict[str, ManifestEntry]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dataset_id": self.dataset_id,
            "manifest_version": self.manifest_version,
            "previous_manifest_hash": self.previous_manifest_hash,
            "hmac_key_id": self.hmac_key_id,
            "hmac_tag": self.hmac_tag,
            "files": {k: v.to_dict() for k, v in self.files.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Manifest":
        _validate_manifest_schema(data)
        files: dict[str, ManifestEntry] = {}
        seen_paths: set[str] = set()
        for key, value in data["files"].items():
            entry = ManifestEntry.from_dict(value)
            normalized_key = _normalize_entry_path(key)
            if normalized_key in seen_paths:
                raise ManifestInvalid(
                    f"Duplicate normalized path in manifest: {key!r}"
                )
            if normalized_key != entry.path:
                raise ManifestInvalid(
                    f"Manifest key {key!r} does not match entry path {entry.path!r}"
                )
            seen_paths.add(normalized_key)
            files[normalized_key] = entry
        manifest = cls(
            schema_version=int(data["schema_version"]),
            dataset_id=str(data["dataset_id"]),
            manifest_version=int(data["manifest_version"]),
            previous_manifest_hash=data.get("previous_manifest_hash"),
            hmac_key_id=str(data["hmac_key_id"]),
            hmac_tag=str(data["hmac_tag"]),
            files=files,
        )
        # The signature covers the parsed form, so anything parsing dropped or
        # rewrote (unknown fields, "a\\b" paths) would escape it.
        if manifest.to_dict() != data:
            raise ManifestInvalid("Manifest contains unknown or non-canonical fields")
        return manifest


class KeyStore:
    """Maps HMAC key IDs to validated base64-encoded key material.

    Keys are validated on registration: must be valid Base64 and at least
    32 bytes when decoded.
    """

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    def add_key(self, key_id: str, key_b64: str) -> None:
        """Register a key, validating its encoding and length.

        A key id always means the same key: replacing it would make every
        manifest signed with the old key look tampered. Rotate with a new id.
        """
        key = decode_key(key_b64)  # raises ManifestInvalidKey if bad
        if key_id in self._keys and decode_key(self._keys[key_id]) != key:
            raise ManifestInvalidKey(f"Key id {key_id!r} already has a different key")
        self._keys[key_id] = key_b64

    def get_key(self, key_id: str) -> str:
        """Return the base64-encoded key for ``key_id`` or raise."""
        if key_id not in self._keys:
            raise ManifestUnknownKey(f"Unknown HMAC key id: {key_id!r}")
        return self._keys[key_id]

    def has_key(self, key_id: str) -> bool:
        return key_id in self._keys


def decode_key(key_b64: str) -> bytes:
    """Decode and validate a base64 HMAC key.

    Raises ManifestInvalidKey for bad encoding or keys shorter than 32 bytes.
    """
    try:
        key = base64.b64decode(key_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ManifestInvalidKey(
            f"Invalid HMAC key Base64 encoding: {exc}"
        ) from exc
    if len(key) < MIN_HMAC_KEY_BYTES:
        raise ManifestInvalidKey(
            f"HMAC key must contain at least {MIN_HMAC_KEY_BYTES} bytes, "
            f"got {len(key)}"
        )
    return key


def _sign_payload(
    payload: dict[str, Any], key_b64: str, key_id: str
) -> tuple[str, str]:
    """Build the signed bytes and return (key_id, hmac_tag).

    Both signing and verification use this function so the exact bytes signed
    are always identical.
    """
    decode_key(key_b64)  # validate key before using it
    key = base64.b64decode(key_b64)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    tag = hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return key_id, tag


def _verify_tag(
    payload: dict[str, Any], key_id: str, tag: str, key_b64: str
) -> None:
    """Verify an HMAC tag; raise ManifestInvalid on mismatch."""
    _, expected_tag = _sign_payload(payload, key_b64, key_id)
    # Compare bytes: compare_digest raises TypeError for non-ASCII strings.
    if not hmac.compare_digest(tag.encode("utf-8", "replace"), expected_tag.encode()):
        raise ManifestInvalid("HMAC signature verification failed")


# ---------------------------------------------------------------------------
# JSON parsing with duplicate key rejection
# ---------------------------------------------------------------------------


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """object_pairs_hook that rejects duplicate JSON keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestInvalid(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _loads_strict(json_text: str | bytes) -> dict[str, Any]:
    """Parse a JSON object, raising ManifestInvalid for anything else."""
    try:
        data = json.loads(json_text, object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, RecursionError) as exc:  # ValueError: bad JSON or UTF-8
        raise ManifestInvalid(f"Malformed JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestInvalid(f"Expected a JSON object, got {type(data).__name__}")
    return data


def _manifest_path(manifest_dir: Path, version: int) -> Path:
    """Return the file holding ``version``, e.g. ``v000003.json`` (DR-02)."""
    return Path(manifest_dir) / f"v{version:06d}.json"


# ---------------------------------------------------------------------------
# Path normalization and schema validation
# ---------------------------------------------------------------------------


def _normalize_entry_path(path: str) -> str:
    """Normalize a file path to a dataset-relative POSIX path.

    Rejects absolute paths, Windows drive letters, drive-relative paths,
    and path traversal.
    """
    p = str(path).replace("\\", "/")

    # Reject Windows absolute paths: C:/..., D:\\..., etc.
    if len(p) >= 2 and p[1] == ":":
        raise ManifestInvalid(f"Windows drive path not allowed: {path!r}")

    pp = PurePosixPath(p)
    if pp.is_absolute():
        raise ManifestInvalid(f"Absolute path not allowed in manifest: {path!r}")

    parts: list[str] = []
    for part in pp.parts:
        if part in (".", ""):
            continue
        if part == "..":
            raise ManifestInvalid(
                f"Path traversal not allowed in manifest: {path!r}"
            )
        parts.append(part)
    if not parts:
        raise ManifestInvalid(f"Empty path not allowed in manifest: {path!r}")
    return "/".join(parts)


def _validate_size(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ManifestInvalid(f"Invalid file size: {value!r}")
    return value


def _validate_mtime(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ManifestInvalid(f"Invalid mtime_ns: {value!r}")
    return value


def _validate_sha256(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 64:
        raise ManifestInvalid(f"Invalid SHA-256 digest: {value!r}")
    if not all(c in "0123456789abcdef" for c in value):
        raise ManifestInvalid(f"Invalid SHA-256 digest (not lowercase hex): {value!r}")
    return value


def _validate_chunks(chunks: Any) -> list[dict[str, Any]]:
    if not isinstance(chunks, list):
        raise ManifestInvalid(f"chunks must be a list, got {type(chunks).__name__}")
    for chunk in chunks:
        if not isinstance(chunk, dict):
            raise ManifestInvalid("Each chunk must be an object")
        if not isinstance(chunk.get("offset"), int) or isinstance(chunk.get("offset"), bool):
            raise ManifestInvalid(f"chunk offset must be an integer, got {chunk.get('offset')!r}")
        if chunk["offset"] < 0:
            raise ManifestInvalid(f"chunk offset must be non-negative, got {chunk['offset']}")
        if not isinstance(chunk.get("length"), int) or isinstance(chunk.get("length"), bool):
            raise ManifestInvalid(f"chunk length must be an integer, got {chunk.get('length')!r}")
        if chunk["length"] <= 0:
            raise ManifestInvalid(f"chunk length must be positive, got {chunk['length']}")
        _validate_sha256(chunk.get("sha256", ""))
    return chunks


VALID_CHUNKING_ALGORITHMS = ("FASTCDC", "FIXED_SIZE", "NOT_APPLICABLE")


def _validate_optional_str(value: Any, name: str) -> None:
    if value is not None and not isinstance(value, str):
        raise ManifestInvalid(f"{name} must be a string or null, got {value!r}")


def _validate_dataset_id(value: Any) -> None:
    if not isinstance(value, str) or not DATASET_ID_PATTERN.fullmatch(value):
        raise ManifestInvalid(f"Invalid dataset_id: {value!r}")


def _validate_signature_fields(data: dict[str, Any]) -> None:
    for name in ("hmac_key_id", "hmac_tag"):
        if not isinstance(data[name], str) or not data[name]:
            raise ManifestInvalid(f"{name} must be a non-empty string")


def _validate_replicas(replicas: Any, file_size: int) -> None:
    """Validate the stored copies of one file: at most one per store."""
    if not isinstance(replicas, list):
        raise ManifestInvalid(f"replicas must be a list, got {replicas!r}")
    stores: set[str] = set()
    for replica in replicas:
        if not isinstance(replica, dict) or set(replica) != REPLICA_FIELDS:
            raise ManifestInvalid(
                f"replica must have exactly the fields {sorted(REPLICA_FIELDS)}, "
                f"got {replica!r}"
            )
        for name in ("store", "key", "version_id"):
            if not isinstance(replica[name], str) or not replica[name]:
                raise ManifestInvalid(
                    f"replica {name} must be a non-empty string, got {replica[name]!r}"
                )
        if _normalize_entry_path(replica["key"]) != replica["key"]:
            raise ManifestInvalid(f"replica key is not canonical: {replica['key']!r}")
        if _validate_size(replica["size"]) != file_size:
            raise ManifestInvalid(
                f"replica size {replica['size']} does not match file size {file_size}"
            )
        if replica["store"] in stores:
            raise ManifestInvalid(f"duplicate replica store: {replica['store']!r}")
        stores.add(replica["store"])


def _validate_entry_schema(data: Any) -> None:
    if not isinstance(data, dict):
        raise ManifestInvalid(f"Manifest entry must be an object, got {data!r}")
    required = ("path", "size", "mtime_ns", "sha256", "chunking_algorithm",
                "min_size", "avg_size", "max_size")
    for key in required:
        if key not in data:
            raise ManifestInvalid(f"Manifest entry missing required field: {key}")

    # Validate types strictly — no silent coercion or defaults.
    if not isinstance(data["path"], str) or not data["path"]:
        raise ManifestInvalid(f"entry path must be a non-empty string, got {data['path']!r}")
    if not isinstance(data["size"], int) or isinstance(data["size"], bool) or data["size"] < 0:
        raise ManifestInvalid(f"entry size must be a non-negative integer, got {data['size']!r}")
    _validate_mtime(data["mtime_ns"])  # negative before 1970, which is valid
    _validate_sha256(data["sha256"])
    for name in ("chunking_version", "fallback_reason"):
        _validate_optional_str(data.get(name), name)
    _validate_replicas(data.get("replicas", []), data["size"])

    algorithm = data["chunking_algorithm"]
    if not isinstance(algorithm, str) or algorithm not in VALID_CHUNKING_ALGORITHMS:
        raise ManifestInvalid(
            f"chunking_algorithm must be one of {VALID_CHUNKING_ALGORITHMS}, "
            f"got {algorithm!r}"
        )

    for field_name in ("min_size", "avg_size", "max_size"):
        value = data[field_name]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ManifestInvalid(
                f"entry {field_name} must be a positive integer, got {value!r}"
            )

    if not (data["min_size"] <= data["avg_size"] <= data["max_size"]):
        raise ManifestInvalid(
            f"chunk sizes must satisfy min_size <= avg_size <= max_size, "
            f"got {data['min_size']} <= {data['avg_size']} <= {data['max_size']}"
        )


def _validate_chunk_coverage(
    size: int, chunks: list[dict[str, Any]], max_size: int
) -> None:
    """Validate that chunks for a file cover it exactly (no gaps/overlaps).

    Rejects missing chunks, zero-length chunks, gaps, overlaps, chunks
    exceeding max_size, and incomplete file coverage.
    """
    if size == 0:
        if len(chunks) != 0:
            raise ManifestInvalid(f"Empty file must have zero chunks, got {len(chunks)}")
        return

    if not chunks:
        raise ManifestInvalid(f"Nonempty file (size={size}) has no chunks")

    expected_offset = 0
    for chunk in chunks:
        offset = chunk["offset"]
        length = chunk["length"]

        if length <= 0:
            raise ManifestInvalid(f"Zero or negative chunk length: {length}")
        if length > max_size:
            raise ManifestInvalid(
                f"Chunk exceeds max_size: length={length} > max_size={max_size}"
            )
        if offset != expected_offset:
            raise ManifestInvalid(
                f"Chunk gap or overlap: expected offset {expected_offset}, "
                f"got {offset}"
            )
        if offset + length > size:
            raise ManifestInvalid(
                f"Chunk exceeds file size: offset={offset}, length={length}, "
                f"file_size={size}"
            )
        expected_offset = offset + length

    if expected_offset != size:
        raise ManifestInvalid(
            f"Incomplete chunk coverage: covered {expected_offset}, "
            f"file_size={size}"
        )


def _validate_manifest_schema(data: dict[str, Any]) -> None:
    required = (
        "schema_version",
        "dataset_id",
        "manifest_version",
        "hmac_key_id",
        "hmac_tag",
        "files",
    )
    for key in required:
        if key not in data:
            raise ManifestInvalid(f"Manifest missing required field: {key}")
    if not isinstance(data["schema_version"], int) or isinstance(data["schema_version"], bool):
        raise ManifestInvalid(f"schema_version must be an integer, got {data['schema_version']!r}")
    if data["schema_version"] != MANIFEST_SCHEMA_VERSION:
        raise ManifestInvalid(
            f"Unsupported schema version: {data['schema_version']}"
        )
    _validate_dataset_id(data["dataset_id"])
    _validate_signature_fields(data)
    if not isinstance(data["files"], dict):
        raise ManifestInvalid("files must be an object")
    if data.get("previous_manifest_hash") is not None:
        _validate_sha256(data["previous_manifest_hash"])
    if not isinstance(data["manifest_version"], int) or isinstance(data["manifest_version"], bool) or data["manifest_version"] < 1:
        raise ManifestInvalid("Invalid manifest_version")


def _validate_pointer_schema(pointer: dict[str, Any]) -> None:
    required = (
        "schema_version",
        "dataset_id",
        "latest_manifest_version",
        "latest_manifest_hash",
        "hmac_key_id",
        "hmac_tag",
    )
    for key in required:
        if key not in pointer:
            raise ManifestInvalid(f"Pointer missing required field: {key}")
    unknown = set(pointer) - set(required)
    if unknown:
        raise ManifestInvalid(f"Pointer has unknown fields: {sorted(unknown)}")
    _validate_dataset_id(pointer["dataset_id"])
    _validate_signature_fields(pointer)
    if not isinstance(pointer["schema_version"], int) or isinstance(pointer["schema_version"], bool):
        raise ManifestInvalid(f"schema_version must be an integer, got {pointer['schema_version']!r}")
    if pointer["schema_version"] != MANIFEST_SCHEMA_VERSION:
        raise ManifestInvalid(
            f"Unsupported pointer schema version: {pointer['schema_version']}"
        )
    if not isinstance(pointer["latest_manifest_version"], int) \
            or isinstance(pointer["latest_manifest_version"], bool) \
            or pointer["latest_manifest_version"] < 1:
        raise ManifestInvalid("Invalid pointer latest_manifest_version")
    _validate_sha256(pointer["latest_manifest_hash"])


# ---------------------------------------------------------------------------
# Manifest construction
# ---------------------------------------------------------------------------


def build_manifest(
    dataset_id: str,
    manifest_version: int,
    previous_manifest_hash: str | None,
    hmac_key_id: str,
    fingerprints: dict[str, Fingerprint],
    keystore: KeyStore,
    replicas: dict[str, list[dict[str, Any]]] | None = None,
) -> Manifest:
    """Build a signed manifest from FR-02 fingerprints.

    Parameters
    ----------
    dataset_id:
        Logical dataset identifier.
    manifest_version:
        Increasing version number for this dataset. Numbers used by
        interrupted runs are skipped, so there may be gaps.
    previous_manifest_hash:
        SHA-256 of the last committed manifest (None for the first one).
    hmac_key_id:
        Key id that identifies which key in ``keystore`` signed this manifest.
    fingerprints:
        FR-02 fingerprints keyed by dataset-relative path.
    keystore:
        Key store used to resolve the signing key by id.
    replicas:
        Optional per-path list of stored copies, each a dict with ``store``,
        ``key``, ``version_id`` and ``size``.
    """
    # Resolve signing key directly from KeyStore - do not accept caller-supplied
    # key material that may not match the key id.
    key_b64 = keystore.get_key(hmac_key_id)
    decode_key(key_b64)

    replicas = {
        _normalize_entry_path(path): list(stores)
        for path, stores in (replicas or {}).items()
    }

    files: dict[str, ManifestEntry] = {}
    for rel_path, fp in fingerprints.items():
        # Use the dataset-relative dictionary key as the manifest identifier,
        # not fp.path (which may be an absolute local path).
        normalized_key = _normalize_entry_path(rel_path)
        if normalized_key in files:
            raise ManifestInvalid(
                f"Duplicate normalized path in fingerprints: {rel_path!r}"
            )

        files[normalized_key] = ManifestEntry(
            path=normalized_key,
            size=fp.size,
            mtime_ns=fp.mtime_ns,
            sha256=fp.sha256,
            chunks=[
                {"offset": c.offset, "length": c.length, "sha256": c.sha256}
                for c in fp.chunks
            ],
            replicas=replicas.get(normalized_key, []),
            chunking_algorithm=fp.chunking_algorithm,
            chunking_version=fp.chunking_version,
            fallback_reason=fp.fallback_reason,
            min_size=fp.min_size,
            avg_size=fp.avg_size,
            max_size=fp.max_size,
        )

    unknown = set(replicas) - set(files)
    if unknown:
        raise ManifestInvalid(f"Replicas given for unknown files: {sorted(unknown)}")

    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "dataset_id": dataset_id,
        "manifest_version": manifest_version,
        "previous_manifest_hash": previous_manifest_hash,
        "hmac_key_id": hmac_key_id,
        "files": {k: v.to_dict() for k, v in files.items()},
    }

    key_id, tag = _sign_payload(payload, key_b64, hmac_key_id)

    # Parsing applies every schema check, so an invalid manifest is never built.
    return Manifest.from_dict({**payload, "hmac_key_id": key_id, "hmac_tag": tag})


# ---------------------------------------------------------------------------
# Manifest verification
# ---------------------------------------------------------------------------


def verify_manifest(
    manifest: Manifest,
    keystore: KeyStore,
    expected_dataset_id: str | None = None,
    min_manifest_version: int | None = None,
    previous_manifest_hash: str | None = None,
) -> None:
    """Verify a manifest's signature, identity, and chain position.

    Parameters
    ----------
    manifest:
        The manifest to verify.
    keystore:
        Key store used to look up the signing key by id.
    expected_dataset_id:
        If given, the manifest's dataset_id must match.
    min_manifest_version:
        If given, reject manifests below this version (rollback protection).
    previous_manifest_hash:
        Hash of the last committed manifest, or None if there is none. The
        manifest's ``previous_manifest_hash`` must equal it (chain continuity).

    Raises
    ------
    ManifestUnknownKey
        The signing key id is not in the keystore.
    ManifestInvalid
        Bad signature, malformed manifest, or schema violation.
    ManifestForeignDataset
        Dataset id mismatch.
    ManifestRollback
        Manifest version below the minimum allowed.
    ManifestChainError
        previous_manifest_hash mismatch.
    """
    # Resolve and validate the key from the keystore using the manifest's key id.
    key_b64 = keystore.get_key(manifest.hmac_key_id)

    # Verify signature using the manifest's own key id.
    payload = {
        "schema_version": manifest.schema_version,
        "dataset_id": manifest.dataset_id,
        "manifest_version": manifest.manifest_version,
        "previous_manifest_hash": manifest.previous_manifest_hash,
        "hmac_key_id": manifest.hmac_key_id,
        "files": {k: v.to_dict() for k, v in manifest.files.items()},
    }
    _verify_tag(payload, manifest.hmac_key_id, manifest.hmac_tag, key_b64)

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

    # Chain continuity: verify previous_manifest_hash against expected.
    # The first committed manifest may be above version 1 if earlier runs were
    # interrupted, so the hash, not the number, says what comes before.
    if manifest.previous_manifest_hash != previous_manifest_hash:
        raise ManifestChainError(
            f"Manifest previous_manifest_hash mismatch: "
            f"expected {previous_manifest_hash}, got "
            f"{manifest.previous_manifest_hash}"
        )


def verify_chain(
    manifests: list[Manifest],
    keystore: KeyStore,
    dataset_id: str,
) -> None:
    """Verify a sequence of manifests forms a valid hash chain.

    Parameters
    ----------
    manifests:
        All committed manifests, sorted by manifest_version ascending.
        Versions must increase but may skip numbers used by interrupted runs.
        A deleted manifest is still detected, because the next one links to
        its hash.
    keystore:
        Key store for signature verification.
    dataset_id:
        Expected dataset id for all manifests.

    Raises
    ------
    ManifestChainError, ManifestRollback, ManifestInvalid, ManifestUnknownKey
    """
    if not manifests:
        return

    previous_version = 0
    previous_hash: str | None = None
    for manifest in manifests:
        if manifest.manifest_version <= previous_version:
            raise ManifestChainError(
                f"Manifest versions must increase: {manifest.manifest_version} "
                f"follows {previous_version}"
            )
        verify_manifest(
            manifest,
            keystore,
            expected_dataset_id=dataset_id,
            previous_manifest_hash=previous_hash,
        )
        # Validate chunk coverage for every historical manifest.
        for entry in manifest.files.values():
            _validate_chunk_coverage(entry.size, entry.chunks, entry.max_size)
        previous_hash = manifest_hash(manifest)
        previous_version = manifest.manifest_version


# ---------------------------------------------------------------------------
# Pointer (latest.json) authentication
# ---------------------------------------------------------------------------


def _pointer_payload(
    dataset_id: str,
    manifest_version: int,
    manifest_hash_value: str,
    hmac_key_id: str,
) -> dict[str, Any]:
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "dataset_id": dataset_id,
        "latest_manifest_version": manifest_version,
        "latest_manifest_hash": manifest_hash_value,
        "hmac_key_id": hmac_key_id,
    }


def sign_pointer(
    dataset_id: str,
    manifest_version: int,
    manifest_hash_value: str,
    key_b64: str,
    hmac_key_id: str,
) -> dict[str, Any]:
    """Return an authenticated pointer dict with an HMAC tag.

    The pointer is signed over schema_version, dataset_id,
    latest_manifest_version, latest_manifest_hash, and hmac_key_id.
    """
    decode_key(key_b64)
    payload = _pointer_payload(
        dataset_id, manifest_version, manifest_hash_value, hmac_key_id
    )
    key_id, tag = _sign_payload(payload, key_b64, hmac_key_id)
    payload["hmac_key_id"] = key_id
    payload["hmac_tag"] = tag
    return payload


def write_pointer(
    pointer_dir: Path,
    manifest_version: int,
    dataset_id: str,
    manifest_hash_value: str,
    key_b64: str,
    hmac_key_id: str,
    keystore: KeyStore,
) -> Path:
    """Write an authenticated pointer to ``latest.json`` atomically."""
    decode_key(key_b64)
    if not keystore.has_key(hmac_key_id):
        raise ManifestUnknownKey(f"Unknown HMAC key id: {hmac_key_id!r}")
    if decode_key(keystore.get_key(hmac_key_id)) != decode_key(key_b64):
        raise ManifestInvalidKey(f"Key does not match key id {hmac_key_id!r}")
    pointer = sign_pointer(
        dataset_id, manifest_version, manifest_hash_value, key_b64, hmac_key_id
    )
    pointer_path = Path(pointer_dir) / POINTER_FILE
    atomic_write_json(pointer_path, pointer)
    return pointer_path


def read_pointer(
    pointer_dir: Path,
    keystore: KeyStore,
    expected_dataset_id: str | None = None,
) -> dict[str, Any]:
    """Read and verify the authenticated ``latest.json`` pointer.

    Raises ManifestMissingPointer if the file does not exist.
    Raises ManifestInvalid if the pointer is malformed or unauthenticated.
    """
    pointer_path = Path(pointer_dir) / POINTER_FILE
    if not pointer_path.exists():
        raise ManifestMissingPointer(f"Pointer file missing: {pointer_path}")
    # Use _loads_strict to reject duplicate keys and malformed JSON.
    data = _loads_strict(retry_if_in_use(pointer_path.read_bytes))
    return verify_pointer(data, keystore, expected_dataset_id=expected_dataset_id)


def verify_pointer(
    pointer: dict[str, Any],
    keystore: KeyStore,
    expected_dataset_id: str | None = None,
) -> dict[str, Any]:
    """Verify an authenticated pointer and return its contents.

    Returns a dict with dataset_id, latest_manifest_version,
    latest_manifest_hash. Raises ManifestInvalid on signature failure,
    ManifestUnknownKey for unknown key ids, ManifestForeignDataset for
    dataset mismatch.
    """
    _validate_pointer_schema(pointer)
    key_b64 = keystore.get_key(pointer["hmac_key_id"])
    _verify_tag(
        {
            "schema_version": pointer["schema_version"],
            "dataset_id": pointer["dataset_id"],
            "latest_manifest_version": pointer["latest_manifest_version"],
            "latest_manifest_hash": pointer["latest_manifest_hash"],
            "hmac_key_id": pointer["hmac_key_id"],
        },
        pointer["hmac_key_id"],
        pointer["hmac_tag"],
        key_b64,
    )
    if expected_dataset_id is not None and pointer["dataset_id"] != expected_dataset_id:
        raise ManifestForeignDataset(
            f"Pointer dataset {pointer['dataset_id']!r} != expected "
            f"{expected_dataset_id!r}"
        )
    return {
        "dataset_id": pointer["dataset_id"],
        "latest_manifest_version": pointer["latest_manifest_version"],
        "latest_manifest_hash": pointer["latest_manifest_hash"],
    }


# ---------------------------------------------------------------------------
# Atomic write helpers
# ---------------------------------------------------------------------------


def write_manifest(
    manifest_dir: Path,
    manifest: Manifest,
) -> Path:
    """Write a manifest to ``manifest_dir/v{NNNNNN}.json`` atomically.

    Returns the written path. Never overwrites an existing manifest file.
    Does not verify the signature — callers should use ManifestStore.publish
    for verified publication.
    """
    manifest_path = _manifest_path(manifest_dir, manifest.manifest_version)
    if manifest_path.exists():
        raise ManifestError(f"Manifest already exists: {manifest_path}")
    atomic_write_json(manifest_path, manifest.to_dict())
    return manifest_path


# ---------------------------------------------------------------------------
# Manifest publication with locking
# ---------------------------------------------------------------------------


class ManifestStore:
    """Manages manifest files and the authenticated pointer for one dataset.

    Uses a file lock to serialize concurrent publication and prevent
    pointer regression or concurrent overwrites.
    """

    has_pointer = True  # latest.json, next to the manifests

    def __init__(
        self,
        manifest_dir: Path,
        keystore: KeyStore,
        dataset_id: str,
    ) -> None:
        self.manifest_dir = long_path(Path(manifest_dir))
        self.keystore = keystore
        self.dataset_id = dataset_id
        self._lock = FileLock(str(self.manifest_dir / LOCK_FILE))

    def publish(
        self,
        manifest: Manifest,
        hmac_key_id: str,
        approved: bool = False,
    ) -> None:
        """Publish a manifest and optionally advance the authenticated pointer.

        Parameters
        ----------
        manifest:
            The manifest to publish.
        hmac_key_id:
            Key id used to sign the pointer (required when approved=True).
            The key material is resolved from ``keystore``.
        approved:
            If True, marks this manifest as the approved trusted baseline
            in the pointer. Unapproved manifests are written but the pointer
            is not advanced to them.

        Raises
        ------
        ManifestError
            If the manifest version already exists, signature is invalid,
            or publication would regress the pointer.
        ManifestInvalidKey
            If the key material in keystore is invalid.
        """
        # Resolve signing key directly from KeyStore - do not accept
        # caller-supplied key material that may not match the key id.
        key_b64 = self.keystore.get_key(hmac_key_id)

        # Apply the same schema checks on the way in as on the way out.
        manifest = Manifest.from_dict(manifest.to_dict())
        version = manifest.manifest_version

        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            manifest_path = _manifest_path(self.manifest_dir, version)
            if manifest_path.exists():
                raise ManifestError(f"Manifest version already exists: {version}")

            # Authenticate the existing pointer before making any
            # publication decisions. Never treat a malformed or
            # unauthenticated pointer as missing.
            current = self._verified_pointer_version()

            # Filling a gap would break the link of the manifest after it.
            newest = max(self._versions(), default=0)
            if version < newest:
                raise ManifestChainError(
                    f"Manifest version {version} is below the newest version {newest}"
                )

            # Verify the complete existing chain, then the new manifest's
            # signature, identity, and chain position.
            self._verify_next(manifest, self._load_chain(newest))

            if approved:
                self._reject_regression(version, current)

            # All checks passed — now write the manifest file.
            atomic_write_json(manifest_path, manifest.to_dict())
            if approved:
                self._write_pointer(manifest, key_b64, hmac_key_id)

    def approve(
        self,
        manifest_version: int,
        hmac_key_id: str,
    ) -> None:
        """Approve a previously published manifest as the trusted baseline.

        Advances the authenticated pointer to an existing manifest version.
        The signing key is resolved directly from ``keystore``.
        """
        # Resolve signing key directly from KeyStore.
        key_b64 = self.keystore.get_key(hmac_key_id)

        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            # Authenticate the existing pointer before any state change.
            current = self._verified_pointer_version()
            self._reject_regression(manifest_version, current)
            manifest = self.read_manifest(manifest_version)
            self._write_pointer(manifest, key_b64, hmac_key_id)

    def _verify_next(self, manifest: Manifest, chain: list[Manifest]) -> None:
        """Raise unless ``manifest`` is valid and follows ``chain``."""
        verify_manifest(
            manifest,
            self.keystore,
            expected_dataset_id=self.dataset_id,
            previous_manifest_hash=manifest_hash(chain[-1]) if chain else None,
        )
        for entry in manifest.files.values():
            _validate_chunk_coverage(entry.size, entry.chunks, entry.max_size)

    def _reject_regression(self, version: int, current: int | None) -> None:
        if current is not None and version <= current:
            raise ManifestRollback(
                f"Cannot approve version {version}: pointer already at {current}"
            )

    def _write_pointer(
        self, manifest: Manifest, key_b64: str, hmac_key_id: str
    ) -> None:
        pointer = sign_pointer(
            self.dataset_id,
            manifest.manifest_version,
            manifest_hash(manifest),
            key_b64,
            hmac_key_id,
        )
        atomic_write_json(self.manifest_dir / POINTER_FILE, pointer)

    def _verified_pointer_version(self) -> int | None:
        """Return the approved version, or None if nothing was approved yet.

        The pointer, the manifest it names, and that manifest's whole chain
        are verified, so a pointer to a missing or altered manifest raises.
        """
        try:
            return self.read_latest_manifest().manifest_version
        except ManifestMissingPointer:
            return None

    def _versions(self) -> list[int]:
        """Return the version numbers of the manifest files, ascending."""
        versions = []
        for path in self.manifest_dir.iterdir():
            match = MANIFEST_FILE_PATTERN.fullmatch(path.name)
            if match and path.name == _manifest_path(self.manifest_dir, int(match[1])).name:
                versions.append(int(match[1]))
        return sorted(versions)

    def _read_bytes(self, version: int) -> bytes:
        return retry_if_in_use(_manifest_path(self.manifest_dir, version).read_bytes)

    def _load_chain(self, version: int) -> list[Manifest]:
        """Load and verify every manifest up to ``version``."""
        chain: list[Manifest] = []
        for v in self._versions():
            if v > version:
                break
            manifest = Manifest.from_dict(_loads_strict(self._read_bytes(v)))
            if manifest.manifest_version != v:
                raise ManifestChainError(
                    f"v{v:06d}.json contains manifest version {manifest.manifest_version}"
                )
            chain.append(manifest)
        verify_chain(chain, self.keystore, self.dataset_id)
        return chain

    def read_chain(self) -> list[Manifest]:
        """Read and verify every manifest in the folder, oldest first."""
        if not self.manifest_dir.is_dir():
            return []
        return self._load_chain(max(self._versions(), default=0))

    def read_pointer(self) -> dict[str, Any]:
        """Read and verify the authenticated pointer.

        Raises ManifestMissingPointer if the pointer does not exist.
        Raises ManifestInvalid if the pointer is malformed or unauthenticated.
        """
        return read_pointer(
            self.manifest_dir, self.keystore, expected_dataset_id=self.dataset_id
        )

    def read_manifest(self, version: int) -> Manifest:
        """Read and verify a manifest by version number.

        Verifies the whole chain up to ``version``: signatures, versions
        matching the file names, hash links, and chunk coverage.
        """
        if version < 1 or not _manifest_path(self.manifest_dir, version).exists():
            raise ManifestError(f"Manifest not found: v{version}")
        return self._load_chain(version)[-1]

    def read_latest_manifest(self) -> Manifest:
        """Read the manifest referenced by the authenticated pointer.

        Verifies the pointer's manifest hash matches the actual manifest.
        Raises ManifestMissingPointer if no approved baseline exists.
        """
        pointer = self.read_pointer()
        version = pointer["latest_manifest_version"]
        manifest = self.read_manifest(version)
        if manifest_hash(manifest) != pointer["latest_manifest_hash"]:
            raise ManifestInvalid(
                "Pointer-to-manifest hash mismatch"
            )
        return manifest

    def latest_approved_version(self) -> int | None:
        """Return the latest approved manifest version, or None."""
        try:
            return int(self.read_pointer()["latest_manifest_version"])
        except ManifestMissingPointer:
            return None


class RemoteManifestStore(ManifestStore):
    """Manifests kept as objects in a :class:`Store` such as S3.

    Objects there can never be replaced, so there is no ``latest.json``. The
    signed pointer in ``state/`` records the approved version (ARCHITECTURE.md
    section 9.2).
    """

    has_pointer = False

    def __init__(self, store: Store, folder: str, keystore: KeyStore, dataset_id: str) -> None:
        self.store = store
        self.manifest_dir = folder  # type: ignore[assignment]  # a prefix, not a local path
        self.keystore = keystore
        self.dataset_id = dataset_id
        self._ids: dict[int, str] = {}  # version ID of each manifest object
        self._read: dict[tuple[int, str], bytes] = {}

    def publish(self, manifest: Manifest, hmac_key_id: str, approved: bool = False) -> None:
        """Add a manifest. The store refuses it if the version already exists."""
        manifest = Manifest.from_dict(manifest.to_dict())
        version, chain = manifest.manifest_version, self.read_chain()
        if chain and version <= chain[-1].manifest_version:
            raise ManifestChainError(
                f"Manifest version {version} is not above version {chain[-1].manifest_version}"
            )
        self._verify_next(manifest, chain)
        with tempfile.TemporaryDirectory(prefix="backupguard-") as folder:
            path = Path(folder, "manifest.json")
            atomic_write_json(path, manifest.to_dict())
            self.store.put(self._key(version), path)

    def approve(self, manifest_version: int, hmac_key_id: str) -> None:
        """Do nothing: only ``state/`` has a pointer."""

    def read_chain(self) -> list[Manifest]:
        return self._load_chain(max(self._versions(), default=0))

    def read_pointer(self) -> dict[str, Any]:
        raise ManifestMissingPointer("this store has no pointer")

    def _key(self, version: int) -> str:
        return f"{self.manifest_dir}/v{version:06d}.json"

    def _versions(self) -> list[int]:
        self._ids = {}
        for obj in self.store.list(f"{self.manifest_dir}/"):
            match = MANIFEST_FILE_PATTERN.fullmatch(obj.path.rpartition("/")[2])
            if match and obj.path == self._key(int(match[1])):
                self._ids[int(match[1])] = obj.version_id
        return sorted(self._ids)

    def _read_bytes(self, version: int) -> bytes:
        # The chain is read several times in one run; download each part once.
        wanted = version, self._ids[version]
        if wanted not in self._read:
            self._read[wanted] = b"".join(self.store.iter_blocks(self._key(version), wanted[1]))
        return self._read[wanted]


def manifest_hash(manifest: Manifest) -> str:
    """Return the SHA-256 hex digest of the manifest's canonical JSON."""
    return hashlib.sha256(
        json.dumps(manifest.to_dict(), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def fingerprint_from_manifest_entry(entry: ManifestEntry) -> dict[str, Any]:
    """Convert a ManifestEntry back to a fingerprint-like dict for verification."""
    return {
        "path": entry.path,
        "size": entry.size,
        "sha256": entry.sha256,
        "chunks": entry.chunks,
        "chunking_algorithm": entry.chunking_algorithm,
        "chunking_version": entry.chunking_version,
        "fallback_reason": entry.fallback_reason,
        "min_size": entry.min_size,
        "avg_size": entry.avg_size,
        "max_size": entry.max_size,
    }
