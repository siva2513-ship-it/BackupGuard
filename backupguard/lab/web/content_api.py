"""Previews, byte views and comparisons of an original and its stored copy.

A file is chosen by its name in a list the server made; the name is only looked
up there and never used as a path. Every answer is bounded.
"""

import base64
import re
from collections.abc import Callable, Iterator
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from ..content import Content, next_difference, previous_difference
from ..experiment import InvalidAction
from ..preview import MEDIA, extension, kind_of, list_archive
from ..sandbox import LabError
from .visitors import Visitor

MIB = 1024**2
MAX_TEXT = 128 * 1024
MAX_BYTES = 4096
BLOCK = MIB
# How much one search for a difference reads: (budget, block)
SEARCH = {"local": (512 * MIB, 4 * MIB), "s3": (16 * MIB, 2 * MIB)}

Side = Literal["original", "local", "s3"]
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")

# The browser may show these files, but nothing in them may run or load anything.
FILE_HEADERS = {
    "content-security-policy": "default-src 'none'; img-src 'self'; media-src 'self'; "
    "style-src 'unsafe-inline'; frame-ancestors 'self'",
    "x-content-type-options": "nosniff",
    "accept-ranges": "bytes",
}


def add_content_api(app: FastAPI, Reader: Any, workspace: Any) -> None:
    def find(visitor: Visitor, dataset: str | None, name: str, side: str) -> Content:
        replica = None if side == "original" else side
        if dataset is not None:
            if workspace is None:
                raise HTTPException(404)
            return workspace.open(dataset, name, replica)
        if visitor.experiment.box is None:
            raise InvalidAction("there is no experiment now")
        return visitor.experiment.open(name, replica)

    @app.get("/api/content/{side}")
    def content(
        request: Request, visitor: Reader, side: Side, name: str, dataset: str | None = None
    ) -> Response:
        kind = MEDIA.get(extension(name))
        if kind is None:
            raise HTTPException(415, "this kind of file is shown as text or bytes")
        found = find(visitor, dataset, name, side)
        first, last = _asked_range(request.headers.get("range"), found.size)
        headers = {**FILE_HEADERS, "content-length": str(last - first + 1)}
        status = 200
        if request.headers.get("range"):
            status, headers["content-range"] = 206, f"bytes {first}-{last}/{found.size}"
        return StreamingResponse(_blocks(found, first, last), status, headers, kind)

    @app.get("/api/preview/{side}")
    def preview(visitor: Reader, side: Side, name: str, dataset: str | None = None) -> dict[str, Any]:
        found = find(visitor, dataset, name, side)
        return {"name": name, "size": found.size, "kind": kind_of(name, found)}

    @app.get("/api/text/{side}")
    def text(
        visitor: Reader, side: Side, name: str, dataset: str | None = None, offset: int = 0
    ) -> dict[str, Any]:
        found = find(visitor, dataset, name, side)
        data = found.read(max(0, offset), MAX_TEXT)
        return {"size": found.size, "offset": offset, "length": len(data),
                "text": data.decode("utf-8", "replace")}

    @app.get("/api/archive/{side}")
    def archive(visitor: Reader, side: Side, name: str, dataset: str | None = None) -> dict[str, Any]:
        return list_archive(find(visitor, dataset, name, side))

    @app.get("/api/bytes/{side}")
    def compare_bytes(
        visitor: Reader, side: Literal["local", "s3"], name: str, offset: int = 0,
        length: int = 512, dataset: str | None = None,
    ) -> dict[str, Any]:
        """Return the same part of the original and of the copy."""
        if not 0 <= offset or not 1 <= length <= MAX_BYTES:
            raise LabError(f"choose an offset from 0, and 1 to {MAX_BYTES} bytes")
        shown = {}
        for which in ("original", side):
            try:
                found = find(visitor, dataset, name, which)
                data, size, problem = found.read(offset, length), found.size, None
            except LabError as exc:
                data, size, problem = b"", None, str(exc)
            shown["original" if which == "original" else "copy"] = {
                "size": size, "data": base64.b64encode(data).decode(), "problem": problem,
            }
        return {"offset": offset, "chunks": _boundaries(visitor, workspace, dataset, name, side,
                                                         offset, length), **shown}

    @app.get("/api/difference/{side}")
    def difference(
        visitor: Reader, side: Literal["local", "s3"], name: str, start: int = 0,
        direction: Literal["next", "previous"] = "next", dataset: str | None = None,
    ) -> dict[str, Any]:
        """Search for a differing byte. This is a byte comparison, not a result of L3."""
        original = find(visitor, dataset, name, "original")
        copy = find(visitor, dataset, name, side)
        search: Callable = next_difference if direction == "next" else previous_difference
        found, position = search(original, copy, max(0, start), *SEARCH[side])
        end = max(original.size, copy.size) if direction == "next" else 0
        return {"found": found, "continue_at": position,
                "finished": found is None and position == end, "size": original.size}


def _boundaries(
    visitor: Visitor, workspace: Any, dataset: str | None, name: str, side: str,
    offset: int, length: int,
) -> list[dict[str, int]]:
    """Return the chunks that touch the shown bytes."""
    if dataset is None:
        manifest = visitor.experiment.manifests.get(side)
    else:
        chain = workspace.chain(dataset, side)
        manifest = chain[-1] if chain else None
    if manifest is None or name not in manifest.files:
        return []
    return [
        {"chunk": n, "offset": c["offset"], "length": c["length"]}
        for n, c in enumerate(manifest.files[name].chunks)
        if c["offset"] < offset + length and c["offset"] + c["length"] > offset
    ]


def _asked_range(header: str | None, size: int) -> tuple[int, int]:
    if not header:
        return 0, size - 1
    match = _RANGE.fullmatch(header)
    if not match or match.groups() == ("", ""):
        raise HTTPException(416, "bad range")
    low, high = match.groups()
    if low:
        first, last = int(low), min(int(high) if high else size - 1, size - 1)
    else:
        first, last = max(0, size - int(high)), size - 1
    if first > last:
        raise HTTPException(416, "bad range", {"content-range": f"bytes */{size}"})
    return first, last


def _blocks(content: Content, first: int, last: int) -> Iterator[bytes]:
    while first <= last:
        block = content.read(first, min(BLOCK, last - first + 1))
        if not block:
            return
        yield block
        first += len(block)
