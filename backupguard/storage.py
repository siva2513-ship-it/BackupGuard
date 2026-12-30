"""Storage backends for BackupGuard.

Defines the abstract store interface and the local-directory implementation.
Every backend converts low-level errors (OSError, botocore exceptions) into
:class:`StoreError` subclasses. Each carries the ``status`` a caller should
report, so an unreachable store is never mistaken for missing files (SYS-02).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import tempfile
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TypeVar

from .status import MISSING, NOT_VERIFIED, PERMISSION_DENIED, UNREACHABLE


BLOCK_SIZE = 1024 * 1024
MARKER_FILE = ".backupguard-store.json"
TEMP_PREFIX = ".backupguard-tmp-"  # unfinished writes; never listed as objects

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Path components Windows cannot store under exactly the given name.
_BAD_WINDOWS_NAME = re.compile(
    r'[<>:"|?*\x00-\x1f]|[. ]$|^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)',
    re.IGNORECASE,
)


_T = TypeVar("_T")


def retry_if_in_use(operation: Callable[[], _T]) -> _T:
    """Run ``operation``, waiting briefly if the file is in use on Windows.

    Windows refuses to replace a file while another process reads it, and to
    open it while it is being replaced. Both look like PermissionError and
    clear within milliseconds; a real permission problem still raises.
    """
    delay = 0.005
    while os.name == "nt" and delay < 1:  # about 1.3 s in total
        try:
            return operation()
        except PermissionError:
            time.sleep(delay)
            delay *= 2
    return operation()


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically: temp file, fsync, os.replace."""
    path = long_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=TEMP_PREFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            json.dump(data, tmp, separators=(",", ":"))
            tmp.flush()
            os.fsync(tmp.fileno())
        retry_if_in_use(lambda: os.replace(tmp_name, path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass  # keep the original error
        raise


def long_path(path: Path) -> Path:
    """Return ``path`` in the form Windows accepts beyond 260 characters."""
    if os.name != "nt":
        return path
    full = os.path.abspath(path)
    if full.startswith("\\\\?\\"):
        return Path(full)
    if full.startswith("\\\\"):  # network share
        return Path("\\\\?\\UNC\\" + full[2:])
    return Path("\\\\?\\" + full)


def is_link(st: os.stat_result) -> bool:
    """True if an ``lstat`` result describes a symbolic link or Windows junction."""
    tag = getattr(st, "st_reparse_tag", 0)
    return stat.S_ISLNK(st.st_mode) or tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def rename_without_replacing(
    staged: Path | str, target: Path, portable: bool = os.name != "nt"
) -> None:
    """Move ``staged`` to ``target``, raising FileExistsError if it exists.

    ``os.rename`` does this on Windows but replaces ``target`` elsewhere. The
    portable way first claims the name with an exclusive create, which also
    works on drives without hard links.
    """
    if not portable:
        os.rename(staged, target)
        return
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    try:
        os.replace(staged, target)
    except BaseException:
        os.unlink(target)  # the empty file created above
        raise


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

    status = NOT_VERIFIED


class StoreUnreachable(StoreError):
    """The store cannot be reached (marker missing, drive unplugged, bucket gone)."""

    status = UNREACHABLE


class StorePermissionDenied(StoreError):
    """The store refused access to an object."""

    status = PERMISSION_DENIED


class ObjectNotFound(StoreError):
    """The store is reachable but does not hold the object."""

    status = MISSING


class InvalidObjectPath(StoreError, ValueError):
    """The path is empty, reserved, or points outside the store."""


class ObjectTooLarge(StoreError):
    """The store cannot hold a file of this size."""


class SourceReadError(StoreError):
    """The local file being uploaded could not be read."""


class Store(ABC):
    """Abstract backup store.

    Implementations must never overwrite or delete an existing object
    (SYS-04). Version numbers are never reused.
    """

    kind: str  # "local" or "s3"
    keeps_versions = False  # True if a replaced object can still be read

    @abstractmethod
    def initialize(self) -> StoreInfo:
        """Prepare the store for writing, or raise if it cannot be used."""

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
        """List objects whose path starts with ``prefix`` (IsLatest only).

        ``prefix`` is a plain string prefix, as in S3: ``"a/b"`` matches both
        ``a/b/c`` and ``a/bc``. End it with ``/`` to mean a folder.
        """

    @abstractmethod
    def get_range(self, relative_path: str, offset: int, length: int) -> bytes:
        """Read a byte range from ``relative_path`` (for L2 audits)."""

    @abstractmethod
    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        """Read the entire object once, in blocks (for the L3 check).

        S3 reads exactly ``version_id``. A local store keeps no old versions,
        so callers must compare :meth:`head` before and after reading.
        """

    @abstractmethod
    def get(self, relative_path: str) -> bytes:
        """Read the entire object (for restore)."""


def open_store(location: str) -> Store:
    """Return the store at a local path or ``s3://bucket/prefix``."""
    if not location.startswith("s3://"):
        return LocalDirStore(location)
    from .storage_s3 import S3Store  # boto3 is slow to load and only needed here

    bucket, _, prefix = location[len("s3://") :].partition("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
        raise StoreError(f"invalid S3 location, expected s3://bucket/prefix: {location}")
    return S3Store(bucket, prefix)


class LocalDirStore(Store):
    """A local directory used as a backup store.

    Layout:
        <root>/
            .backupguard-store.json       # marker with random store id
            backups/{dataset_id}/
                data/v000003/{rel_path}   # versioned objects
                manifests/v000003.json
    """

    kind = "local"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.marker_path = self.root / MARKER_FILE
        self._base = long_path(self.root)  # used for all file access
        self._store_id: Optional[str] = None

    # ------------------------------------------------------------------ setup

    def _load_store_id(self) -> Optional[str]:
        """Return the ID in the marker file, or ``None`` if it is not valid."""
        try:
            data = json.loads((self._base / MARKER_FILE).read_text(encoding="utf-8"))
        except (ValueError, OSError):  # ValueError: bad JSON or bad UTF-8
            return None
        store_id = data.get("store_id") if isinstance(data, dict) else None
        return store_id if isinstance(store_id, str) and store_id else None

    @property
    def store_id(self) -> Optional[str]:
        if self._store_id is None:
            self._store_id = self._load_store_id()
        return self._store_id

    def initialize(self) -> StoreInfo:
        """Create the store root and write the marker file if missing.

        An unreadable marker is an error: replacing it would give an existing
        store a new identity. So is a marker this object has already seen
        going missing: the drive was unplugged.
        """
        marker_path = self._base / MARKER_FILE
        if self.store_id is not None:
            self._require_reachable()
            return self.info()
        try:
            with self._translate_errors(str(self.root)):
                self._base.mkdir(parents=True, exist_ok=True)
                exists = marker_path.exists()
        except ObjectNotFound as exc:  # the drive itself is absent
            raise StoreUnreachable(f"store location not available: {self.root}") from exc
        with self._translate_errors(str(self.root)):
            if not exists:
                store_id = secrets.token_hex(16)
                marker = {"store_id": store_id, "kind": "local", "root": str(self.root)}
                atomic_write_json(marker_path, marker)
                self._store_id = store_id
        self._require_reachable()
        return self.info()

    # ------------------------------------------------------------------ Store API

    def _is_reachable(self) -> bool:
        """True if the marker is valid and is still the store first seen here."""
        current = self._load_store_id()
        return current is not None and current == self.store_id

    def info(self) -> StoreInfo:
        return StoreInfo(
            store_id=self.store_id or "",
            kind="local",
            root=str(self.root),
            reachable=self._is_reachable(),
        )

    def _require_reachable(self) -> None:
        if not self._is_reachable():
            raise StoreUnreachable(
                f"store marker missing, invalid or from another store: {self.marker_path}"
            )

    @contextmanager
    def _translate_errors(self, what: str) -> Iterator[None]:
        """Convert ``OSError`` into the matching :class:`StoreError`."""
        try:
            yield
        except PermissionError as exc:
            raise StorePermissionDenied(f"permission denied: {what}: {exc}") from exc
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ObjectNotFound(f"not found: {what}") from exc
        except OSError as exc:
            raise StoreError(f"store I/O error: {what}: {exc}") from exc

    @contextmanager
    def _access(self, what: str) -> Iterator[None]:
        """Guard one store operation.

        The marker is checked first, and again after a failure, so a drive
        unplugged part-way is reported as unreachable, not as a missing file.
        """
        self._require_reachable()
        try:
            with self._translate_errors(what):
                yield
        except (InvalidObjectPath, SourceReadError):
            raise
        except StoreError:
            self._require_reachable()
            raise

    def _object_path(self, relative_path: str) -> Path:
        """Resolve ``relative_path``, rejecting anything outside the store.

        Only canonical ``a/b/c`` paths are accepted, so the path an object is
        stored under is always the path :meth:`list` returns.
        """
        path = Path(relative_path)
        if (
            not path.parts
            or path.anchor
            or ".." in path.parts
            or path.as_posix() != relative_path
            or "\0" in relative_path
            or (os.name == "nt" and any(map(_BAD_WINDOWS_NAME.search, path.parts)))
        ):
            raise InvalidObjectPath(f"invalid object path: {relative_path!r}")
        if os.path.normcase(relative_path) == os.path.normcase(MARKER_FILE):
            raise InvalidObjectPath(f"reserved object path: {relative_path!r}")
        return self._base / path

    def _reject_links(self, target: Path) -> None:
        """Raise if any part of ``target`` below the root is a link.

        A link could send reads and writes outside the store.
        """
        current = self._base
        for part in target.relative_to(self._base).parts:
            current = current / part
            try:
                st = current.lstat()
            except FileNotFoundError:
                return
            if is_link(st):
                name = current.relative_to(self._base).as_posix()
                raise StoreError(f"link inside the store: {name}")

    @staticmethod
    def _require_file(target: Path, relative_path: str) -> None:
        if target.is_dir():  # opening one is a PermissionError on Windows
            raise ObjectNotFound(f"not a file: {relative_path}")

    @staticmethod
    def _to_object(relative_path: str, st: os.stat_result) -> StoreObject:
        return StoreObject(
            path=relative_path,
            size=st.st_size,
            version_id=str(st.st_mtime_ns),
            # fromtimestamp() fails before 1970 on Windows
            last_modified=_EPOCH + timedelta(microseconds=st.st_mtime_ns // 1000),
        )

    def put(self, relative_path: str, local_file: Path) -> StoreObject:
        """Write ``local_file`` to ``relative_path`` atomically.

        Never overwrites an existing object: if the target already exists, the
        caller must choose a new versioned path first.
        """
        target = self._object_path(relative_path)
        if target.name.startswith(TEMP_PREFIX):
            # list() skips these names, so the object would look missing.
            raise InvalidObjectPath(f"reserved object path: {relative_path!r}")
        with self._access(relative_path):
            self._reject_links(target)
            if target.exists():
                raise StoreError(f"object already exists: {relative_path}")
            try:
                src = open(long_path(local_file), "rb")
            except OSError as exc:
                raise SourceReadError(f"cannot read source {local_file}: {exc}") from exc

            with src:
                target.parent.mkdir(parents=True, exist_ok=True)
                # Stage in the same directory so the rename is atomic on one volume.
                fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=TEMP_PREFIX)
                try:
                    written = 0
                    with os.fdopen(fd, "wb") as tmp:
                        while True:
                            try:
                                block = src.read(BLOCK_SIZE)
                            except OSError as exc:
                                raise SourceReadError(
                                    f"cannot read source {local_file}: {exc}"
                                ) from exc
                            if not block:
                                break
                            tmp.write(block)
                            written += len(block)
                        tmp.flush()
                        os.fsync(tmp.fileno())
                    stored = os.stat(tmp_name).st_size
                    if stored != written:
                        raise StoreError(
                            f"incomplete write: {relative_path}: "
                            f"expected {written} bytes, stored {stored}"
                        )
                    try:
                        # The target may have been created since the check above.
                        rename_without_replacing(tmp_name, target)
                    except FileExistsError as exc:
                        raise StoreError(f"object already exists: {relative_path}") from exc
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass  # keep the original error
                    raise
            return self._to_object(relative_path, target.stat())

    def head(self, relative_path: str) -> Optional[StoreObject]:
        target = self._object_path(relative_path)
        try:
            with self._access(relative_path):
                self._reject_links(target)
                st = target.stat()
        except ObjectNotFound:
            return None
        return self._to_object(relative_path, st) if stat.S_ISREG(st.st_mode) else None

    def list(self, prefix: str = "") -> list[StoreObject]:
        """List every file whose path starts with ``prefix``, sorted by path."""
        folder = prefix.rpartition("/")[0]
        base = self._object_path(folder) if folder else self._base
        objects: list[StoreObject] = []

        def fail(exc: OSError) -> None:
            raise exc  # os.walk hides unreadable folders by default

        with self._access(prefix or str(self.root)):
            self._reject_links(base)
            if base.is_dir():
                for dirpath, folders, names in os.walk(base, onerror=fail):
                    for name in folders:
                        self._reject_links(Path(dirpath, name))
                    for name in names:
                        path = Path(dirpath, name)
                        rel = path.relative_to(self._base).as_posix()
                        if (
                            rel == MARKER_FILE
                            or name.startswith(TEMP_PREFIX)
                            or not rel.startswith(prefix)
                        ):
                            continue
                        st = path.lstat()
                        if is_link(st):
                            raise StoreError(f"link inside the store: {rel}")
                        if stat.S_ISREG(st.st_mode):
                            objects.append(self._to_object(rel, st))
            self._require_reachable()  # not a partial list if unplugged mid-scan
        return sorted(objects, key=lambda obj: obj.path)

    def get_range(self, relative_path: str, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError(f"invalid range: offset={offset}, length={length}")
        target = self._object_path(relative_path)
        with self._access(relative_path):
            self._reject_links(target)
            self._require_file(target, relative_path)
            with open(target, "rb") as fh:
                fh.seek(offset)
                return fh.read(length)

    def iter_blocks(self, relative_path: str, version_id: str) -> Iterator[bytes]:
        target = self._object_path(relative_path)
        with self._access(relative_path):
            self._reject_links(target)
            self._require_file(target, relative_path)
            with open(target, "rb") as fh:
                while block := fh.read(BLOCK_SIZE):
                    yield block

    def get(self, relative_path: str) -> bytes:
        target = self._object_path(relative_path)
        with self._access(relative_path):
            self._reject_links(target)
            self._require_file(target, relative_path)
            return target.read_bytes()
