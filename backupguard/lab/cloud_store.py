"""The real S3 store, with every byte and request counted.

It can also carry one of the Lab's cloud faults. No fault touches an object
that is already in the bucket:

- ``read``    the bytes are changed on their way from S3 to the verifier
- ``stored``  the verifier is sent to another object, a damaged variant that
              the Lab uploaded under a new name

The verifier is not told about either of them.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from ..storage import StoreObject, StorePermissionDenied
from ..storage_s3 import S3Store
from .worker import INTERRUPTED, PERMISSION_DENIED, READ_BACK, STORE, STORED, kill_now

READ_FAULT, STORED_FAULT = "read", "stored"


def count_requests(client: Any, counts: Any) -> None:
    """Add each finished request and its retries to ``counts``."""

    def finished(model: Any, parsed: dict[str, Any], **_: Any) -> None:
        counts.requests[model.name] = counts.requests.get(model.name, 0) + 1
        counts.retries += parsed.get("ResponseMetadata", {}).get("RetryAttempts", 0)

    client.meta.events.register("after-call.s3", finished)


def apply_edits(block: bytes, offset: int, edits: list[tuple[int, bytes]]) -> bytes:
    """Return ``block``, which starts at ``offset``, with the edits that fall in it."""
    changed = None
    for start, data in edits:
        low, high = max(start, offset), min(start + len(data), offset + len(block))
        if low < high:
            changed = changed if changed is not None else bytearray(block)
            changed[low - offset:high - offset] = data[low - start:high - start]
    return block if changed is None else bytes(changed)


def read_edits(fault: dict[str, Any]) -> list[tuple[int, bytes]]:
    return [(offset, base64.b64decode(data)) for offset, data in fault.get("edits", [])]


class WatchedS3Store(S3Store):
    backing_up = False

    def __init__(
        self, bucket: str, prefix: str, reporter: Any, fault: dict[str, Any] | None = None
    ) -> None:
        super().__init__(bucket, prefix)
        self._reporter = reporter
        self._fault = fault or {"kind": None, "key": None}
        self._edits = read_edits(self._fault)
        count_requests(self._s3, reporter)
        self.on_upload = self._uploaded

    def _uploaded(self, sent: int) -> None:
        self._reporter.uploaded += sent
        self._reporter.add(STORE, sent, False)

    def head(self, relative_path: str) -> StoreObject | None:
        if relative_path == self._fault["key"] and self._fault["kind"] == STORED_FAULT:
            found = super().head(self._fault["variant_key"])
            return found and replace(found, path=relative_path)
        return super().head(relative_path)

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        fault = self._fault if relative_path == self._fault["key"] else {"kind": None}
        if fault["kind"] == PERMISSION_DENIED:
            raise StorePermissionDenied("access refused (simulated by the Lab)")
        path = relative_path
        # The version named in the manifest is still the genuine object.
        if fault["kind"] == STORED_FAULT and version_id == fault["variant_version"]:
            path = fault["variant_key"]
        offset = 0
        for block in super().iter_blocks(path, version_id):
            self._reporter.downloaded += len(block)
            if fault["kind"] == INTERRUPTED:
                kill_now(len(block))
            if fault["kind"] == READ_FAULT:
                block = apply_edits(block, offset, self._edits)
            offset += len(block)
            if self.backing_up:
                self._reporter.add(READ_BACK, len(block), False)
            else:
                self._reporter.offsets[relative_path] = offset
                self._reporter.add(STORED, len(block))
            yield block
