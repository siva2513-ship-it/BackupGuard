"""Runs the unchanged ``backupguard`` command and reports how far it is.

    python -m backupguard.lab.worker [--simulate FAULT FILE] verify lab --level L3

The store and the file reader it uses are wrapped to count the bytes that
really pass through, and L3's own finding for each file is passed on as soon as
L3 has made it. None of this changes what the command does or decides.

``--simulate`` is for faults that only exist while a check is running, where
causing them for real depends on the computer. The storage or the original then
misbehaves: the verifier is the real one, is told nothing, and must work it out
from the errors it gets. The Lab labels these faults as simulated.
"""

from __future__ import annotations

import builtins
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psutil

from .. import backup, cli, hashing, verify
from ..storage import LocalDirStore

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
KILLED = 137  # not one of BackupGuard's own exit codes (0 to 3)


# Reporting progress


class _Reporter:
    def __init__(self) -> None:
        self.bytes = self.files = 0
        self.offsets: dict[str, int] = {}
        self.findings: list[dict[str, Any]] = []
        self._last = time.perf_counter()

    def add(self, count: int) -> None:
        self.bytes += count
        self.send_if_due()

    def send_if_due(self) -> None:
        if time.perf_counter() - self._last >= REPORT_SECONDS:
            self.send()

    def send(self) -> None:
        _write({"bytes": self.bytes, "files": self.files, "offsets": self.offsets,
                "findings": self.findings})
        self.offsets, self.findings = {}, []
        self._last = time.perf_counter()


def _write(message: dict[str, Any]) -> None:
    print(PREFIX + json.dumps(message), flush=True)


_reporter = _Reporter()


class _WatchedStore(LocalDirStore):
    """Counts the bytes of each stored copy as they are read."""

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        offset = 0
        for block in super().iter_blocks(relative_path, version_id):
            offset += len(block)
            _reporter.offsets[relative_path] = offset
            _reporter.add(len(block))
            yield block


class _WatchedFile:
    """An open original that counts the bytes read from it."""

    def __init__(self, file: Any) -> None:
        self._file = file

    def read(self, size: int = -1) -> bytes:
        block = self._file.read(size)
        _reporter.add(len(block))
        return block

    def __getattr__(self, name: str) -> Any:
        return getattr(self._file, name)

    def __enter__(self) -> "_WatchedFile":
        return self

    def __exit__(self, *_error: object) -> None:
        self._file.close()


def _watch_verify() -> None:
    verify.open_store = _WatchedStore
    # sha256_file() finds this name before the built-in open().
    hashing.open = lambda *args: _WatchedFile(builtins.open(*args))
    check_copy = verify._check_copy

    def check_and_report(*args: Any) -> Any:
        finding = check_copy(*args)
        _reporter.files += 1
        _reporter.findings.append({
            name: getattr(finding, name)
            for name in ("file", "key", "status", "chunk_id", "observed_version_id")
        })
        _reporter.send_if_due()
        return finding

    verify._check_copy = check_and_report


def _watch_backup() -> None:
    store_file = backup._store_file

    def store_and_report(store: Any, key: str, staged: Path, fp: Any) -> Any:
        replica = store_file(store, key, staged, fp)
        _reporter.files += 1
        _reporter.add(fp.size)
        return replica

    backup._store_file = store_and_report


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


class _FaultyStore(_WatchedStore):
    fault = file = ""

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        if relative_path != self.file:
            yield from super().iter_blocks(relative_path, version_id)
        elif self.fault == PERMISSION_DENIED:
            with self._access(relative_path):
                raise PermissionError(13, "access refused (simulated by the Lab)")
        else:
            block = next(super().iter_blocks(relative_path, version_id))
            _reporter.send()
            print(f"lab: killing the check after {len(block)} bytes of this file", flush=True)
            os._exit(KILLED)  # at once, with no clean-up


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


def main(argv: list[str]) -> int:
    fault = file = None
    if argv and argv[0] == "--simulate":
        _, fault, file, *argv = argv
        if fault not in SIMULATED:
            raise SystemExit(f"unknown fault: {fault}")
    if argv[0] == "backup":
        _watch_backup()
    else:
        _watch_verify()
    if fault == SOURCE_CHANGING:
        _keep_changing(file)
    elif fault:
        _FaultyStore.fault, _FaultyStore.file = fault, file
        verify.open_store = _FaultyStore
    try:
        return cli.main(argv)
    finally:
        _reporter.send()
        _write({"cpu_seconds": time.process_time(), "peak_memory": _peak_memory()})


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
