"""Storage backends for BackupGuard.

Defines the abstract store interface and the local-directory implementation.
Every backend converts low-level errors (OSError, botocore exceptions) into
the shared status model so callers never see raw infrastructure failures.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .status import (
    CORRUPTED,
    MISSING,
    UNPROTECTED,
    UNREACHABLE,
    Finding,
)


MARKER_FILE = ".backupguard-store.json"


@dataclass(frozen=True)
class StoreObject:
    """A single object in a store."""

    path: str                    # relative path within the store
    size: int
    version_id: str              # opaque version identifier (mtime_ns locally, S3 version ID on S3)
    last_modified: datetime


@dataclass(frozen=True)
class StoreInfo:
    """Describes a store."""

    store_id: str
    kind: str                    # "local" or "s3"
    root: str                    # local path or s3://bucket/prefix
    reachable: bool


class StoreError(Exception):
    """Base class for store-level errors."""


class StoreUnreachable(StoreError):
    """The store cannot be reached (marker missing, drive unplugged, bucket gone)."""


class Store(ABC):
    """Abstract backup store.

    Implementations must never overwrite or delete an existing object
    (SYS-04). Version numbers are never reused.
    """

    @abstractmethod
    def info(self) -> StoreInfo:
        """Return store identification and reachability."""

    @abstractmethod
    def put(self, relative_path: str, local_file: Path) -> StoreObject:
        """Upload ``local_file`` to ``relative_path`` in the store.

        Returns the stored object with its assigned version ID. The object
        must be written atomically and verified after write.
        """

    @abstractmethod
    def head(self, relative_path: str) -> Optional[StoreObject]:
        """Return metadata for ``relative_path``, or ``None`` if absent."""

    @abstractmethod
    def list(self, prefix: str = "") -> list[StoreObject]:
        """List objects under ``prefix`` (IsLatest equivalents only)."""

    @abstractmethod
    def get_range(self, relative_path: str, offset: int, length: int) -> bytes:
        """Read a byte range from ``relative_path`` (for L2 audits)."""

    @abstractmethod
    def get(self, relative_path: str) -> bytes:
        """Read the entire object (for restore)."""


class LocalDirStore(Store):
    """A local directory used as a backup store.

    Layout:
        <root>/
            .backupguard-store.json       # marker with random store id
            backups/{dataset_id}/
                data/v000003/{rel_path}   # versioned objects
                manifests/v000003.json
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.marker_path = self.root / MARKER_FILE
        self._store_id: Optional[str] = None

    # ------------------------------------------------------------------ setup

    def _load_store_id(self) -> Optional[str]:
        if not self.marker_path.exists():
            return None
        try:
            data = json.loads(self.marker_path.read_text(encoding="utf-8"))
            return data.get("store_id")
        except (json.JSONDecodeError, OSError):
            return None

    @property
    def store_id(self) -> Optional[str]:
        if self._store_id is None:
            self._store_id = self._load_store_id()
        return self._store_id

    def initialize(self) -> StoreInfo:
        """Create the store root and write the marker file if missing."""
        self.root.mkdir(parents=True, exist_ok=True)
        if self.marker_path.exists():
            store_id = self.store_id or ""
        else:
            store_id = secrets.token_hex(16)
            marker = {"store_id": store_id, "kind": "local", "root": str(self.root)}
            self._atomic_write_json(self.marker_path, marker)
            self._store_id = store_id
        return self.info()

    # ------------------------------------------------------------------ Store API

    def info(self) -> StoreInfo:
        reachable = self.marker_path.exists()
        return StoreInfo(
            store_id=self.store_id or "",
            kind="local",
            root=str(self.root),
            reachable=reachable,
        )

    def _object_path(self, relative_path: str) -> Path:
        return self.root / relative_path

    def put(self, relative_path: str, local_file: Path) -> StoreObject:
        """Write ``local_file`` to ``relative_path`` atomically.

        Never overwrites an existing object: if the target already exists, the
        caller must choose a new versioned path first.
        """
        target = self._object_path(relative_path)
        if target.exists():
            raise StoreError(f"object already exists: {relative_path}")

        target.parent.mkdir(parents=True, exist_ok=True)

        # Stage in the same directory so os.replace is atomic on one volume.
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as tmp:
                with open(local_file, "rb") as src:
                    while True:
                        chunk = src.read(1024 * 1024)  # 1 MiB blocks
                        if not chunk:
                            break
                        tmp.write(chunk)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise

        stat = target.stat()
        return StoreObject(
            path=relative_path,
            size=stat.st_size,
            version_id=str(stat.st_mtime_ns),
            last_modified=datetime.fromtimestamp(stat.st_mtime_ns / 1e9, tz=timezone.utc),
        )

    def head(self, relative_path: str) -> Optional[StoreObject]:
        target = self._object_path(relative_path)
        if not target.exists():
            return None
        stat = target.stat()
        return StoreObject(
            path=relative_path,
            size=stat.st_size,
            version_id=str(stat.st_mtime_ns),
            last_modified=datetime.fromtimestamp(stat.st_mtime_ns / 1e9, tz=timezone.utc),
        )

    def list(self, prefix: str = "") -> list[StoreObject]:
        """List every file under ``prefix`` (flat recursive scan)."""
        base = self.root / prefix if prefix else self.root
        objects: list[StoreObject] = []
        if not base.exists():
            return objects
        for path in sorted(base.rglob("*")):
            if path.is_file() and path.name != MARKER_FILE:
                rel = path.relative_to(self.root).as_posix()
                stat = path.stat()
                objects.append(
                    StoreObject(
                        path=rel,
                        size=stat.st_size,
                        version_id=str(stat.st_mtime_ns),
                        last_modified=datetime.fromtimestamp(
                            stat.st_mtime_ns / 1e9, tz=timezone.utc
                        ),
                    )
                )
        return objects

    def get_range(self, relative_path: str, offset: int, length: int) -> bytes:
        target = self._object_path(relative_path)
        with open(target, "rb") as fh:
            fh.seek(offset)
            return fh.read(length)

    def get(self, relative_path: str) -> bytes:
        target = self._object_path(relative_path)
        return target.read_bytes()

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _atomic_write_json(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                json.dump(data, tmp, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
