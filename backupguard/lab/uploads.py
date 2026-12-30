"""Uploads in pieces that can be paused, and continued after an interruption.

What has arrived is exactly what is on the disk, so an upload can go on after
the page, the browser or the server was closed. Names from the browser are
turned into safe ones here.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from starlette.concurrency import run_in_threadpool

from ..storage import atomic_write_json, long_path
from .sandbox import LabError, require_space

MAX_UPLOAD_FILES = 100_000
MAX_PIECE = 64 * 1024**2

_ID = re.compile(r"[0-9a-f]{16}")
_UNSAFE = re.compile(r'[<>:"|?*\\\x00-\x1f]')
_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?")


class WrongOffset(LabError):
    """The piece does not follow what has arrived; ``received`` says where to go on."""

    def __init__(self, received: int) -> None:
        super().__init__(f"continue at byte {received}")
        self.received = received


def safe_names(paths: list[str]) -> list[str]:
    """Return a safe, unique relative path for each path from the browser."""
    used: set[str] = set()
    safe = []
    for path in paths:
        parts = []
        for part in path.replace("\\", "/").split("/"):
            part = _UNSAFE.sub("_", part).rstrip(". ")[:200]
            if part in ("", ".", ".."):
                continue
            parts.append(f"_{part}" if _RESERVED.fullmatch(part) else part)
        name = "/".join(parts) or "file"
        folder, _, last = name.rpartition("/")
        stem, dot, extension = last.rpartition(".")
        if not stem:
            stem, dot, extension = last, "", ""
        number = 2
        while name.lower() in used:  # Windows does not tell "A" from "a"
            name = f"{folder}/" * bool(folder) + f"{stem} ({number}){dot}{extension}"
            number += 1
        used.add(name.lower())
        safe.append(name)
    return safe


class Uploads:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self._writing: set[tuple[str, int]] = set()
        self._lock = threading.Lock()

    def start(self, name: str, files: list[tuple[str, int]]) -> dict[str, Any]:
        """Prepare for ``(path, size)`` files and return the new upload."""
        if not files:
            raise LabError("choose at least one file")
        if len(files) > MAX_UPLOAD_FILES:
            raise LabError(f"one upload may have up to {MAX_UPLOAD_FILES:,} files; "
                           "for more, use Choose folder, which does not copy them")
        if any(size < 0 for _, size in files):
            raise LabError("a file size is missing")
        require_space(sum(size for _, size in files), self.folder)
        upload_id = secrets.token_hex(8)
        names = safe_names([path for path, _ in files])
        record = {
            "id": upload_id, "name": name.strip()[:80] or "Upload",
            "files": [{"path": p, "from": f, "size": s} for p, (f, s) in zip(names, files)],
        }
        for item in record["files"]:
            path = self._path(upload_id, item["path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        atomic_write_json(self.folder / upload_id / "upload.json", record)
        return self.describe(upload_id)

    async def write(self, upload_id: str, number: int, offset: int, body: AsyncIterator[bytes]) -> int:
        """Append one piece and return how much of the file has arrived."""
        record = self._record(upload_id)
        if not 0 <= number < len(record["files"]):
            raise LabError("no such file in this upload")
        item = record["files"][number]
        path = self._path(upload_id, item["path"])
        with self._lock:
            if (upload_id, number) in self._writing:
                raise LabError("this file is already being uploaded")
            self._writing.add((upload_id, number))
        try:
            received = path.stat().st_size
            if offset != received:
                raise WrongOffset(received)
            piece = 0
            with open(path, "ab") as out:
                async for block in body:
                    piece += len(block)
                    if piece > MAX_PIECE or received + len(block) > item["size"]:
                        raise LabError("more data than announced")
                    await run_in_threadpool(out.write, block)
                    received += len(block)
            return received
        finally:
            with self._lock:
                self._writing.discard((upload_id, number))

    def finish(self, upload_id: str) -> tuple[dict[str, Any], Path]:
        """Return the record and folder of a complete upload."""
        upload = self.describe(upload_id)
        missing = [f for f in upload["files"] if f["received"] != f["size"]]
        if missing:
            raise LabError(f"{len(missing)} files have not arrived completely")
        (self.folder / upload_id / "upload.json").unlink()  # no longer unfinished
        return upload, self.folder / upload_id / "files"

    def unfinished(self) -> list[dict[str, Any]]:
        found = []
        for path in sorted(self.folder.glob("*/upload.json")):
            try:
                found.append(self.describe(path.parent.name))
            except (LabError, OSError):
                continue  # removed just now
        return found

    def describe(self, upload_id: str) -> dict[str, Any]:
        record = self._record(upload_id)
        for item in record["files"]:
            item["received"] = self._path(upload_id, item["path"]).stat().st_size
        return record

    def discard(self, upload_id: str) -> None:
        """Delete the copies of an upload. The originals are elsewhere."""
        folder = self._folder(upload_id)
        with self._lock:
            if any(writing == upload_id for writing, _ in self._writing):
                raise LabError("pause the upload first")
        shutil.rmtree(long_path(folder))

    def _folder(self, upload_id: str) -> Path:
        if not _ID.fullmatch(upload_id) or not (self.folder / upload_id).is_dir():
            raise LabError("no such upload")
        return self.folder / upload_id

    def _record(self, upload_id: str) -> dict[str, Any]:
        try:
            text = (self._folder(upload_id) / "upload.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            raise LabError("this upload has already ended") from None
        return json.loads(text)

    def _path(self, upload_id: str, name: str) -> Path:
        return long_path(self.folder / upload_id / "files") / name
