"""The computer's own dialog for choosing files or a folder.

    python -m backupguard.lab.picker folder|files

It runs as its own program and prints the choice as JSON. The web page can ask
for the dialog, but only the person at this computer can choose in it, so the
page never names a path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from .sandbox import LabError, Source

WAIT_SECONDS = 600
_open = threading.Lock()


def ask(kind: str) -> Source | None:
    """Show the dialog and return the choice, or None if it was closed."""
    if kind not in ("folder", "files"):
        raise LabError("choose a folder or files")
    if not _open.acquire(blocking=False):
        raise LabError("the dialog is already open; look for it behind the browser")
    try:
        done = subprocess.run(
            [sys.executable, "-m", "backupguard.lab.picker", kind],
            cwd=Path(__file__).resolve().parents[2], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=WAIT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return None
    finally:
        _open.release()
    if done.returncode != 0:
        raise LabError("the dialog could not be opened on this computer; upload the files instead")
    return to_source(json.loads(done.stdout))


def to_source(chosen: list[str]) -> Source | None:
    if not chosen:
        return None
    paths = [Path(os.path.abspath(path)) for path in chosen]
    if len(paths) == 1 and paths[0].is_dir():
        return Source(paths[0])
    folders = {path.parent for path in paths}
    if len(folders) != 1:
        raise LabError("choose files from one folder")
    return Source(folders.pop(), tuple(sorted(path.name for path in paths)))


def main(kind: str) -> None:
    import tkinter
    from tkinter import filedialog

    if os.name == "nt":  # sharp text on high-resolution screens
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    window = tkinter.Tk()
    window.withdraw()
    window.attributes("-topmost", True)
    title = "BackupGuard: choose what to use (it is only read)"
    if kind == "folder":
        folder = filedialog.askdirectory(parent=window, title=title, mustexist=True)
        chosen = [folder] if folder else []
    else:
        chosen = list(filedialog.askopenfilenames(parent=window, title=title))
    print(json.dumps(chosen))


if __name__ == "__main__":
    main(sys.argv[1])
