"""Backup command (FR-04, MVP hours 7-8).

1. Verify the existing manifests against the local record in ``state/`` before
   writing anything (SYS-01).
2. Choose a version number above every one ever used, committed or not (DR-01).
3. Copy each new or changed file to a staging file, then into the version
   folder, and read it back. A file that cannot be read is reported and keeps
   its last good entry; the other files are still backed up.
4. Sign the manifest, publish it to the store, then copy it to ``state/``.

Exit codes: 0 every file is protected, 1 finished but some files need
attention, 2 could not run, 3 trust failure.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .config import ConfigError, load_signing_key
from .hashing import (
    BLOCK_SIZE,
    Chunk,
    Fingerprint,
    UnstableFileError,
    fingerprint_file,
    stat_signature,
)
from .manifest import (
    DATASET_ID_PATTERN,
    KeyStore,
    Manifest,
    ManifestEntry,
    ManifestError,
    ManifestRollback,
    ManifestStore,
    RemoteManifestStore,
    build_manifest,
    manifest_hash,
)
from .status import (
    CONTENT_MISMATCH,
    NOT_VERIFIED,
    PERMISSION_DENIED,
    SOURCE_DELETED,
    TRUST_FAILURE,
    UNSTABLE_FILE,
)
from .storage import (
    InvalidObjectPath,
    LocalDirStore,
    ObjectTooLarge,
    Store,
    StoreError,
    StoreObject,
    StoreUnreachable,
    atomic_write_json,
    is_link,
    long_path,
    open_store,
)

STATE_DIR = "state"
COPY_ATTEMPTS = 3
RETRY_DELAY = 0.2  # seconds


class BackupError(Exception):
    """The backup cannot run. Nothing has been signed."""

    status = NOT_VERIFIED


@dataclass
class Scan:
    """What was found in the source folder."""

    files: dict[str, Path] = field(default_factory=dict)
    links: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)  # folders


def run_backup(args: argparse.Namespace) -> int:
    """Run the ``backup`` command and return its exit code."""
    try:
        return _backup(args)
    except (BackupError, ConfigError, ManifestError, StoreError, OSError) as exc:
        status = getattr(exc, "status", NOT_VERIFIED)
        report(status, str(exc))
        return 3 if status in TRUST_FAILURE else 2


def report(status: str, message: str) -> None:
    # File names may contain characters the console cannot show.
    text = f"backupguard: {status}: {message}"
    print(text.encode("ascii", "backslashreplace").decode(), file=sys.stderr)


def _backup(args: argparse.Namespace) -> int:
    is_url = re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", args.store)
    if is_url and not args.store.startswith("s3://"):
        raise BackupError(f"this kind of store is not supported: {args.store}")
    source = Path(args.source).resolve()
    location = args.store.rstrip("/") if is_url else str(Path(args.store).resolve())
    state_path = Path(STATE_DIR).resolve()
    dataset_id = args.dataset or _dataset_id_from_source(source)
    if not DATASET_ID_PATTERN.fullmatch(dataset_id):
        raise BackupError(f"invalid dataset id: {dataset_id!r}")
    if not source.is_dir():
        raise BackupError(f"source not a directory: {source}")
    folders = [("state folder", state_path)] + ([] if is_url else [("store", Path(location))])
    for name, path in folders:
        if path.is_relative_to(source) or source.is_relative_to(path):
            raise BackupError(f"{name} and source must not contain each other: {path}")

    lock = long_path(state_path / "locks" / f"{dataset_id}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(lock), timeout=0):
            return _backup_dataset(source, location, state_path, dataset_id, args.force_file)
    except Timeout as exc:
        raise BackupError(f"a backup of {dataset_id!r} is already running") from exc


def _backup_dataset(
    source: Path, location: str, state_path: Path, dataset_id: str, force_file: str | None
) -> int:
    key_id, key_b64 = load_signing_key()
    keystore = KeyStore()
    keystore.add_key(key_id, key_b64)

    base = f"backups/{dataset_id}"
    store = open_store(location)
    state = ManifestStore(state_path / "manifests" / dataset_id, keystore, dataset_id)
    record_path = state_path / "datasets" / f"{dataset_id}.json"
    record = read_record(record_path)
    if record and os.path.normcase(record["source"]) != os.path.normcase(source):
        raise BackupError(
            f"dataset {dataset_id!r} belongs to {record['source']}. Choose another name with "
            f"--dataset, or delete {record_path} if that folder has moved"
        )
    info = store.info()
    if (record or state.read_chain()) and not info.reachable:
        # initialize() would turn an empty mount point into a new, empty store.
        raise StoreUnreachable(f"the store of this dataset is not at {location}")
    if record and record["store_id"] != info.store_id:
        raise StoreUnreachable(
            f"this dataset is backed up to {record['store']}, and a different store is at "
            f"{location}. To back up to both, use another name with --dataset"
        )
    info = store.initialize()
    published = open_manifests(store, base, keystore, dataset_id)

    chain = _verified_chain(published, state, key_id)
    entries = chain[-1].files if chain else {}
    objects = {obj.path: obj for obj in store.list(f"{base}/data/")}
    version = _next_version(chain, objects, f"{base}/data/")
    scan = scan_source(source)

    force = _check_force_file(force_file, scan, entries)
    fingerprints: dict[str, Fingerprint] = {}
    replicas: dict[str, list[dict[str, Any]]] = {}
    copied = problems = 0

    def keep_entry(rel_path: str) -> None:
        if rel_path in entries:
            fingerprints[rel_path] = _entry_to_fingerprint(entries[rel_path])
            replicas[rel_path] = list(entries[rel_path].replicas)

    for link in scan.links:
        print(f"backupguard: skipped link: {link!a}")
    for folder in scan.unreadable:
        problems += 1
        report(PERMISSION_DENIED, f"{folder}: folder cannot be read; earlier backups are kept")
        for rel_path in entries:
            if rel_path.startswith(f"{folder}/"):
                keep_entry(rel_path)

    with tempfile.TemporaryDirectory(prefix="backupguard-") as staging:
        for rel_path, path in scan.files.items():
            entry = entries.get(rel_path)
            intact = entry is not None and _copy_is_present(entry, objects)
            try:
                try:
                    before = path.stat()
                except PermissionError as exc:
                    raise _FileProblem(PERMISSION_DENIED, "cannot be read") from exc
                except OSError as exc:
                    raise _FileProblem(UNSTABLE_FILE, "removed while the backup was running") from exc
                same_file = (
                    entry is not None
                    and (before.st_size, before.st_mtime_ns) == (entry.size, entry.mtime_ns)
                )
                if same_file and intact and rel_path != force:
                    keep_entry(rel_path)
                    continue

                staged = Path(staging, "file")
                fp = _stage(path, staged, rel_path)
                if entry is not None and fp.sha256 == entry.sha256:
                    # Same content: keep the chunks, record the new time.
                    fp = replace(_entry_to_fingerprint(entry), mtime_ns=fp.mtime_ns)
                    if intact and rel_path != force:
                        fingerprints[rel_path] = fp
                        replicas[rel_path] = list(entry.replicas)
                        continue
                elif entry is not None and rel_path == force:
                    raise _FileProblem(CONTENT_MISMATCH, "changed after --force-file checked it")
                elif same_file and fp.mtime_ns == entry.mtime_ns:
                    raise _FileProblem(
                        CONTENT_MISMATCH,
                        "content changed but size and time did not; the source may be damaged",
                    )
                replica = _store_file(store, f"{base}/data/v{version:06d}/{rel_path}", staged, fp)
            except _FileProblem as exc:
                problem = exc
            except (InvalidObjectPath, ObjectTooLarge) as exc:
                problem = _FileProblem(exc.status, str(exc))
            else:
                fingerprints[rel_path] = fp
                replicas[rel_path] = [replica]
                copied += 1
                continue
            problems += 1
            keep_entry(rel_path)
            kept = "the earlier backup is kept" if entry is not None else "NOT backed up"
            report(problem.status, f"{rel_path}: {problem}; {kept}")

    for rel_path in entries:
        if rel_path not in fingerprints:
            report(SOURCE_DELETED, f"{rel_path}: not in the source now; earlier versions are kept")

    manifest = build_manifest(
        dataset_id=dataset_id,
        manifest_version=version,
        previous_manifest_hash=manifest_hash(chain[-1]) if chain else None,
        hmac_key_id=key_id,
        fingerprints=fingerprints,
        keystore=keystore,
        replicas=replicas,
    )
    published.publish(manifest, key_id, approved=True)
    state.publish(manifest, key_id, approved=True)
    # The drive letter of a store can change, so its path is kept up to date.
    current = {"source": str(source), "store": location, "store_id": info.store_id}
    if record != current:
        atomic_write_json(record_path, current)

    print(
        f"backupguard: backed up {len(fingerprints)} files ({copied} copied, "
        f"{len(fingerprints) - copied} unchanged and not re-read) to version {version}"
    )
    if problems:
        print(f"backupguard: {problems} problems need attention", file=sys.stderr)
    return 1 if problems else 0


# ---------------------------------------------------------------------------
# Trust and version number
# ---------------------------------------------------------------------------


def open_manifests(
    store: Store, base: str, keystore: KeyStore, dataset_id: str
) -> ManifestStore:
    """Return the manifests kept in ``store``."""
    folder = f"{base}/manifests"
    if isinstance(store, LocalDirStore):
        store.head(f"{folder}/latest.json")  # refuses links before the folder is used
        return ManifestStore(store.root / folder, keystore, dataset_id)
    return RemoteManifestStore(store, folder, keystore, dataset_id)


def read_record(path: Path) -> dict[str, str] | None:
    """Return the source and store this dataset was first backed up with."""
    try:
        record = json.loads(long_path(path).read_text(encoding="utf-8"))
        return {
            "source": str(record["source"]),
            "store": str(record.get("store", "")),  # absent in the first records written
            "store_id": str(record["store_id"]),
        }
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BackupError(f"the dataset record is damaged: {path}") from exc


def _verified_chain(published: ManifestStore, state: ManifestStore, key_id: str) -> list[Manifest]:
    """Return the store's manifests after checking them against ``state/``.

    A manifest newer than the local record was published just before an
    interruption. It was only signed once all its files were confirmed, so it
    is accepted and copied to ``state/``.
    """
    chain, known, pointed = check_trust(published, state)
    if chain and not known:
        print("backupguard: no local record of this dataset; trusting the store's manifests")
    if chain and pointed != chain[-1].manifest_version:
        published.approve(chain[-1].manifest_version, key_id)
    for m in chain[len(known) :]:
        state.publish(m, key_id, approved=True)
    if known and state.latest_approved_version() != chain[-1].manifest_version:
        state.approve(chain[-1].manifest_version, key_id)  # interrupted before its pointer
    return chain


def check_trust(
    published: ManifestStore, state: ManifestStore
) -> tuple[list[Manifest], list[Manifest], int | None]:
    """Compare the store's manifests with ``state/`` without writing anything.

    Returns the store's manifests, the local ones, and the version the store's
    pointer approves. Raises :class:`ManifestError` if they cannot be trusted.
    """
    chain = published.read_chain()
    known = state.read_chain()
    if [manifest_hash(m) for m in known] != [manifest_hash(m) for m in chain[: len(known)]]:
        raise ManifestRollback(
            "the store's manifests are older than, or differ from, the record in "
            f"{state.manifest_dir}"
        )
    check_pointer(published, chain)
    check_pointer(state, chain)

    # An interruption leaves the pointer in state/ at most one version behind.
    local = state.latest_approved_version()
    if len(known) > 1 and (local is None or local < known[-2].manifest_version):
        raise ManifestRollback(f"latest.json is missing or too old in {state.manifest_dir}")

    # state/ is only written after the store's pointer, so that pointer can
    # never be older than state/ unless an old one was put back.
    if published.has_pointer:
        pointed = published.latest_approved_version()
    elif known:  # the pointer in state/ approves versions of this store
        pointed = local
    else:
        pointed = chain[-1].manifest_version if chain else None
    if published.has_pointer and known and (
        pointed is None or pointed < known[-1].manifest_version
    ):
        raise ManifestRollback("the store's latest.json is missing or older than the local record")
    return chain, known, pointed


def check_pointer(target: ManifestStore, chain: list[Manifest]) -> None:
    """Raise if the pointer names a missing or different manifest."""
    approved = target.latest_approved_version()
    if approved is None:
        return  # nothing published, or interrupted before the first pointer
    if approved not in [m.manifest_version for m in chain]:
        raise ManifestRollback(f"manifest v{approved} is missing from {target.manifest_dir}")
    target.read_latest_manifest()


def _next_version(chain: list[Manifest], objects: dict[str, StoreObject], data: str) -> int:
    """Return a number above every manifest and every folder below ``data``."""
    used = [chain[-1].manifest_version] if chain else [0]
    for path in objects:
        match = re.match(r"v([0-9]+)/", path.removeprefix(data))
        if match:
            used.append(int(match[1]))
    return max(used) + 1


# ---------------------------------------------------------------------------
# Source files
# ---------------------------------------------------------------------------


def scan_source(source: Path) -> Scan:
    """List every file in ``source`` without following links."""
    scan = Scan()

    def visit(folder: Path, prefix: str) -> None:
        with os.scandir(folder) as found:
            entries = sorted(found, key=lambda e: e.name)
        for entry in entries:
            rel_path = prefix + entry.name
            try:
                link = is_link(entry.stat(follow_symlinks=False))
            except FileNotFoundError:
                continue  # removed since the folder was listed
            if link:
                scan.links.append(rel_path)
            elif entry.is_dir(follow_symlinks=False):
                try:
                    visit(Path(entry.path), f"{rel_path}/")
                except OSError:
                    scan.unreadable.append(rel_path)
            elif entry.is_file(follow_symlinks=False):
                scan.files[rel_path] = Path(entry.path)

    visit(long_path(source), "")
    return scan


def _check_force_file(
    force_file: str | None, scan: Scan, entries: dict[str, ManifestEntry]
) -> str | None:
    """Return the path to copy again, once the source is known to be healthy."""
    if force_file is None:
        return None
    rel_path = force_file.replace("\\", "/")
    if rel_path not in scan.files:
        raise BackupError(f"--force-file: no such file in the source: {rel_path}")
    if rel_path in entries:
        try:
            actual = fingerprint_file(scan.files[rel_path]).sha256
        except UnstableFileError as exc:
            raise BackupError(f"--force-file: {rel_path} is changing: {exc}") from exc
        if actual != entries[rel_path].sha256:
            raise BackupError(
                f"--force-file: {rel_path} no longer matches its recorded hash, so the source "
                "may be damaged. If you edited it, run backup without --force-file"
            )
    return rel_path


class _FileProblem(Exception):
    """One file could not be backed up; the others can."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def _stage(path: Path, staged: Path, rel_path: str) -> Fingerprint:
    """Copy ``path`` to ``staged`` and fingerprint the copy.

    The copy must hash to the bytes read from the source, and the source must
    not change while it is read.
    """
    for attempt in range(COPY_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY)
        digest = hashlib.sha256()
        try:
            before = path.stat()
            src = open(path, "rb")
        except PermissionError as exc:
            raise _FileProblem(PERMISSION_DENIED, "cannot be read") from exc
        except OSError:
            continue  # removed or replaced since the scan
        with src, open(staged, "wb") as dst:
            while True:
                try:
                    block = src.read(BLOCK_SIZE)
                except PermissionError as exc:
                    raise _FileProblem(
                        PERMISSION_DENIED, "cannot be read; another program may be using it"
                    ) from exc
                except OSError as exc:
                    raise _FileProblem(NOT_VERIFIED, f"read error: {exc}") from exc
                if not block:
                    break
                digest.update(block)
                dst.write(block)
        try:
            after = path.stat()
        except OSError:
            continue
        if stat_signature(before) != stat_signature(after):
            continue
        fp = fingerprint_file(staged)
        if fp.sha256 == digest.hexdigest() and fp.size == before.st_size:
            return replace(fp, path=rel_path, mtime_ns=before.st_mtime_ns)
    raise _FileProblem(UNSTABLE_FILE, "kept changing while it was read")


# ---------------------------------------------------------------------------
# Store copies
# ---------------------------------------------------------------------------


def _copy_is_present(entry: ManifestEntry, objects: dict[str, StoreObject]) -> bool:
    """Check the recorded copy by size and version, without reading it.

    Damage that changes neither is found by the L2 and L3 checks.
    """
    for replica in entry.replicas:
        obj = objects.get(replica["key"])
        if obj and (obj.size, obj.version_id) == (replica["size"], replica["version_id"]):
            return True
    return False


def _store_file(store: Store, key: str, staged: Path, fp: Fingerprint) -> dict[str, Any]:
    """Copy ``staged`` to the store, read it back and return its replica record."""
    stored = store.put(key, staged)
    digest = hashlib.sha256()
    for block in store.iter_blocks(key, stored.version_id):
        digest.update(block)
    if store.head(key) != stored or stored.size != fp.size or digest.hexdigest() != fp.sha256:
        raise StoreError(f"commit check failed: the stored copy differs: {key}")
    return {
        "store": store.kind,
        "key": key,
        "version_id": stored.version_id,
        "size": stored.size,
    }


def _dataset_id_from_source(source: Path) -> str:
    """Derive a dataset id from a source folder name."""
    name = re.sub(r"[^a-z0-9]", "-", source.name.lower()).lstrip("-")
    return name[:63].rstrip("-") or "dataset"


def _entry_to_fingerprint(entry: ManifestEntry) -> Fingerprint:
    """Convert a ManifestEntry back to a Fingerprint."""
    return Fingerprint(
        path=entry.path,
        size=entry.size,
        mtime_ns=entry.mtime_ns,
        sha256=entry.sha256,
        chunks=[Chunk(c["offset"], c["length"], c["sha256"]) for c in entry.chunks],
        chunking_algorithm=entry.chunking_algorithm,
        fallback_reason=entry.fallback_reason,
        chunking_version=entry.chunking_version,
        min_size=entry.min_size,
        avg_size=entry.avg_size,
        max_size=entry.max_size,
    )
