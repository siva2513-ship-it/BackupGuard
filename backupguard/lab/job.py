"""Work that runs whole experiments one after another and can be cancelled."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .dataset_generator import Cancelled, DatasetSpec
from .experiment import Experiment
from .fault_injector import FaultSpec
from .sandbox import LabError
from .verification_adapter import LOCAL, S3

MOCK = "mock"  # an S3 stand-in on this computer

log = logging.getLogger(__name__)


class Job:
    """Subclasses queue work in ``prepare()`` and do it in ``run()``."""

    def __init__(self, root: Path | None = None, cloud: Any = None) -> None:
        self._root = root
        self._cloud = cloud  # the user's bucket, used only if they choose real S3
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._active = False
        self._experiment: Experiment | None = None  # the one running now

    @property
    def running(self) -> bool:
        return self._active

    def cancel(self) -> bool:
        """Ask the running work to stop. Returns False if nothing is running."""
        with self._lock:
            if not self._active:
                return False
            self._cancel.set()
            experiment = self._experiment
        if experiment:
            experiment.cancel()
        return True

    def _begin(self) -> None:
        """Call with the lock held, when new work has been queued."""
        self._cancel.clear()
        self._active = True

    def _end(self) -> None:
        with self._lock:
            self._active = False

    def _check_storage(self, storage: str, upload_bytes: int = 0) -> None:
        if storage == S3:
            if self._cloud is None:
                raise LabError("cloud storage is not available here")
            self._cloud.require(upload_bytes)

    @contextmanager
    def _storage(self, storage: str) -> Iterator[Any]:
        """Provide the cloud for a run: the user's own, a mocked one, or none."""
        self.uses_cloud = storage == S3
        if storage != MOCK:
            yield self._cloud if storage == S3 else None
            return
        from .mock_s3 import start  # only here: it is large and not always installed

        mock = start()
        try:
            yield mock
        finally:
            mock.close()

    uses_cloud = False

    @contextmanager
    def _sandboxed(self, cloud: Any = None) -> Iterator[Experiment]:
        """Provide a new experiment and delete its files afterwards."""
        exp = self._experiment = Experiment(self._root, cloud)
        try:
            yield exp
        finally:
            self._experiment = None
            try:
                exp.reset()
            except (LabError, OSError):
                log.exception("the files of an experiment could not be deleted")

    def _perform(
        self, exp: Experiment, dataset: DatasetSpec, fault: FaultSpec | None, mode: str = LOCAL
    ) -> None:
        """Generate, back up, damage and verify, stopping as soon as asked to."""
        for step in (
            lambda: exp.generate(dataset),
            exp.create_backup if mode == LOCAL else lambda: exp.create_backup(mode),
            lambda: exp.inject_fault(fault) if fault else None,
            exp.verify,
        ):
            if self._cancel.is_set():
                raise Cancelled("cancelled")
            step()
