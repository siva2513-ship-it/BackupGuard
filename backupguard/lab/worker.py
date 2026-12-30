"""Runs the unchanged ``backupguard`` command while something goes wrong.

    python -m backupguard.lab.worker FAULT FILE verify lab --level L3

Some faults only exist while a check is running, and causing them for real
depends on the computer. Here the storage or the original misbehaves instead:
the verifier is the real one, is told nothing, and must work it out from the
errors it gets. The Lab labels these faults as simulated.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

from .. import cli, verify
from ..storage import LocalDirStore

PERMISSION_DENIED = "permission_denied"
INTERRUPTED = "interrupted"
SOURCE_CHANGING = "source_changing"
SIMULATED = {
    PERMISSION_DENIED: "Storage refuses to let one file be read",
    INTERRUPTED: "The check is killed part-way",
    SOURCE_CHANGING: "The original keeps changing while it is checked",
}
KILLED = 137  # not one of BackupGuard's own exit codes (0 to 3)


class _FaultyStore(LocalDirStore):
    fault = file = ""

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        if relative_path != self.file:
            yield from super().iter_blocks(relative_path, version_id)
        elif self.fault == PERMISSION_DENIED:
            with self._access(relative_path):
                raise PermissionError(13, "access refused (simulated by the Lab)")
        else:
            block = next(super().iter_blocks(relative_path, version_id))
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
    fault, file, *command = argv
    if fault not in SIMULATED:
        raise SystemExit(f"unknown fault: {fault}")
    if fault == SOURCE_CHANGING:
        _keep_changing(file)
    else:
        _FaultyStore.fault, _FaultyStore.file = fault, file
        verify.open_store = _FaultyStore
    return cli.main(command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
