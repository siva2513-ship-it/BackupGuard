"""Verify command: L3 deep check (FR-07, ARCHITECTURE.md section 6.5).

Reads every backed-up file completely and compares it with the approved
manifest, so damage that keeps the size and time is found too. Also compares
the manifest with the source, so the report answers two questions: are the
stored copies intact, and do they cover what is in the source now?

Never writes to the source or the store. A damaged copy is not deleted or
repaired: the report gives the ``backup --force-file`` command that stores a
fresh copy under a new version.

Exit codes: 0 no problem found, 1 damage, 2 could not check, 3 trust failure.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import secrets
import stat
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .backup import (
    STATE_DIR,
    BackupError,
    check_pointer,
    check_trust,
    open_manifests,
    read_record,
    report,
    scan_source,
)
from .config import ConfigError, load_signing_key
from .hashing import UnstableFileError, sha256_file, stat_signature
from .manifest import (
    DATASET_ID_PATTERN,
    KeyStore,
    Manifest,
    ManifestEntry,
    ManifestError,
    ManifestStore,
    manifest_hash,
)
from .status import (
    CONTENT_MISMATCH,
    CORRUPTED,
    MANIFEST_INVALID,
    MISSING,
    NOT_VERIFIED,
    ORPHANED,
    OUTDATED,
    PERMISSION_DENIED,
    SOURCE_DELETED,
    STALE,
    TRUST_FAILURE,
    UNPROTECTED,
    UNREACHABLE,
    UNSTABLE_FILE,
    VERIFIED,
    Finding,
)
from .storage import (
    ObjectNotFound,
    Store,
    StoreError,
    StoreObject,
    StorePermissionDenied,
    StoreUnreachable,
    atomic_write_json,
    long_path,
    open_store,
)

READ_ATTEMPTS = 3
RETRY_DELAY = 0.2  # seconds, doubled after each attempt
MAX_CHUNKS_SHOWN = 5

# Windows errors for a disk that cannot return the data: CRC, seek, sector not
# found, read fault, I/O device error.
_MEDIA_WINERRORS = {23, 25, 27, 30, 1117}

# What the source file looks like compared with the manifest.
SAME, CHANGED, CHANGED_SILENTLY, ABSENT, UNREADABLE, UNSTABLE = (
    "same", "changed", "changed_silently", "absent", "unreadable", "unstable",
)


class _ObjectChanged(Exception):
    """A stored object changed while it was being read."""


@dataclass
class _Reader:
    """Reads stored objects and counts every byte (SYS-07)."""

    store: Store
    bytes_read: int = 0

    def read(self, key: str, chunks: list[dict[str, Any]]) -> tuple[StoreObject, str, list[int]]:
        """Stream an object once.

        Returns its metadata, its SHA-256, and the indexes of the chunks that
        do not match.
        """
        obj = self.store.head(key)
        if obj is None:
            raise ObjectNotFound(f"not found: {key}")
        digest, damaged, size = self.hash_version(key, obj.version_id, chunks)
        if size != obj.size or self.store.head(key) != obj:
            raise _ObjectChanged(f"changed while it was read: {key}")
        return obj, digest, damaged

    def hash_version(
        self, key: str, version_id: str, chunks: list[dict[str, Any]]
    ) -> tuple[str, list[int], int]:
        """Return the SHA-256, the damaged chunks and the size of one version."""
        whole, part = hashlib.sha256(), hashlib.sha256()
        damaged: list[int] = []
        index = offset = 0
        for block in self.store.iter_blocks(key, version_id):
            self.bytes_read += len(block)
            whole.update(block)
            position = 0
            while index < len(chunks) and position < len(block):
                end = chunks[index]["offset"] + chunks[index]["length"] - offset
                part.update(block[position:end])
                position = min(end, len(block))
                if position == end:
                    if part.hexdigest() != chunks[index]["sha256"]:
                        damaged.append(index)
                    part = hashlib.sha256()
                    index += 1
            offset += len(block)
        damaged.extend(range(index, len(chunks)))  # the object ends too early
        return whole.hexdigest(), damaged, offset


def run_verify(args: argparse.Namespace) -> int:
    """Run the ``verify`` command and return its exit code."""
    if args.level != "L3":
        report(NOT_VERIFIED, f"{args.level} is not implemented yet; use --level L3")
        return 2
    try:
        return _verify(args.dataset, args.strict)
    except (BackupError, ConfigError, ManifestError, StoreError, OSError) as exc:
        status = getattr(exc, "status", NOT_VERIFIED)
        report(status, str(exc))
        return 3 if status in TRUST_FAILURE else 2


def _verify(dataset_id: str, strict: bool) -> int:
    if not DATASET_ID_PATTERN.fullmatch(dataset_id):
        raise BackupError(f"invalid dataset id: {dataset_id!r}")
    state_path = Path(STATE_DIR).resolve()
    record = read_record(state_path / "datasets" / f"{dataset_id}.json")
    if record is None or not record["store"]:
        raise BackupError(f"dataset {dataset_id!r} is not known here; run backup first")
    key_id, key_b64 = load_signing_key()
    keystore = KeyStore()
    keystore.add_key(key_id, key_b64)

    started = datetime.now(timezone.utc)
    store = open_store(record["store"])
    info = store.info()
    if not info.reachable or info.store_id != record["store_id"]:
        raise StoreUnreachable(f"the store of this dataset is not at {record['store']}")
    base = f"backups/{dataset_id}"
    published = open_manifests(store, base, keystore, dataset_id)
    state = ManifestStore(state_path / "manifests" / dataset_id, keystore, dataset_id)

    chain, approved, findings = _trusted_chain(published, state)
    if findings and not store.info().reachable:
        raise StoreUnreachable(f"the store was disconnected: {record['store']}")
    if not chain and not findings:
        raise BackupError(f"dataset {dataset_id!r} has no backup yet")
    if chain and approved is None:
        raise BackupError("the first backup was interrupted; run backup again to finish it")
    referenced = {r["key"] for m in chain for f in m.files.values() for r in f.replicas}
    if chain and chain[-1].manifest_version != approved:
        findings.append(
            Finding(
                NOT_VERIFIED,
                reason=f"the backup of version {chain[-1].manifest_version} was interrupted "
                f"before it was approved, so version {approved} was checked",
                suggested_action="Run backup again to finish it",
            )
        )
        chain = [m for m in chain if m.manifest_version <= (approved or 0)]
    reader = _Reader(store)
    coverage: list[Finding] = []  # how the source compares with the manifest
    source = long_path(Path(record["source"]))
    compared = source.is_dir()
    protected = total = 0
    if chain:
        if not compared:
            print(f"backupguard: source not available, not compared: {record['source']!a}")
        copies, coverage, protected = _check_files(reader, chain, record, dataset_id)
        findings += copies
        if compared:
            uncovered, total = _compare_inventory(source, chain[-1])
            coverage += uncovered
        if not any(f.status == UNREACHABLE for f in findings):
            findings += _find_orphans(store, f"{base}/data/", referenced)

    audits = state_path / "audits" / dataset_id
    baseline = chain[-1] if chain else None
    findings = _add_last_verified(findings, audits)
    every = findings + coverage
    code = _exit_code(every)
    if strict and not compared and code == 0:
        code = 2
    compared = compared and baseline is not None
    atomic_write_json(
        audits / f"{started:%Y%m%dT%H%M%S%fZ}-L3-{secrets.token_hex(2)}.json",
        {
            "level": "L3",
            "started": started.isoformat(timespec="seconds"),
            "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "store": record["store"],
            "store_id": info.store_id,
            "manifest_version": baseline.manifest_version if baseline else None,
            "manifest_hash": manifest_hash(baseline) if baseline else None,
            "files_expected": len(baseline.files) if baseline else 0,
            "files_verified": sum(f.is_healthy() for f in findings),
            "source_compared": compared,
            "source_files": total if compared else None,
            "source_files_protected": protected if compared else None,
            "bytes_read": reader.bytes_read,
            "exit_code": code,
            "findings": [asdict(f) for f in every],
        },
    )
    _print_report(findings, coverage, compared, protected, total)
    counts = Counter(f.status for f in every)
    summary = ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
    print(
        f"backupguard: L3 check of {dataset_id} version "
        f"{baseline.manifest_version if baseline else None} on "
        f"{started:%Y-%m-%d %H:%M} UTC: {summary or 'no files'}; "
        f"{reader.bytes_read / 2**20:.1f} MiB read from the store"
    )
    return code


def _trusted_chain(
    published: ManifestStore, state: ManifestStore
) -> tuple[list[Manifest], int | None, list[Finding]]:
    """Return the manifests, the approved version, and any trust problem.

    If the two copies disagree or one is damaged, the problem is reported and
    the good copy is used, the local one first. Nothing is ever re-signed.
    """
    try:
        chain, known, approved = check_trust(published, state)
        if chain and not known:
            print("backupguard: no local record of this dataset; trusting the store's manifests")
        return chain, approved, []
    except (ManifestError, OSError) as exc:
        default = PERMISSION_DENIED if isinstance(exc, PermissionError) else NOT_VERIFIED
        problem = Finding(
            status=getattr(exc, "status", default),
            reason=str(exc),
            suggested_action="Do not run a backup until you know why the manifests differ",
        )
    for copy in (state, published):
        try:
            chain = copy.read_chain()
            check_pointer(copy, chain)
            approved = copy.latest_approved_version()
        except (ManifestError, OSError):
            continue
        if chain and approved is None and (copy is state or not copy.has_pointer):
            # state/ only holds approved manifests, and S3 has no pointer
            approved = chain[-1].manifest_version
        if chain and approved is not None:
            return chain, approved, [problem]
    return [], None, [problem]


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def _check_files(
    reader: _Reader, chain: list[Manifest], record: dict[str, str], dataset_id: str
) -> tuple[list[Finding], list[Finding], int]:
    """Check every file in the newest manifest of ``chain``.

    Returns the findings about the stored copies, those about their originals,
    and how many originals have an intact, up-to-date copy.
    """
    source = long_path(Path(record["source"]))
    findings: list[Finding] = []
    coverage: list[Finding] = []
    protected = 0
    files = chain[-1].files
    for done, (path, entry) in enumerate(files.items()):
        older = [m.files[path] for m in chain[:-1] if path in m.files]
        try:
            results = [_check_copy(reader, entry, replica, older) for replica in entry.replicas]
        except StoreUnreachable as exc:
            reason = f"{exc}; {len(files) - done} of {len(files)} files were not checked"
            findings.append(
                Finding(UNREACHABLE, reason=reason, suggested_action="Reconnect it and run again")
            )
            break
        if not results:
            results = [Finding(NOT_VERIFIED, path, "the manifest records no copy of this file")]
        original = _compare_source(source, entry)
        for result in results:
            if result.is_damaged():
                action = _advice(original, entry, older, record, dataset_id)
                if result.suggested_action:
                    action = f"{result.suggested_action}. {action}"
                result = replace(result, suggested_action=action)
            findings.append(result)
        coverage += _source_finding(path, original, source)
        protected += original == SAME and any(r.is_healthy() for r in results)
    return findings, coverage, protected


def _source_finding(path: str, original: str, source: Path) -> list[Finding]:
    """Say whether the manifest still describes the original."""
    if original == CHANGED:
        return [
            Finding(
                OUTDATED,
                path,
                "the original was edited after this backup",
                suggested_action="If the edit is yours, run a new backup",
            )
        ]
    if original == CHANGED_SILENTLY:
        return [
            Finding(
                OUTDATED,
                path,
                "source_changed_silently: the original changed but its size and time did not",
                suggested_action="Inspect the original before you back it up again; "
                "it may be the damaged copy",
            )
        ]
    if original == UNREADABLE:
        return [
            Finding(
                NOT_VERIFIED,
                path,
                "the original could not be read, so it was not compared",
                suggested_action="Close programs that use it and check again",
            )
        ]
    if original == UNSTABLE:
        return [
            Finding(
                UNSTABLE_FILE,
                path,
                "the original kept changing while it was read, so it was not compared",
                suggested_action="Check again when nothing is writing to it",
            )
        ]
    if original == ABSENT and source.is_dir():
        return [Finding(SOURCE_DELETED, path, "not in the source now; the backup is kept")]
    return []


def _compare_inventory(source: Path, manifest: Manifest) -> tuple[list[Finding], int]:
    """Report source files the manifest does not cover, and count all of them."""
    try:
        scan = scan_source(source)
    except OSError as exc:
        return [Finding(NOT_VERIFIED, reason=f"the source folder could not be listed: {exc}")], 0
    unreadable = [
        Finding(PERMISSION_DENIED, folder, "this source folder cannot be read")
        for folder in scan.unreadable
    ]
    unprotected = [
        Finding(
            UNPROTECTED,
            path,
            "in the source but not in the backup",
            suggested_action="Run a new backup",
        )
        for path in scan.files
        if path not in manifest.files
    ]
    return unreadable + unprotected, len(scan.files)


def _find_orphans(store: Store, prefix: str, referenced: set[str]) -> list[Finding]:
    """Report stored files that no manifest mentions, such as interrupted copies."""
    try:
        return [
            Finding(ORPHANED, obj.path, "left by an interrupted backup or added by something else")
            for obj in store.list(prefix)
            if obj.path not in referenced
        ]
    except StoreError as exc:
        return [Finding(exc.status, reason=f"the stored files could not be listed: {exc}")]


def _check_copy(
    reader: _Reader, entry: ManifestEntry, replica: dict[str, Any], older: list[ManifestEntry]
) -> Finding:
    """Read one stored copy and classify it (ARCHITECTURE.md section 6.2)."""
    before = reader.bytes_read
    observed: str | None = None

    def result(status: str, reason: str | None = None, **details: Any) -> Finding:
        return Finding(
            status,
            entry.path,
            reason,
            bytes_read=reader.bytes_read - before,
            key=replica["key"],
            expected_version_id=replica["version_id"],
            observed_version_id=observed,
            **details,
        )

    error: Exception | None = None
    for attempt in range(READ_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY * 2 ** (attempt - 1))
        try:
            obj, digest, damaged = reader.read(replica["key"], entry.chunks)
            break
        except ObjectNotFound:
            note = _recorded_version(reader, entry, replica)
            return result(MISSING, "the stored copy is gone", suggested_action=note)
        except StorePermissionDenied as exc:
            return result(PERMISSION_DENIED, str(exc))
        except (_ObjectChanged, StoreError) as exc:
            error = exc
    else:
        if isinstance(error, StoreUnreachable):
            raise error
        if isinstance(error, _ObjectChanged):
            return result(UNSTABLE_FILE, str(error))
        if _is_media_error(error):
            return result(CORRUPTED, f"unreadable_media: {error}")
        return result(NOT_VERIFIED, str(error))

    observed = obj.version_id
    rewritten = observed != replica["version_id"]
    note = _recorded_version(reader, entry, replica) if rewritten else None
    if digest == entry.sha256 and damaged:
        return result(MANIFEST_INVALID, "the file hash matches but the recorded chunk hashes do not")
    if digest == entry.sha256:
        reason = "rewritten with the same content" if rewritten else None
        return result(VERIFIED, f"{reason}. {note}" if note else reason)
    if digest in [e.sha256 for e in older]:
        reason = "the store holds an older version of this file"
        return result(STALE, reason, suggested_action=note)
    reasons = []
    if damaged:
        reasons.append(f"{len(damaged)} of {len(entry.chunks)} chunks damaged")
    if obj.size != entry.size:
        reasons.append(f"size is {obj.size} bytes instead of {entry.size}")
    ranges = [
        f"{c['offset']}-{c['offset'] + c['length'] - 1}" for c in (entry.chunks[i] for i in damaged)
    ]
    return result(
        CONTENT_MISMATCH if rewritten else CORRUPTED,
        ", ".join(reasons),
        chunk_id=",".join(map(str, damaged)) or None,
        byte_range=",".join(ranges) or None,
        suggested_action=note,
    )


def _recorded_version(
    reader: _Reader, entry: ManifestEntry, replica: dict[str, Any]
) -> str | None:
    """Say whether the version named in the manifest can still be recovered.

    Only S3 keeps a version after the object is replaced or deleted.
    """
    if not reader.store.keeps_versions:
        return None
    name = f"The recorded version {replica['version_id']}"
    try:
        digest, _, _ = reader.hash_version(replica["key"], replica["version_id"], entry.chunks)
    except StoreUnreachable:
        raise
    except ObjectNotFound:
        return f"{name} is no longer in the bucket"
    except StoreError:
        return f"{name} could not be read"
    if digest == entry.sha256:
        return f"{name} is still in the bucket and intact"
    return f"{name} is damaged too"


def _is_media_error(error: Exception | None) -> bool:
    cause = error.__cause__ if error else None
    return isinstance(cause, OSError) and (
        cause.errno == errno.EIO or getattr(cause, "winerror", None) in _MEDIA_WINERRORS
    )


def _compare_source(source: Path, entry: ManifestEntry) -> str:
    """Compare the original with the manifest, reading it if it looks unchanged."""
    path = source / entry.path
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return ABSENT
        if st.st_size != entry.size:
            return CHANGED
        for _ in range(READ_ATTEMPTS):
            digest = sha256_file(path)
            before, st = st, path.lstat()
            if stat_signature(before) == stat_signature(st):
                break
        else:
            return UNSTABLE
        if digest == entry.sha256:
            return SAME
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT
    except (OSError, UnstableFileError):
        return UNREADABLE
    unchanged = (st.st_size, st.st_mtime_ns) == (entry.size, entry.mtime_ns)
    return CHANGED_SILENTLY if unchanged else CHANGED


def _advice(
    original: str,
    entry: ManifestEntry,
    older: list[ManifestEntry],
    record: dict[str, str],
    dataset_id: str,
) -> str:
    """Say how to get a good copy back into the backup."""
    if original == SAME:
        return (
            "Your original is healthy. Store a fresh copy with: "
            f'python -m backupguard backup "{record["source"]}" "{record["store"]}" '
            f'--dataset {dataset_id} --force-file "{entry.path}"'
        )
    if original == CHANGED:
        return "Your original was edited after this backup. If the edit is yours, run a new backup"
    if original == CHANGED_SILENTLY:
        return "Your original does not match either. Do not back it up before inspecting it"
    if original in (UNREADABLE, UNSTABLE):
        return "Your original could not be read. Close programs that use it and check again"
    current = {replica["key"] for replica in entry.replicas}
    keys = [r["key"] for e in reversed(older) for r in e.replicas if r["key"] not in current]
    earlier = f". An earlier version is stored at {keys[0]}" if keys else ""
    return f"Your original is not available. Look for another copy of this file{earlier}"


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


def _exit_code(findings: list[Finding]) -> int:
    """Return the code of the worst finding (ARCHITECTURE.md section 13.2)."""
    if any(f.is_trust_failure() for f in findings):
        return 3
    if any(f.is_damaged() for f in findings):
        return 1
    return 2 if any(f.is_could_not_check() for f in findings) else 0


def _add_last_verified(findings: list[Finding], audits: Path) -> list[Finding]:
    """Add the time each damaged copy was last intact, from earlier audits.

    A fresh copy of a file has a new key, so copies are never mixed up.
    """
    wanted = {f.key for f in findings if f.key and not f.is_healthy()}
    times: dict[str, str] = {}
    folder = long_path(audits)
    for path in sorted(folder.glob("*.json"), reverse=True) if folder.is_dir() else []:
        if wanted <= times.keys():
            break
        try:
            audit = json.loads(path.read_text(encoding="utf-8"))
            for f in audit["findings"]:
                if f["status"] == VERIFIED and f["key"] in wanted:
                    times.setdefault(f["key"], audit["started"])
        except (OSError, ValueError, KeyError, TypeError):
            continue  # a damaged log must not stop the check
    return [
        replace(f, last_verified=times.get(f.key)) if f.key in wanted else f for f in findings
    ]


def _print_report(
    copies: list[Finding], coverage: list[Finding], compared: bool, protected: int, total: int
) -> None:
    def show(text: str) -> None:
        # File names may contain characters the console cannot show.
        print(text.encode("ascii", "backslashreplace").decode())

    for f in copies + coverage:
        if f.is_healthy() and not f.reason:
            continue
        show(f"{f.status}: {f.file or 'backup records'}: {f.reason}")
        if f.chunk_id and f.byte_range:
            damaged = list(zip(f.chunk_id.split(","), f.byte_range.split(",")))
            for chunk, span in damaged[:MAX_CHUNKS_SHOWN]:
                show(f"    chunk {chunk}: bytes {span}")
            if len(damaged) > MAX_CHUNKS_SHOWN:
                show(f"    and {len(damaged) - MAX_CHUNKS_SHOWN} more chunks")
        if f in copies and f.file and f.is_damaged():
            show(f"    last intact: {f.last_verified or 'no earlier check found it intact'}")
            show("    Do not delete your original or other copies.")
        if f.suggested_action:
            show(f"    {f.suggested_action}")

    if any(f.is_damaged() or f.is_trust_failure() for f in copies):
        integrity = "PROBLEMS FOUND"
    else:
        integrity = "NOT FULLY CHECKED" if any(f.is_could_not_check() for f in copies) else "INTACT"
    unknown = any(f.is_could_not_check() for f in coverage + copies)
    if any(f.is_damaged() for f in coverage) or (compared and protected < total and not unknown):
        covered = "INCOMPLETE"
    else:
        covered = "NOT FULLY COMPARED" if unknown or not compared else "COMPLETE"
    if compared:
        covered += f" ({protected} of {total} source files have an intact, up-to-date copy)"
    show(f"Stored copies:   {integrity}")
    show(f"Source coverage: {covered}")
    show("Restore:         NOT TESTED")
