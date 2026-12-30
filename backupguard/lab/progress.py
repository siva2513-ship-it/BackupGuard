"""What a running step has really done so far, and what it costs.

Counts come from the process doing the work (``worker.py``); processor and
memory use come from the operating system. Nothing is estimated except the
remaining time, which is left out until there is enough to base it on.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import psutil

SAMPLE_SECONDS = 0.25
CHILDREN_SECONDS = 1.0  # listing child processes is slow on Windows
RELIABLE_SECONDS = 1.0
RELIABLE_SHARE = 0.05


class StepProgress:
    """Written by the threads of one step, read by the web server."""

    def __init__(
        self, step: str, total_bytes: int, total_files: int, work: int | None = None
    ) -> None:
        self.step = step
        self.total_bytes = total_bytes
        self.total_files = total_files
        self.done_bytes = 0
        self.done_files = 0
        # L3's findings so far, by file, and the bytes read of each stored copy.
        self.findings: dict[str, dict[str, Any]] = {}
        self.offsets: dict[str, int] = {}
        # What was done with the bytes (the names are in worker.py). A backup
        # handles every byte several times, so ``work`` is more than the size.
        self.phase: str | None = None
        self.phases: dict[str, int] = {}
        self.work = work or total_bytes
        self.cloud = {"uploaded": 0, "downloaded": 0, "requests": {}, "retries": 0}
        self.counted = False  # in the totals of cloud.py
        self._lock = threading.Lock()
        self._started = time.perf_counter()
        self._first_byte: float | None = None
        self._ended: float | None = None
        self._cpu_percent: float | None = None
        self._memory: int | None = None
        self._peak_memory: int | None = None
        self._cpu_seconds: float | None = None
        self._processes: list[psutil.Process] = []
        self._listed = self._sampled = 0.0
        self._cpu_before: float | None = None

    # Written while the step runs

    def set_bytes(self, done: int, _total: int = 0) -> None:
        with self._lock:
            self._set_bytes(done)

    def _set_bytes(self, done: int) -> None:
        if done and self._first_byte is None:
            self._first_byte = time.perf_counter()
        self.done_bytes = done

    def report(self, message: dict[str, Any]) -> None:
        """Take over one message from ``worker.py``."""
        with self._lock:
            if "bytes" in message:
                self._set_bytes(message["bytes"])
                self.done_files = message["files"]
                self.offsets.update(message["offsets"])
                self.findings.update((f["file"], f) for f in message["findings"])
                self.phase, self.phases = message["phase"], message["phases"]
                self.cloud = {name: message[name] for name in self.cloud}
                if self._first_byte is None and any(self.phases.values()):
                    self._first_byte = time.perf_counter()
            if "cpu_seconds" in message:  # the exact figures, at the end
                self._cpu_seconds = message["cpu_seconds"]
                self._peak_memory = max(self._peak_memory or 0, message["peak_memory"])

    def sample(self, pid: int) -> None:
        """Measure the process and its children, at most every ``SAMPLE_SECONDS``."""
        now = time.perf_counter()
        if now - self._sampled < SAMPLE_SECONDS:
            return
        try:
            if now - self._listed >= CHILDREN_SECONDS:
                main = psutil.Process(pid)
                self._processes = [main, *main.children(recursive=True)]
                self._listed = now
                self._cpu_before = None  # other processes: start counting again
            cpu = memory = 0
            for process in self._processes:
                times = process.cpu_times()
                cpu += times.user + times.system
                memory += process.memory_info().rss
        except psutil.Error:
            self._listed = 0.0  # one of them has ended: list them again next time
            return
        with self._lock:
            if self._cpu_before is not None:
                self._cpu_percent = 100 * (cpu - self._cpu_before) / (now - self._sampled)
            self._cpu_before, self._sampled = cpu, now
            self._cpu_seconds = max(self._cpu_seconds or 0, cpu)
            self._memory = memory
            self._peak_memory = max(self._peak_memory or 0, memory)

    def end(self) -> None:
        with self._lock:
            if self._ended is None:
                self._ended = time.perf_counter()

    # Read by others

    def live(self) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
        with self._lock:
            return dict(self.findings), dict(self.offsets)

    def summary(self) -> dict[str, Any]:
        """Return the figures to keep when the step has ended."""
        with self._lock:
            seconds = (self._ended or time.perf_counter()) - self._started
            cpu = self._cpu_seconds
            return {
                "seconds": seconds,
                "bytes": self.done_bytes,
                "bytes_per_second": self.done_bytes / seconds if seconds and self.done_bytes else None,
                # Percent of one processor core, over the whole step.
                "cpu_percent": 100 * cpu / seconds if cpu is not None and seconds else None,
                "peak_memory": self._peak_memory,
                "cloud": dict(self.cloud),
                "phases": dict(self.phases),
            }

    def snapshot(self) -> dict[str, Any]:
        """Return what the page shows now."""
        with self._lock:
            now = self._ended or time.perf_counter()
            # Some reads are repeated, so the count can pass the total.
            done = min(self.done_bytes, self.total_bytes)
            worked = min(sum(self.phases.values()) or done, self.work)
            share = worked / self.work if self.work else None
            reading = now - self._first_byte if self._first_byte else 0
            speed = self.done_bytes / reading if reading > 0.1 else None
            reliable = (
                self._ended is None and share is not None
                and share >= RELIABLE_SHARE and reading >= RELIABLE_SECONDS
            )
            return {
                "step": self.step,
                "running": self._ended is None,
                "done_bytes": done,
                "total_bytes": self.total_bytes,
                "done_files": self.done_files,
                "total_files": self.total_files,
                "elapsed": now - self._started,
                "bytes_per_second": speed,
                "remaining": (self.work - worked) * reading / worked if reliable else None,
                "share": share,
                "phase": self.phase if self._ended is None else None,
                "phases": dict(self.phases),
                "cloud": dict(self.cloud),
                "cpu_percent": self._cpu_percent,
                "memory": self._memory,
                "peak_memory": self._peak_memory,
            }
