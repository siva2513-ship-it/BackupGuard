"""Verify command: L3 deep check (FR-07, ARCHITECTURE.md section 6.5).

Reads every backed-up file completely and compares it with the signed
manifest, so damage that keeps the size and time is found too. Also re-hashes
the source, to tell whether the original can replace a damaged copy.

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

from .backup import STATE_DIR, BackupError, check_pointer, check_trust, read_record, report
from .config import ConfigError, load_signing_key
from .hashing import BLOCK_SIZE, UnstableFileError, sha256_file
from .manifest import (
    DATASET_ID_PATTERN,
    KeyStore,
    Manifest,
    ManifestEntry,
    ManifestError,
    ManifestStore,
)
from .status import (
    CONTENT_MISMATCH,
    CORRUPTED,
    MISSING,
    NOT_VERIFIED,
    OUTDATED,
    PERMISSION_DENIED,
    STALE,
    TRUST_FAILURE,
    UNREACHABLE,
    UNSTABLE_FILE,
    VERIFIED,
    Finding,
)
from .storage import (
    LocalDirStore,
    ObjectNotFound,
    Store,
    StoreError,
    StoreObject,
    StorePermissionDenied,
    StoreUnreachable,
    atomic_write_json,
    long_path,
)

READ_ATTEMPTS = 3
RETRY_DELAY = 0.2  # seconds, doubled after each attempt
MAX_CHUNKS_SHOWN = 5

# Windows errors for a disk that cannot return the data: CRC, seek, sector not
# found, read fault, I/O device error.
_MEDIA_WINERRORS = {23, 25, 27, 30, 1117}

# What the source file looks like compared with the manifest.
SAME, CHANGED, CHANGED_SILENTLY, ABSENT, UNREADABLE = (
    "same", "changed", "changed_silently", "absent", "unreadable",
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
        whole, part = hashlib.sha256(), hashlib.sha256()
        damaged: list[int] = []
        index = 0
        for offset in range(0, obj.size, BLOCK_SIZE):
            block = self.store.get_range(key, offset, BLOCK_SIZE)
            self.bytes_read += len(block)
            if len(block) != min(BLOCK_SIZE, obj.size - offset):
                raise _ObjectChanged(f"changed while it was read: {key}")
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
        damaged.extend(range(index, len(chunks)))  # the object ends too early
        if self.store.head(key) != obj:
            raise _ObjectChanged(f"changed while it was read: {key}")
        return obj, whole.hexdigest(), damaged


def run_verify(args: argparse.Namespace) -> int:
    """Run the ``verify`` command and return its exit code."""
    if args.level != "L3":
        report(NOT_VERIFIED, f"{args.level} is not implemented yet; use --level L3")
        return 2
    try:
        return _verify(args.dataset)
    except (BackupError, ConfigError, ManifestError, StoreError, OSError) as exc:
        status = getattr(exc, "status", NOT_VERIFIED)
        report(status, str(exc))
        return 3 if status in TRUST_FAILURE else 2


def _verify(dataset_id: str) -> int:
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
    store = LocalDirStore(record["store"])
    info = store.info()
    if not info.reachable or info.store_id != record["store_id"]:
        raise StoreUnreachable(f"the store of this dataset is not at {record['store']}")
    base = f"backups/{dataset_id}"
    store.head(f"{base}/manifests/latest.json")  # refuses links before the folder is used
    published = ManifestStore(Path(record["store"], base, "manifests"), keystore, dataset_id)
    state = ManifestStore(state_path / "manifests" / dataset_id, keystore, dataset_id)

    chain, findings = _trusted_chain(published, state)
    if findings and not store.info().reachable:
        raise StoreUnreachable(f"the store was disconnected: {record['store']}")
    if not chain and not findings:
        raise BackupError(f"dataset {dataset_id!r} has no backup yet")
    reader = _Reader(store)
    if chain:
        findings += _check_files(reader, chain, record, dataset_id)

    audits = state_path / "audits" / dataset_id
    findings = _add_last_verified(findings, audits)
    version = chain[-1].manifest_version if chain else None
    _write_audit(audits, started, version, reader.bytes_read, findings)
    _print_report(dataset_id, version, started, reader.bytes_read, findings)
    return _exit_code(findings)


def _trusted_chain(
    published: ManifestStore, state: ManifestStore
) -> tuple[list[Manifest], list[Finding]]:
    """Return the manifests to check against, and any trust problem.

    If the two copies disagree or one is damaged, the problem is reported and
    the good copy is used, the local one first. Nothing is ever re-signed.
    """
    try:
        chain, known, _ = check_trust(published, state)
        if chain and not known:
            print("backupguard: no local record of this dataset; trusting the store's manifests")
        return chain, []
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
        except (ManifestError, OSError):
            continue
        if chain:
            return chain, [problem]
    return [], [problem]


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def _check_files(
    reader: _Reader, chain: list[Manifest], record: dict[str, str], dataset_id: str
) -> list[Finding]:
    source = long_path(Path(record["source"]))
    if not source.is_dir():
        print(f"backupguard: source not available, so it was not compared: {record['source']!a}")
    findings: list[Finding] = []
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
                result = replace(result, suggested_action=action)
            findings.append(result)
        if original == CHANGED_SILENTLY:
            findings.append(
                Finding(
                    OUTDATED,
                    path,
                    "source_changed_silently: the original changed but its size and time did not",
                    suggested_action="Inspect the original before you back it up again; "
                    "it may be the damaged copy",
                )
            )
    return findings


def _check_copy(
    reader: _Reader, entry: ManifestEntry, replica: dict[str, Any], older: list[ManifestEntry]
) -> Finding:
    """Read one stored copy and classify it (ARCHITECTURE.md section 6.2)."""
    before = reader.bytes_read

    def result(status: str, reason: str | None = None, **details: Any) -> Finding:
        return Finding(
            status, entry.path, reason, bytes_read=reader.bytes_read - before, **details
        )

    error: Exception | None = None
    for attempt in range(READ_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY * 2 ** (attempt - 1))
        try:
            obj, digest, damaged = reader.read(replica["key"], entry.chunks)
            break
        except ObjectNotFound:
            return result(MISSING, "the stored copy is gone")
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

    rewritten = obj.version_id != replica["version_id"]
    if digest == entry.sha256:
        return result(VERIFIED, "rewritten with the same content" if rewritten else None)
    if digest in [e.sha256 for e in older]:
        return result(STALE, "the store holds an older version of this file")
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
    )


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
        if sha256_file(path) == entry.sha256:
            return SAME
        st = path.lstat()  # it may have been edited while it was read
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
    if original == UNREADABLE:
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
    """Add the time each problem file was last intact, from earlier audits."""
    wanted = {f.file for f in findings if f.file and not f.is_healthy()}
    times: dict[str, str] = {}
    folder = long_path(audits)
    for path in sorted(folder.glob("*.json"), reverse=True) if folder.is_dir() else []:
        if wanted <= times.keys():
            break
        try:
            audit = json.loads(path.read_text(encoding="utf-8"))
            for f in audit["findings"]:
                if f["status"] == VERIFIED and f["file"] in wanted:
                    times.setdefault(f["file"], audit["started"])
        except (OSError, ValueError, KeyError, TypeError):
            continue  # a damaged log must not stop the check
    return [
        replace(f, last_verified=times.get(f.file)) if f.file in wanted else f for f in findings
    ]


def _write_audit(
    audits: Path, started: datetime, version: int | None, bytes_read: int, findings: list[Finding]
) -> None:
    """Write one audit record. Records are never edited (DR-06)."""
    name = f"{started:%Y%m%dT%H%M%S%fZ}-L3-{secrets.token_hex(2)}.json"
    atomic_write_json(
        audits / name,
        {
            "level": "L3",
            "started": started.isoformat(timespec="seconds"),
            "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "manifest_version": version,
            "bytes_read": bytes_read,
            "exit_code": _exit_code(findings),
            "findings": [asdict(f) for f in findings],
        },
    )


def _print_report(
    dataset_id: str, version: int | None, started: datetime, bytes_read: int, findings: list[Finding]
) -> None:
    def show(text: str) -> None:
        # File names may contain characters the console cannot show.
        print(text.encode("ascii", "backslashreplace").decode())

    for f in findings:
        if f.is_healthy():
            continue
        show(f"{f.status}: {f.file or 'backup records'}: {f.reason}")
        if f.chunk_id and f.byte_range:
            damaged = list(zip(f.chunk_id.split(","), f.byte_range.split(",")))
            for chunk, span in damaged[:MAX_CHUNKS_SHOWN]:
                show(f"    chunk {chunk}: bytes {span}")
            if len(damaged) > MAX_CHUNKS_SHOWN:
                show(f"    and {len(damaged) - MAX_CHUNKS_SHOWN} more chunks")
        if f.file:
            show(f"    last intact: {f.last_verified or 'no earlier check found it intact'}")
        if f.is_damaged() and f.status != OUTDATED:
            show("    Do not delete your original or other copies.")
        if f.suggested_action:
            show(f"    {f.suggested_action}")

    counts = Counter(f.status for f in findings)
    summary = ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
    show(
        f"backupguard: L3 check of {dataset_id} version {version} on "
        f"{started:%Y-%m-%d %H:%M} UTC: {summary or 'no files'}; "
        f"{bytes_read / 2**20:.1f} MiB read from the store"
    )
