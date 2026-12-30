"""Decides how a file may be shown, without ever running what is in it.

Only formats that the browser itself draws or plays are sent as such. Web
pages, SVG, scripts and programs are shown as text or bytes.
"""

from __future__ import annotations

import io
import zipfile
from typing import Any

from .content import Content
from .sandbox import LabError

MEDIA = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "bmp": "image/bmp", "avif": "image/avif",
    "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/mp4",
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "m4a": "audio/mp4",
    "flac": "audio/flac",
    "pdf": "application/pdf",
}
ARCHIVES = {"zip", "docx", "xlsx", "pptx", "jar", "apk", "epub"}
SAMPLE = 4096
MAX_LISTED = 500
MAX_DIRECTORY = 16 * 1024**2  # bytes read to list an archive


def extension(name: str) -> str:
    return name.rpartition("/")[2].rpartition(".")[2].lower() if "." in name else ""


def kind_of(name: str, content: Content) -> str:
    """Return image, video, audio, pdf, archive, csv, text or binary."""
    ext = extension(name)
    if ext in MEDIA:
        return "pdf" if ext == "pdf" else MEDIA[ext].partition("/")[0]
    if ext in ARCHIVES:
        return "archive"
    sample = content.read(0, SAMPLE)
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.start < len(sample) - 3:  # not just a character cut at the end
            return "binary"
    if b"\0" in sample:
        return "binary"
    return "csv" if ext in ("csv", "tsv") else "text"


class _Reader(io.RawIOBase):
    """Lets ``zipfile`` read the parts it needs, up to a limit."""

    def __init__(self, content: Content) -> None:
        self._content, self._position, self._left = content, 0, MAX_DIRECTORY

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        self._position = max(0, offset + (0, self._position, self._content.size)[whence])
        return self._position

    def readinto(self, buffer: Any) -> int:
        self._left -= len(buffer)
        if self._left < 0:
            raise LabError("the list of contents of this archive is too large to show")
        data = self._content.read(self._position, len(buffer))
        buffer[:len(data)] = data
        self._position += len(data)
        return len(data)


def list_archive(content: Content) -> dict[str, Any]:
    """Return the names and sizes in a ZIP file. Nothing is unpacked."""
    try:
        with zipfile.ZipFile(io.BufferedReader(_Reader(content), 64 * 1024)) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError, NotImplementedError, EOFError) as exc:
        raise LabError("this archive cannot be opened; it may be damaged") from exc
    return {
        "count": len(entries), "unpacked": sum(e.file_size for e in entries),
        "entries": [
            {"name": e.filename, "size": e.file_size, "packed": e.compress_size}
            for e in entries[:MAX_LISTED]
        ],
    }
