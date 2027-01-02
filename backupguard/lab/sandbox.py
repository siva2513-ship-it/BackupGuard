"""Throwaway experiment folders, the only place the Lab may write (SYS-05).

Each experiment has a folder named after a random id, holding a marker file
with the same id. Nothing is damaged or deleted unless the folder is directly
inside the Lab's root, is not a link, and its marker matches. A lock beside the
folder is held while the experiment is in use, so folders left by a crash can
be told apart from active ones.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from filelock import FileLock, Timeout

from ..backup import scan_source
from ..storage import atomic_write_json, is_link, long_path

MARKER = ".backupguard-lab.json"
FOLDERS = ("source", "store", "state", "tmp", "records")
DISK_RESERVE = 1024**3  # always leave this much free

_NAME = re.compile(r"exp-[0-9a-f]{16}")


class LabError(Exception):
    """The Lab refused or could not finish something."""


class SandboxError(LabError):
    """A path or folder is not safe to use."""


def default_root() -> Path:
    return Path(tempfile.gettempdir()).resolve() / "backupguard-lab"


@dataclass(frozen=True)
class Source:
    """Files outside the sandbox that are read where they are, and never changed."""

    folder: Path
    only: tuple[str, ...] | None = None  # names in ``folder``; None: everything in it


@dataclass
class Sandbox:
    """One experiment's folder and its temporary signing key."""

    experiment_id: str
    path: Path
    lock: FileLock = field(repr=False)
    # Kept in memory only: never written to disk, printed or sent to the page.
    key_b64: str = field(repr=False)
    external: Source | None = None
    key_id: str = "lab"

    @classmethod
    def create(cls, root: Path | None = None, external: Source | None = None) -> "Sandbox":
        root = _prepare_root(root)
        experiment_id = secrets.token_hex(8)
        path = root / f"exp-{experiment_id}"
        lock = _lock(path)
        lock.acquire(timeout=0)
        try:
            path.mkdir()
            atomic_write_json(path / MARKER, {"experiment_id": experiment_id})
            for name in FOLDERS:
                (path / name).mkdir()
        except BaseException:
            shutil.rmtree(long_path(path), ignore_errors=True)
            _release(lock)
            raise
        return cls(experiment_id, path, lock, _new_key(), external)

    def replace_key(self) -> None:
        self.key_b64 = _new_key()

    def folder(self, name: str) -> Path:
        if name not in FOLDERS:
            raise SandboxError(f"not a sandbox folder: {name!r}")
        return self.path / name

    @property
    def source(self) -> Path:
        """The folder with the originals. Only :meth:`file` gives access for changes."""
        return self.external.folder if self.external else self.folder("source")

    def originals(self) -> dict[str, Path]:
        """Return the originals by name, without links."""
        if self.external and self.external.only is not None:
            folder = long_path(self.source)
            return {name: folder / name for name in self.external.only}
        return scan_source(self.source).files

    def file(self, folder: str, relative: str) -> Path:
        """Return an existing file that is safe to damage, or raise SandboxError.

        Refuses paths that leave the folder, links and junctions anywhere on
        the way, and files with a second name outside the sandbox.
        """
        if folder == "source" and self.external:
            raise SandboxError("your own files are never changed; this needs a copy of them")
        _check_owned(self.path)
        parts = PurePosixPath(relative).parts
        if (
            not parts
            or relative != "/".join(parts)  # "a//b", "./a", "a/"
            or relative.startswith("/")
            or ".." in parts
            or any(c in relative for c in '\\:\0')
        ):
            raise SandboxError(f"unsafe path: {relative!r}")
        current = long_path(self.folder(folder))
        try:
            st = os.lstat(current)
            for part in parts:
                if is_link(st):
                    raise SandboxError(f"path goes through a link: {relative!r}")
                current = current / part
                st = os.lstat(current)
        except OSError as exc:
            raise SandboxError(f"no such file in the sandbox: {relative!r}") from exc
        if is_link(st) or not stat.S_ISREG(st.st_mode):
            raise SandboxError(f"not a regular file: {relative!r}")
        if os.stat(current).st_nlink != 1:
            raise SandboxError(f"file has more than one name (hard link): {relative!r}")
        return current

    def delete(self) -> None:
        """Delete this experiment's folder. Links inside are removed, not followed."""
        if os.path.lexists(self.path):
            _delete_folder(self.path)
        _release(self.lock)


def require_space(needed: int, root: Path | None = None) -> None:
    """Raise unless ``needed`` bytes fit and the reserve stays free."""
    free = shutil.disk_usage(_prepare_root(root)).free
    if free < needed + DISK_RESERVE:
        raise LabError(
            f"not enough disk space: this needs {needed / 2**30:.1f} GiB and must leave "
            f"{DISK_RESERVE / 2**30:.0f} GiB free, but only {free / 2**30:.1f} GiB is free"
        )


def delete_abandoned(root: Path | None = None) -> list[str]:
    """Delete experiments whose program has ended. Returns their ids."""
    root = _prepare_root(root)
    deleted = []
    for path in sorted(root.iterdir()):
        if not _NAME.fullmatch(path.name):
            continue
        lock = _lock(path)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            continue  # in use
        try:
            _delete_folder(path)
            deleted.append(path.name[4:])
        except SandboxError:
            pass  # not ours: leave it alone
        finally:
            _release(lock)
    return deleted


def _prepare_root(root: Path | None) -> Path:
    root = Path(os.path.abspath(root or default_root()))
    root.mkdir(parents=True, exist_ok=True)
    if is_link(os.lstat(root)):
        raise SandboxError(f"the Lab folder is a link: {root}")
    return root


def _new_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def _lock(path: Path) -> FileLock:
    return FileLock(str(path.with_name(f"{path.name}.lock")))


def _release(lock: FileLock) -> None:
    lock.release()
    try:
        os.unlink(lock.lock_file)
    except OSError:
        pass  # already gone, or just taken by someone else


def _check_owned(path: Path) -> None:
    """Raise unless ``path`` is an experiment folder the Lab created."""
    try:
        linked = is_link(os.lstat(path))
        marker = None if linked else json.loads((path / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        marker = None
    if (
        not _NAME.fullmatch(path.name)
        or not isinstance(marker, dict)
        or marker.get("experiment_id") != path.name[4:]
    ):
        raise SandboxError(f"not a Lab experiment folder: {path}")


def _delete_folder(path: Path) -> None:
    _check_owned(path)

    def make_writable(function, name, _error) -> None:
        os.chmod(name, stat.S_IWRITE)  # Windows cannot delete read-only files
        function(name)

    # The marker goes last, so an interrupted delete can be finished later.
    for child in long_path(path).iterdir():
        if child.name == MARKER:
            continue
        st = os.lstat(child)
        if stat.S_ISDIR(st.st_mode) and not is_link(st):
            shutil.rmtree(child, onerror=make_writable)
        elif os.name == "nt" and st.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
            os.rmdir(child)  # a junction or folder link: removes the link only
        else:
            os.unlink(child)
    os.unlink(path / MARKER)
    os.rmdir(path)
