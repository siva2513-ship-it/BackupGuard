"""Work that runs whole experiments one after another and can be cancelled."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .dataset_generator import Cancelled, DatasetSpec
from .experiment import Experiment
from .fault_injector import FaultSpec
from .sandbox import LabError

log = logging.getLogger(__name__)


class Job:
    """Subclasses queue work in ``prepare()`` and do it in ``run()``."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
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

    @contextmanager
    def _sandboxed(self) -> Iterator[Experiment]:
        """Provide a new experiment and delete its files afterwards."""
        exp = self._experiment = Experiment(self._root)
        try:
            yield exp
        finally:
            self._experiment = None
            try:
                exp.reset()
            except (LabError, OSError):
                log.exception("the files of an experiment could not be deleted")

    def _perform(self, exp: Experiment, dataset: DatasetSpec, fault: FaultSpec | None) -> None:
        """Generate, back up, damage and verify, stopping as soon as asked to."""
        for step in (
            lambda: exp.generate(dataset),
            exp.create_backup,
            lambda: exp.inject_fault(fault) if fault else None,
            exp.verify,
        ):
            if self._cancel.is_set():
                raise Cancelled("cancelled")
            step()
