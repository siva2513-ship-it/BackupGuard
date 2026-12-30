"""The user's datasets and their lasting backups.

Everything is in one folder outside the project: the list of datasets, the
signing key, BackupGuard's own ``state/``, the local store, and uploaded copies.
Backups and checks are made by the real command, and every number shown comes
from the manifests and audit files it wrote.

The Lab's faults cannot reach these backups: they only work inside a
``Sandbox``, and these are not in one.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from ..config import _read_env_file
from ..manifest import KeyStore, Manifest, ManifestError, ManifestStore, manifest_hash
from ..status import DAMAGED_OR_INCOMPLETE, TRUST_FAILURE, VERIFIED
from ..storage import StoreError, atomic_write_json, long_path
from . import verification_adapter as engine
from .cloud import Cloud, hide_identity
from .content import Content, open_copy, open_file
from .dataset_generator import MIB, Cancelled, DatasetSpec, generate, space_needed
from .experiment import MODES, _Outside
from .job import Job
from .progress import StepProgress
from .sandbox import LabError, Sandbox, Source, require_space
from .uploads import Uploads
from .verification_adapter import LOCAL, S3, Target

MAX_FILES = 200_000
KEPT_EVENTS = 2000
FILE_HISTORY = 20  # audits searched for one file

_AUDIT = re.compile(r"[0-9TZ]+-L\d-[0-9a-f]{4}")


def default_workspace() -> Path:
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share"
    return Path(base) / "BackupGuard"


@dataclass
class Place:
    """What ``verification_adapter`` needs to run a command for one dataset."""

    path: Path
    external: Source
    key_id: str
    key_b64: str = field(repr=False)

    @property
    def source(self) -> Path:
        return self.external.folder

    def folder(self, name: str) -> Path:
        return self.path / name

    originals = Sandbox.originals


class Activity:
    """What was done in the workspace and in experiments, newest last."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._events: deque[dict[str, str]] = deque(maxlen=KEPT_EVENTS)
        if path and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines()[-KEPT_EVENTS:]:
                try:
                    self._events.append(json.loads(line))
                except ValueError:
                    continue  # cut off when the computer was switched off

    def add(self, area: str, level: str, message: str) -> None:
        moment = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        event = {"time": moment, "area": area, "level": level, "message": hide_identity(message)}
        with self._lock:
            self._events.append(event)
            if self._path:
                with open(self._path, "a", encoding="utf-8") as out:
                    out.write(json.dumps(event) + "\n")

    def newest(self, count: int = KEPT_EVENTS) -> list[dict[str, str]]:
        with self._lock:
            return list(self._events)[-count:]


class Workspace:
    def __init__(self, folder: Path, cloud: Cloud) -> None:
        self.folder = folder
        self.cloud = cloud
        for name in ("state", "store", "tmp"):
            (folder / name).mkdir(parents=True, exist_ok=True)
        self._in_use = FileLock(str(folder / "in-use.lock"), thread_local=False)
        try:
            self._in_use.acquire(timeout=0)
        except Timeout:
            raise LabError("BackupGuard is already running; close the other window first") from None
        for left in (folder / "tmp").glob("backupguard-*"):  # by a backup that was stopped
            shutil.rmtree(left, ignore_errors=True)
        self.uploads = Uploads(folder / "uploads")
        self.activity = Activity(folder / "activity.jsonl")
        self._key = self._load_key()
        self._lock = threading.Lock()
        self._library: dict[str, dict[str, Any]] = self._load_library()
        self._cache: dict[Path, tuple[tuple[int, int], Any]] = {}

    def _load_key(self) -> tuple[str, str]:
        """Return the signing key of this workspace, made on the first start."""
        path = self.folder / ".env"
        if not path.exists():
            key = base64.b64encode(secrets.token_bytes(32)).decode()
            with open(path, "x", encoding="utf-8") as out:
                out.write("# Signs the backups made with the BackupGuard web app.\n"
                          "# Keep a copy: without this key they cannot be checked.\n"
                          f"HMAC_KEY_ID=web\nHMAC_KEY_B64={key}\n")
        values = _read_env_file(path)
        if not values.get("HMAC_KEY_B64"):
            raise LabError(f"the signing key is missing in {path}")
        return values.get("HMAC_KEY_ID") or "web", values["HMAC_KEY_B64"]

    def close(self) -> None:
        self.cloud.save_usage()
        self._in_use.release()

    # The list of datasets

    def _load_library(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads((self.folder / "library.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise LabError(f"{self.folder / 'library.json'} is damaged") from exc

    def _save(self) -> None:
        atomic_write_json(self.folder / "library.json", self._library)

    def get(self, dataset_id: str) -> dict[str, Any]:
        try:
            return self._library[dataset_id]
        except KeyError:
            raise LabError("no such dataset") from None

    def source(self, dataset_id: str) -> Source:
        entry = self.get(dataset_id)
        only = entry["only"]
        return Source(Path(entry["folder"]), None if only is None else tuple(only))

    def add(self, source: Source, kind: str, name: str | None = None, **more: Any) -> str:
        """Add files that are already on this computer. They are only read."""
        folder = Path(os.path.abspath(source.folder))
        mine = Path(os.path.abspath(self.folder))
        if kind in ("folder", "files") and (folder.is_relative_to(mine) or mine.is_relative_to(folder)
                                            and source.only is None):
            raise LabError("this folder holds BackupGuard's own data; choose another one")
        if not folder.is_dir():
            raise LabError("this folder is not there now")
        sizes = [path.stat().st_size for path in _Listed(source).values()]
        if not sizes:
            raise LabError("there are no files in it")
        if len(sizes) > MAX_FILES:
            raise LabError(f"it has {len(sizes):,} files; up to {MAX_FILES:,} are supported")
        name = (name or folder.name or "Dataset").strip()[:80]
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "dataset"
        if slug == "lab" or slug.startswith("lab-"):
            slug = f"my-{slug}"  # "lab-" marks the throwaway data of experiments in S3
        dataset_id = f"{slug}-{secrets.token_hex(3)}"
        with self._lock:
            self._library[dataset_id] = {
                "id": dataset_id, "name": name, "kind": kind, "folder": str(folder),
                "only": None if source.only is None else list(source.only),
                "files": len(sizes), "bytes": sum(sizes), "added": _now(), **more,
            }
            self._save()
        self.activity.add("datasets", "INFO", f"added {name}: {len(sizes):,} files, {sum(sizes):,} bytes")
        return dataset_id

    def remove(self, dataset_id: str) -> None:
        """Forget a dataset. Backups are never deleted, so it must not have any."""
        entry = self.get(dataset_id)
        if self.replicas(dataset_id):
            raise LabError("this dataset has backups, and BackupGuard never deletes backups")
        with self._lock:
            del self._library[dataset_id]
            self._save()
        if entry["kind"] in ("upload", "generated"):  # copies made by this program
            shutil.rmtree(long_path(Path(entry["folder"]).parent), ignore_errors=True)
        self.activity.add("datasets", "INFO", f"removed {entry['name']} from the list")

    def finish_upload(self, upload_id: str) -> str:
        upload, folder = self.uploads.finish(upload_id)
        return self.add(Source(folder), "upload", upload["name"])

    def listing(self, dataset_id: str) -> dict[str, Any]:
        """Return every file: in the source now, in the backup, and what L3 last said."""
        source = self.source(dataset_id)
        try:
            now = {name: path.stat() for name, path in _Listed(source).items()}
        except OSError:
            now = {}  # for example an unplugged drive: the backup is still shown
        replicas = self.replicas(dataset_id)
        checked = {
            r["kind"]: {f["file"]: f["status"] for f in (r["last_audit"] or {}).get("findings", [])
                        if f["file"] and f["key"]}
            for r in replicas
        }
        manifests = {r["kind"]: r["manifest"] for r in replicas}
        rows = []
        for name in sorted(set(now).union(*(m.files for m in manifests.values()))):
            entry = next((m.files[name] for m in manifests.values() if name in m.files), None)
            st = now.get(name)
            rows.append({
                "name": name,
                "size": st.st_size if st else entry.size,
                "modified": (st.st_mtime_ns if st else entry.mtime_ns) // 10**6,
                "present": st is not None,
                "chunks": len(entry.chunks) if entry else None,
                **{kind: (checked[kind].get(name) or "NOT_CHECKED") if name in m.files else "NO_COPY"
                   for kind, m in manifests.items()},
            })
        return {"files": rows, "replicas": [self._public(r) for r in replicas]}

    # Replicas, manifests and audits: read from what the command wrote

    def dataset_name(self, dataset_id: str, kind: str) -> str:
        return dataset_id if kind == LOCAL else f"{dataset_id}-cloud"

    def place(self, dataset_id: str) -> Place:
        return Place(self.folder, self.source(dataset_id), *self._key)

    def target(self, dataset_id: str, kind: str) -> Target:
        name = self.dataset_name(dataset_id, kind)
        if kind == LOCAL:
            return Target(LOCAL, name, str(self.folder / "store"))
        location = self._bucket_of(dataset_id) or self.cloud.location
        return Target(S3, name, location, self.cloud.environment(), self.cloud.config.upload_threads)

    def _bucket_of(self, dataset_id: str) -> str | None:
        """Return where the S3 replica was first made; it stays there."""
        path = self.folder / "state" / "datasets" / f"{self.dataset_name(dataset_id, S3)}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))["store"]
        except (OSError, ValueError, KeyError):
            return None

    def chain(self, dataset_id: str, kind: str) -> list[Manifest]:
        """Return the signed manifests, oldest first, after checking them."""
        name = self.dataset_name(dataset_id, kind)
        folder = self.folder / "state" / "manifests" / name
        if not (folder / "latest.json").exists():
            return []

        def read() -> list[Manifest]:
            keys = KeyStore()
            keys.add_key(*self._key)
            return ManifestStore(folder, keys, name).read_chain()

        try:
            return self._cached(folder / "latest.json", read)
        except ManifestError as exc:
            raise LabError(f"the signed records of this dataset cannot be trusted: {exc}") from exc

    def _cached(self, path: Path, read: Any) -> Any:
        st = path.stat()
        stamp = st.st_mtime_ns, st.st_size
        if path not in self._cache or self._cache[path][0] != stamp:
            self._cache[path] = stamp, read()
        return self._cache[path][1]

    def audits(self, dataset_id: str, kind: str) -> list[dict[str, Any]]:
        """Return a summary of each audit that ``verify`` wrote, newest first."""
        folder = self.folder / "state" / "audits" / self.dataset_name(dataset_id, kind)
        found = []
        for path in sorted(folder.glob("*.json"), reverse=True):
            try:
                found.append(self._cached(path, lambda: summary(self.audit(dataset_id, kind, path.stem))))
            except (OSError, ValueError, KeyError):
                continue  # a damaged log must not hide the others
        return found

    def audit(self, dataset_id: str, kind: str, audit_id: str) -> dict[str, Any]:
        """Return one audit exactly as ``verify`` wrote it, with its place added."""
        self.get(dataset_id)
        if kind not in (LOCAL, S3) or not _AUDIT.fullmatch(audit_id):
            raise LabError("no such audit")
        name = self.dataset_name(dataset_id, kind)
        path = self.folder / "state" / "audits" / name / f"{audit_id}.json"
        if not path.is_file():
            raise LabError("no such audit")
        audit = json.loads(path.read_text(encoding="utf-8"))
        return {**audit, "id": audit_id, "dataset": dataset_id, "kind": kind}

    def replicas(self, dataset_id: str) -> list[dict[str, Any]]:
        found = []
        for kind in (LOCAL, S3):
            chain = self.chain(dataset_id, kind)
            if chain:
                audits = self.audits(dataset_id, kind)
                found.append({
                    "kind": kind, "manifest": chain[-1], "versions": len(chain),
                    "location": self.target(dataset_id, kind).location if kind == S3 else None,
                    "last_audit": self.audit(dataset_id, kind, audits[0]["id"]) if audits else None,
                    "audits": len(audits),
                    "created": _time_of(self.folder / "state" / "manifests"
                                        / self.dataset_name(dataset_id, kind) / "latest.json"),
                    # Every version keeps its own copies of the files that changed.
                    "stored_bytes": sum({
                        r["key"]: r["size"] for m in chain for f in m.files.values() for r in f.replicas
                    }.values()),
                })
        return found

    @staticmethod
    def _public(replica: dict[str, Any]) -> dict[str, Any]:
        audit, manifest = replica["last_audit"], replica["manifest"]
        return {
            **{k: replica[k] for k in ("kind", "versions", "location", "audits", "stored_bytes",
                                        "created")},
            "version": manifest.manifest_version,
            "files": len(manifest.files), "bytes": sum(f.size for f in manifest.files.values()),
            "health": health(audit), "last_audit": summary(audit) if audit else None,
        }

    def versions(self, dataset_id: str, kind: str) -> list[dict[str, Any]]:
        """Return the signed versions, newest first. ``chain`` has checked all of them."""
        folder = self.folder / "state" / "manifests" / self.dataset_name(dataset_id, kind)
        shown, before = [], None
        for manifest in self.chain(dataset_id, kind):
            files = manifest.files
            old = before.files if before else {}
            shown.append({
                "version": manifest.manifest_version, "files": len(files),
                "bytes": sum(f.size for f in files.values()),
                "chunks": sum(len(f.chunks) for f in files.values()),
                "added": len(files.keys() - old.keys()), "removed": len(old.keys() - files.keys()),
                "changed": sum(files[n].sha256 != old[n].sha256 for n in files.keys() & old.keys()),
                "hash": manifest_hash(manifest), "previous": manifest.previous_manifest_hash,
                "key_id": manifest.hmac_key_id, "tag": manifest.hmac_tag,
                "created": _time_of(folder / f"v{manifest.manifest_version:06d}.json"),
            })
            before = manifest
        return shown[::-1]

    def describe(self, dataset_id: str, name: str) -> dict[str, Any]:
        """Return what is recorded about one file."""
        replicas = []
        for kind in (LOCAL, S3):
            chain = [m for m in self.chain(dataset_id, kind) if name in m.files]
            if not chain:
                continue
            entry, copy = chain[-1].files[name], chain[-1].files[name].replicas[0]
            history = []
            for audit in self.audits(dataset_id, kind)[:FILE_HISTORY]:
                full = self.audit(dataset_id, kind, audit["id"])
                history += [{**f, "started": audit["started"], "audit": audit["id"]}
                            for f in full["findings"] if f["file"] == name]
            replicas.append({
                "kind": kind, "key": copy["key"], "version_id": copy["version_id"],
                "bucket": self.target(dataset_id, kind).location if kind == S3 else None,
                "manifest_version": chain[-1].manifest_version, "size": entry.size,
                "sha256": entry.sha256, "algorithm": entry.chunking_algorithm,
                "chunks": [c["length"] for c in entry.chunks],
                "versions": [
                    {"version": m.manifest_version, "size": m.files[name].size,
                     "sha256": m.files[name].sha256, "key": m.files[name].replicas[0]["key"]}
                    for m in reversed(chain)
                ],
                "history": history,
            })
        return {"name": name, "replicas": replicas}

    def datasets(self) -> list[dict[str, Any]]:
        shown = []
        for dataset_id, entry in sorted(self._library.items(), key=lambda i: i[1]["added"]):
            try:
                replicas, problem = [self._public(r) for r in self.replicas(dataset_id)], None
            except LabError as exc:
                replicas, problem = [], str(exc)
            shown.append({
                **{k: entry.get(k) for k in ("id", "name", "kind", "files", "bytes", "added")},
                "folder": entry["folder"] if entry["kind"] in ("folder", "files") else None,
                "available": Path(entry["folder"]).is_dir(),
                "replicas": replicas, "problem": problem,
            })
        return shown

    def overview(self) -> dict[str, Any]:
        """Work out the dashboard from the newest manifests and audits."""
        datasets, statuses, history = self.datasets(), Counter(), []
        protected = files = failures = verified = 0
        for dataset in datasets:
            if dataset["replicas"]:
                first = dataset["replicas"][0]
                protected += first["bytes"]
                files += first["files"]
            for replica in dataset["replicas"]:
                audits = self.audits(dataset["id"], replica["kind"])
                history += [{**a, "name": dataset["name"]} for a in audits]
                if audits:
                    counts = Counter(audits[0]["copies"])
                    statuses.update(counts)
                    verified += counts[VERIFIED]
                    failures += sum(n for s, n in counts.items() if s in DAMAGED_OR_INCOMPLETE)
                    statuses["NOT_CHECKED"] += max(0, replica["files"] - counts.total())
                else:
                    statuses["NOT_CHECKED"] += replica["files"]
        history.sort(key=lambda a: a["started"], reverse=True)
        return {
            "datasets": len(datasets), "protected_bytes": protected, "files": files,
            "replicas": [
                {"dataset": d["id"], "name": d["name"], **{k: r[k] for k in (
                    "kind", "health", "stored_bytes", "files", "last_audit")}}
                for d in datasets for r in d["replicas"]
            ],
            "verified_files": verified, "failures": failures,
            "statuses": {k: v for k, v in sorted(statuses.items()) if v},
            "last_success": next((a for a in history if a["exit_code"] == 0), None),
            "history": history[:200],
            "disk": dict(zip(("total", "used", "free"), shutil.disk_usage(self.folder))),
        }

    def open(self, dataset_id: str, name: str, replica: str | None) -> Content:
        """Open an original or a stored copy. ``name`` only selects from known files."""
        if replica is None:
            path = _Listed(self.source(dataset_id)).get(name)
            if path is None:
                raise LabError("this file is not in the source now")
            return open_file(path)
        chain = self.chain(dataset_id, replica)
        if not chain or name not in chain[-1].files:
            raise LabError("there is no backup of this file")
        entry = chain[-1].files[name]
        if replica == LOCAL:
            return open_file(self.folder / "store" / entry.replicas[0]["key"])
        if self.target(dataset_id, S3).location != self.cloud.location:
            raise LabError("this replica is in another bucket than the one that is set now")
        return open_copy(self.cloud.store(), entry)


class WorkspaceJob(Job):
    """Backs up or checks one dataset, or generates one."""

    def __init__(self, workspace: Workspace) -> None:
        super().__init__()
        self.workspace = workspace
        self.progress: StepProgress | None = None
        self.current: dict[str, Any] | None = None
        self.log: deque[str] = deque(maxlen=500)
        self._work: dict[str, Any] = {}

    def prepare(self, work: dict[str, Any]) -> None:
        """``work``: action (backup, verify or generate) and what it needs."""
        action = work["action"]
        if action == "backup":
            if work["mode"] not in MODES:
                raise LabError("choose a storage mode")
            entry = self.workspace.get(work["dataset"])
            if S3 in MODES[work["mode"]]:
                self.workspace.cloud.require(entry["bytes"])
        elif action == "verify":
            entry = self.workspace.get(work["dataset"])
            kinds = [r["kind"] for r in self.workspace.replicas(work["dataset"])]
            work["kinds"] = [k for k in kinds if work.get("replica") in (None, k)]
            if not work["kinds"]:
                raise LabError("this dataset has no such backup yet")
            if S3 in work["kinds"]:
                self.workspace.cloud.require()
        else:
            entry = {"name": "synthetic files"}
        with self._lock:
            self._begin()
            self._work, self.progress = work, None
            self.current = {"action": action, "dataset": work.get("dataset"), "name": entry["name"],
                            "state": "RUNNING", "message": None, "started": _now()}
            self.log.clear()

    def run(self) -> None:
        action = self._work["action"]
        started = time.perf_counter()
        try:
            message = getattr(self, f"_{action}")()
            state = "DONE"
        except Cancelled:
            state, message = "CANCELLED", "cancelled"
        except (LabError, StoreError, OSError) as exc:
            state, message = "FAILED", str(exc)
        except BaseException:
            self.current.update(state="FAILED", message="unexpected error; see the server window")
            raise
        finally:
            if self.progress:
                self.progress.end()
                used = self.progress.summary()["cloud"]
                if used["requests"]:
                    self.workspace.cloud.used(**used)
            self.workspace.cloud.save_usage()
            self._end()
        self.current.update(state=state, message=message, seconds=time.perf_counter() - started)
        level = {"DONE": "SUCCESS", "CANCELLED": "WARNING", "FAILED": "ERROR"}[state]
        if message.startswith("PROBLEMS"):
            level = "ERROR"
        self.workspace.activity.add(action, level, f"{self.current['name']}: {message}")

    def _backup(self) -> str:
        work, workspace = self._work, self.workspace
        place = workspace.place(work["dataset"])
        sizes = [path.stat().st_size for path in place.originals().values()]
        largest = max(sizes, default=0)
        needed = largest + (sum(sizes) if LOCAL in MODES[work["mode"]] else 0)
        require_space(needed, workspace.folder)
        problems = []
        for kind in MODES[work["mode"]]:
            target = workspace.target(work["dataset"], kind)
            watch = self._watch(f"backup {kind}", sum(sizes), len(sizes), 5 * sum(sizes))
            result = engine.run_backup(place, self._cancel, self._output(kind), watch, target)
            self._used(watch)
            if result.exit_code > 1 or not workspace.chain(work["dataset"], kind):
                raise LabError(f"the {kind} backup failed (exit code {result.exit_code}); see the log")
            if result.exit_code:
                problems.append(kind)
        if problems:
            return f"PROBLEMS: some files could not be backed up ({', '.join(problems)}); see the log"
        return f"backed up to {' and '.join(MODES[work['mode']])}"

    def _verify(self) -> str:
        work, workspace = self._work, self.workspace
        place, answers = workspace.place(work["dataset"]), []
        for kind in work["kinds"]:
            manifest = workspace.chain(work["dataset"], kind)[-1]
            size = sum(f.size for f in manifest.files.values())
            watch = self._watch(f"verify {kind}", 2 * size, len(manifest.files))
            result = engine.run_verify(
                place, self._cancel, self._output(kind), None, watch,
                workspace.target(work["dataset"], kind),
            )
            self._used(watch)
            counts = Counter(f["status"] for f in result.findings)
            told = ", ".join(f"{n:,} {s}" for s, n in sorted(counts.items()))
            answers.append((result.exit_code, f"{kind}: {told}"))
        text = "; ".join(answer for _, answer in answers)
        return text if not any(code for code, _ in answers) else f"PROBLEMS FOUND. {text}"

    def _generate(self) -> str:
        spec: DatasetSpec = self._work["spec"]
        require_space(space_needed(spec.files()) // 2, self.workspace.folder)
        home = self.workspace.folder / "generated" / secrets.token_hex(8)
        folder = home / "files"
        folder.mkdir(parents=True)
        watch = self._watch("generate", spec.total_size, len(spec.files()))
        try:
            generate(spec, folder, self._cancel, watch.set_bytes)
            name = self._work.get("name") or f"Synthetic {spec.kind}, {spec.total_size / MIB:,.0f} MiB"
            self.current["dataset"] = self.workspace.add(Source(folder), "generated", name)
        except BaseException:
            shutil.rmtree(long_path(home), ignore_errors=True)
            raise
        return f"generated {len(spec.files()):,} files, seed {spec.seed}"

    def _watch(self, step: str, size: int, files: int, work: int | None = None) -> StepProgress:
        self.progress = StepProgress(step, size, files, work)
        return self.progress

    def _used(self, watch: StepProgress) -> None:
        used = watch.summary()["cloud"]
        if used["requests"] and not watch.counted:
            watch.counted = True
            self.workspace.cloud.used(**used)

    def _output(self, kind: str) -> engine.Output:
        hidden = str(self.workspace.folder)
        return lambda line: self.log.append(
            hide_identity(f"[{kind}] {line}".replace(hidden, "<workspace>"))
        )

    @property
    def uses_cloud(self) -> bool:
        return S3 in (*MODES.get(self._work.get("mode"), ()), *self._work.get("kinds", ()))

    def live(self) -> dict[str, Any]:
        return {
            "running": self.running, "current": self.current,
            "progress": self.progress.snapshot() if self.progress else None,
            "log": list(self.log)[-200:],
        }


class _Listed(dict):
    """The files of a source by name, listed when it is made."""

    def __init__(self, source: Source) -> None:
        super().__init__(Sandbox.originals(_Outside(source)))


def health(audit: dict[str, Any] | None) -> str:
    if audit is None:
        return "NOT_CHECKED"
    return {0: "HEALTHY", 2: "NOT_FULLY_CHECKED"}.get(audit["exit_code"], "PROBLEMS_FOUND")


def summary(audit: dict[str, Any]) -> dict[str, Any]:
    started, finished = (datetime.fromisoformat(audit[k]) for k in ("started", "finished"))
    return {
        **{k: audit[k] for k in ("id", "dataset", "kind", "level", "started", "manifest_version",
                                 "files_expected", "files_verified", "bytes_read", "exit_code")},
        "seconds": (finished - started).total_seconds(),
        # Findings about stored copies have a key; the others are about originals.
        "copies": dict(sorted(Counter(f["status"] for f in audit["findings"] if f["key"]).items())),
        "counts": dict(sorted(Counter(f["status"] for f in audit["findings"]).items())),
        "damaged": sum(f["status"] in DAMAGED_OR_INCOMPLETE | TRUST_FAILURE for f in audit["findings"]),
        "health": health(audit),
    }


def _time_of(path: Path) -> str:
    moment = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return moment.isoformat(timespec="seconds")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
