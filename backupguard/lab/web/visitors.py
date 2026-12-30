"""Each visitor has their own experiment, kept in memory while they use it."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable

from ..benchmark import Benchmark
from ..edge_cases import Suite
from ..experiment import Experiment, InvalidAction, State
from ..job import Job
from ..scaling import Scaling
from ..sandbox import LabError
from ..stress import StressTest
from ..workspace import Workspace, WorkspaceJob
from .settings import Settings

log = logging.getLogger(__name__)
UNUSED_SECONDS = 60


class ServerBusy(LabError):
    """No free place now; trying again later may work."""


class Visitor:
    def __init__(
        self, settings: Settings, slots: threading.Semaphore, workspace: Workspace | None = None
    ) -> None:
        self.experiment = Experiment(settings.root, workspace.cloud if workspace else None)
        if workspace:
            self.experiment.listener = workspace.activity
        # The other pages. They make their own sandboxes.
        self.suite = Suite(settings.root)
        self.stress = StressTest(settings.root)
        self.benchmark = Benchmark(settings.root, workspace.cloud if workspace else None)
        self.scaling = Scaling(settings.root, workspace.cloud if workspace else None)
        self.library = WorkspaceJob(workspace) if workspace else None
        self.token = secrets.token_urlsafe(32)  # sent back with every change
        self.message: str | None = None  # why the last action did not work
        self.last_seen = time.monotonic()
        self.streams = 0
        self.closed = False
        # Held while files are read or deleted, so the two never overlap.
        self.lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._slots = slots
        self._limit = settings.max_run_minutes * 60

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def allowed(self) -> list[str]:
        actions = self.experiment.allowed_actions()
        # Between the end of a step and the end of its thread nothing may start.
        return sorted(actions & {"cancel"} if self.busy else actions)

    def start(self, action: str, call: Callable[[], object]) -> None:
        """Run ``call`` in the background, if ``action`` is allowed now."""
        with self.lock:
            if self.closed or action not in self.allowed():
                state = self.experiment.state.value
                raise InvalidAction(f"cannot {action} while the experiment is {state}")
            self._launch(call)

    @property
    def running_job(self) -> str | None:
        jobs = {"edge cases": self.suite, "stress test": self.stress, "benchmark": self.benchmark,
                "scaling": self.scaling, "dataset": self.library}
        return next((name for name, job in jobs.items() if job and job.running), None)

    def stop_cloud(self) -> bool:
        """Cancel what is running, if it uses S3."""
        progress = self.experiment.progress
        if self.library and self.library.running and self.library.uses_cloud:
            return self.library.cancel()
        for job in (self.benchmark, self.scaling):
            if job.running and job.uses_cloud:
                return job.cancel()
        if self.experiment.uses_cloud and progress and self.experiment.cancel():
            return True
        return False

    def start_job(self, job: Job, work: object) -> None:
        """Run ``job`` in the background. A visitor runs one thing at a time."""
        with self.lock:
            if self.closed or self.busy:
                raise InvalidAction("wait until the running operation has ended, or cancel it")
            self._launch(job.run, lambda: job.prepare(work))

    def _launch(
        self, call: Callable[[], object], prepare: Callable[[], None] | None = None
    ) -> None:
        if not self._slots.acquire(blocking=False):
            raise ServerBusy("the server is busy with another experiment; try again soon")
        try:
            if prepare:  # only now, when it is certain to run
                prepare()
        except BaseException:
            self._slots.release()
            raise
        self.message = None
        self._thread = threading.Thread(target=self._run, args=(call,), daemon=True)
        self._thread.start()

    def _run(self, call: Callable[[], object]) -> None:
        timer = threading.Timer(self._limit, self._too_long)
        timer.daemon = True
        timer.start()
        try:
            call()
        except LabError as exc:
            self.message = str(exc)
        except Exception:
            log.exception("a Lab operation failed")
            self.message = "unexpected error; see the log"
        finally:
            timer.cancel()
            self._slots.release()

    def _too_long(self) -> None:
        self._cancel_jobs()
        if self.experiment.cancel():
            self.experiment.log("WARNING", f"stopped: longer than {self._limit // 60} minutes")

    def _cancel_jobs(self) -> None:
        for job in (self.suite, self.stress, self.benchmark, self.scaling, self.library):
            if job:
                job.cancel()

    def reset(self) -> None:
        with self.lock:
            if self.busy:
                raise InvalidAction("cancel the running operation first")
            self.experiment.reset()
            self.message = None

    def close(self) -> None:
        """Stop whatever is running and delete the experiment."""
        self.closed = True
        self.experiment.cancel()
        self._cancel_jobs()
        if self._thread:
            self._thread.join(timeout=30)
        try:
            self.reset()
        except (LabError, OSError):
            log.exception("an experiment could not be deleted; it is removed at the next start")


class Visitors:
    def __init__(self, settings: Settings, workspace: Workspace | None = None) -> None:
        self._settings = settings
        self._workspace = workspace
        self._slots = threading.Semaphore(settings.max_running)
        self._by_id: dict[str, Visitor] = {}
        self._lock = threading.Lock()

    def add(self) -> tuple[str, Visitor]:
        """Return a new visitor and the secret id for their cookie."""
        with self._lock:
            if len(self._by_id) >= self._settings.max_visitors:
                self._drop_unused()
            if len(self._by_id) >= self._settings.max_visitors:
                raise ServerBusy("all places are taken; try again in a few minutes")
            visitor_id = secrets.token_urlsafe(32)
            visitor = self._by_id[visitor_id] = Visitor(
                self._settings, self._slots, self._workspace
            )
            return visitor_id, visitor

    def get(self, visitor_id: str | None) -> Visitor | None:
        with self._lock:
            visitor = self._by_id.get(visitor_id or "")
        if visitor:
            visitor.last_seen = time.monotonic()
        return visitor

    def remove(self, visitor_id: str) -> None:
        with self._lock:
            visitor = self._by_id.pop(visitor_id, None)
        if visitor:
            visitor.close()

    def stop_cloud(self) -> int:
        with self._lock:
            everyone = list(self._by_id.values())
        return sum(visitor.stop_cloud() for visitor in everyone)

    def remove_idle(self) -> None:
        oldest = time.monotonic() - self._settings.idle_minutes * 60
        with self._lock:
            idle = [i for i, v in self._by_id.items() if v.last_seen < oldest and not v.busy and not v.streams]
        for visitor_id in idle:
            self.remove(visitor_id)

    def remove_all(self) -> None:
        with self._lock:
            everyone = list(self._by_id)
        for visitor_id in everyone:
            self.remove(visitor_id)

    def _drop_unused(self) -> None:
        """Free the places of visitors who left without starting anything."""
        limit = time.monotonic() - UNUSED_SECONDS
        for visitor_id, v in list(self._by_id.items()):
            if v.experiment.state == State.IDLE and not v.streams and v.last_seen < limit:
                v.closed = True
                del self._by_id[visitor_id]
