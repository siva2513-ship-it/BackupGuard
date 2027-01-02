"""Runs the unchanged ``backupguard`` command and reports how far it is.

    python -m backupguard.lab.worker [--simulate FAULT FILE] [--options FILE] verify lab --level L3

The stores and file readers it uses are wrapped to count the bytes that really
pass through, and L3's own finding for each file is passed on as soon as L3 has
made it. None of this changes what the command does or decides.

``--simulate`` is for faults that only exist while a check is running, where
causing them for real depends on the computer. The storage or the original then
misbehaves: the verifier is the real one, is told nothing, and must work it out
from the errors it gets. The Lab labels these faults as simulated.

``--options`` names a JSON file with what the Lab chose: the files of the
source to use, how many parts to upload at once, and a cloud fault
(``cloud_store.py``).
"""

from __future__ import annotations

import builtins
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psutil

from .. import backup, cli, hashing, storage, verify
from ..storage import LocalDirStore, Store, is_link, long_path

PREFIX = "lab-progress: "
REPORT_SECONDS = 0.1

PERMISSION_DENIED = "permission_denied"
INTERRUPTED = "interrupted"
SOURCE_CHANGING = "source_changing"
SIMULATED = {
    PERMISSION_DENIED: "Storage refuses to let one file be read",
    INTERRUPTED: "The check is killed part-way",
    SOURCE_CHANGING: "The original keeps changing while it is checked",
}
# Not BackupGuard's own exit codes (0 to 3)
STOPPED = 130
KILLED = 137

# What is being done with the bytes. A backup passes every file through the
# first five; a check reads the stored copy and then the original.
READ, CHUNK, HASH, STORE, READ_BACK = "read", "chunk", "hash", "store", "read_back"
SIGN = "sign"
STORED, ORIGINAL = "stored", "original"


class Stopped(BaseException):
    """The Lab asked this process to stop."""


# Reporting progress


class _Reporter:
    def __init__(self) -> None:
        self.bytes = self.files = 0
        self.offsets: dict[str, int] = {}
        self.findings: list[dict[str, Any]] = []
        self.phase: str | None = None
        self.phases: dict[str, int] = {}
        self.uploaded = self.downloaded = self.retries = 0
        self.requests: dict[str, int] = {}
        self.stopping = threading.Event()
        self._lock = threading.Lock()  # parts are uploaded by several threads
        self._last = time.perf_counter()

    def add(self, phase: str, count: int, counted: bool = True) -> None:
        """Count bytes. ``counted`` ones are also in the total of the step."""
        with self._lock:
            self.phase = phase
            self.phases[phase] = self.phases.get(phase, 0) + count
            if counted:
                self.bytes += count
        self.send_if_due()

    def send_if_due(self) -> None:
        if self.stopping.is_set():
            raise Stopped
        if time.perf_counter() - self._last >= REPORT_SECONDS:
            self.send()

    def send(self) -> None:
        with self._lock:
            message = {
                "bytes": self.bytes, "files": self.files, "offsets": self.offsets,
                "findings": self.findings, "phase": self.phase, "phases": self.phases,
                "uploaded": self.uploaded, "downloaded": self.downloaded,
                "requests": self.requests, "retries": self.retries,
            }
            text = json.dumps(message)
            self.offsets, self.findings = {}, []
            self._last = time.perf_counter()
        _write(text)


def _write(text: str) -> None:
    print(PREFIX + text, flush=True)


reporter = _Reporter()


class WatchedFile:
    """An open file that counts the bytes read from it."""

    def __init__(self, file: Any, phase: str, counted: bool = True) -> None:
        self._file, self._phase, self._counted = file, phase, counted

    def read(self, size: int = -1) -> bytes:
        block = self._file.read(size)
        reporter.add(self._phase, len(block), self._counted)
        return block

    def __getattr__(self, name: str) -> Any:
        return getattr(self._file, name)

    def __enter__(self) -> "WatchedFile":
        return self

    def __exit__(self, *_error: object) -> None:
        self._file.close()


def _watched_open(phase: str, counted: bool = True) -> Callable[..., Any]:
    """Return an ``open()`` whose files count what is read, but not what is written."""

    def watched(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        file = builtins.open(path, mode, *args, **kwargs)
        return WatchedFile(file, phase, counted) if mode == "rb" else file

    return watched


class _WatchedStore(LocalDirStore):
    """Counts the bytes of each stored copy as they are read or written."""

    backing_up = False

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        offset = 0
        for block in super().iter_blocks(relative_path, version_id):
            offset += len(block)
            if self.backing_up:
                reporter.add(READ_BACK, len(block), False)
            else:
                reporter.offsets[relative_path] = offset
                reporter.add(STORED, len(block))
            yield block

    def put(self, relative_path: str, local_file: Path) -> Any:
        # LocalDirStore finds this name before the built-in open().
        storage.open = _watched_open(STORE, False)
        try:
            return super().put(relative_path, local_file)
        finally:
            del storage.open


def _open_watched(location: str, cloud_fault: dict[str, Any] | None, options: dict) -> Store:
    if not location.startswith("s3://"):
        return _WatchedStore(location)
    from .cloud_store import WatchedS3Store  # boto3 is slow to load and only needed here

    bucket, _, prefix = location[len("s3://"):].partition("/")
    store = WatchedS3Store(bucket, prefix, reporter, cloud_fault)
    store.backing_up = _WatchedStore.backing_up
    if threads := options.get("upload_threads"):
        store.upload_threads = threads
    return store


def _watch_verify() -> None:
    hashing.open = _watched_open(ORIGINAL)  # used by sha256_file()
    check_copy = verify._check_copy

    def check_and_report(*args: Any) -> Any:
        finding = check_copy(*args)
        reporter.files += 1
        reporter.findings.append({
            name: getattr(finding, name)
            for name in ("file", "key", "status", "chunk_id", "observed_version_id")
        })
        reporter.send_if_due()
        return finding

    verify._check_copy = check_and_report


def _watch_backup() -> None:
    _WatchedStore.backing_up = True
    backup.open = _watched_open(READ, False)
    hashing.open = _watched_open(HASH, False)
    store_file, sign, find_chunks = backup._store_file, backup.build_manifest, hashing.fastcdc

    def store_and_report(store: Any, key: str, staged: Path, fp: Any) -> Any:
        replica = store_file(store, key, staged, fp)
        reporter.files += 1
        reporter.bytes += fp.size
        reporter.send_if_due()
        return replica

    def sign_and_report(**kwargs: Any) -> Any:
        reporter.add(SIGN, 0)
        reporter.send()
        return sign(**kwargs)

    def chunk_and_report(*args: Any) -> Iterator[Any]:
        for chunk in find_chunks(*args):
            reporter.add(CHUNK, chunk.length, False)
            yield chunk

    backup._store_file, backup.build_manifest = store_and_report, sign_and_report
    if find_chunks is not None:
        hashing.fastcdc = chunk_and_report


def _use_only(names: list[str]) -> None:
    """Make the chosen files the whole source, without looking at the others."""

    def scan(source: Path) -> backup.Scan:
        found, folder = backup.Scan(), long_path(source)
        for name in names:
            path = folder / name
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue
            if is_link(st):
                found.links.append(name)
            else:
                found.files[name] = path
        return found

    backup.scan_source = verify.scan_source = scan


def _stop_when_asked() -> None:
    """Stop when the Lab closes this process's input, or has itself ended."""

    def wait() -> None:
        # Not sys.stdin: Python crashes if a thread still waits in it at the end.
        while os.read(0, 1):
            pass
        reporter.stopping.set()

    threading.Thread(target=wait, daemon=True).start()


def _peak_memory() -> int:
    memory = psutil.Process().memory_info()
    if hasattr(memory, "peak_wset"):  # Windows
        return memory.peak_wset
    try:  # Linux
        match = re.search(r"VmHWM:\s+(\d+) kB", Path("/proc/self/status").read_text())
        return int(match.group(1)) * 1024
    except (OSError, AttributeError):
        return memory.rss


# Simulated faults


def kill_now(read: int) -> None:
    reporter.send()
    print(f"lab: killing the check after {read} bytes of this file", flush=True)
    os._exit(KILLED)  # at once, with no clean-up


class _FaultyStore(_WatchedStore):
    fault = file = ""

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        if relative_path != self.file:
            yield from super().iter_blocks(relative_path, version_id)
        elif self.fault == PERMISSION_DENIED:
            with self._access(relative_path):
                raise PermissionError(13, "access refused (simulated by the Lab)")
        else:
            kill_now(len(next(super().iter_blocks(relative_path, version_id))))


def _keep_changing(file: str) -> None:
    """Really edit the original each time the verifier has finished reading it."""
    real = verify.sha256_file

    def read_then_change(path: Path) -> str:
        digest = real(path)
        if path.as_posix().endswith("/" + file):
            before = os.stat(path)
            with open(path, "r+b") as f:
                first = f.read(1)
                f.seek(0)
                f.write(bytes([first[0] ^ 1]))
            # A whole second, so the change shows on any file system.
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
        return digest

    verify.sha256_file = read_then_change


@contextmanager
def _final_report() -> Iterator[None]:
    try:
        yield
    finally:
        reporter.send()
        _write(json.dumps({"cpu_seconds": time.process_time(), "peak_memory": _peak_memory()}))


def main(argv: list[str]) -> int:
    fault = file = None
    options: dict[str, Any] = {}
    if argv and argv[0] == "--simulate":
        _, fault, file, *argv = argv
        if fault not in SIMULATED:
            raise SystemExit(f"unknown fault: {fault}")
    if argv and argv[0] == "--options":
        _, path, *argv = argv
        options = json.loads(Path(path).read_text(encoding="utf-8"))
    if argv[0] == "backup":
        _watch_backup()
    else:
        _watch_verify()
    if options.get("only") is not None:
        _use_only(options["only"])
    if options.get("stoppable"):
        _stop_when_asked()

    cloud_fault = options.get("cloud_fault")
    if fault == SOURCE_CHANGING:
        _keep_changing(file)
    elif fault:
        cloud_fault = {"kind": fault, "key": file}
    backup.open_store = verify.open_store = lambda where: _open_watched(where, cloud_fault, options)
    if fault in (PERMISSION_DENIED, INTERRUPTED):
        _FaultyStore.fault, _FaultyStore.file = fault, file
        in_cloud = verify.open_store
        verify.open_store = lambda where: (
            in_cloud(where) if where.startswith("s3://") else _FaultyStore(where)
        )
    with _final_report():
        try:
            return cli.main(argv)
        except Stopped:
            print("lab: stopped", flush=True)
            return STOPPED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
