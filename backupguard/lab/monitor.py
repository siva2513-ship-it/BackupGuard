"""Measures this computer and this program once a second."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

import psutil

KEPT = 300  # samples


class Monitor:
    def __init__(self, pause: float = 1.0) -> None:
        self.samples: deque[dict[str, Any]] = deque(maxlen=KEPT)
        self.memory_total = psutil.virtual_memory().total
        self.processors = psutil.cpu_count() or 1
        self._pause = pause
        self._stop = threading.Event()
        self._process = psutil.Process()
        self._times: dict[tuple[int, float], float] = {}  # processor time by process
        self._before = self._counters()
        psutil.cpu_percent()  # the first call only sets the start
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    @staticmethod
    def _counters() -> tuple[float, int, int, int, int]:
        disk, net = psutil.disk_io_counters(), psutil.net_io_counters()
        return (time.perf_counter(), disk.read_bytes if disk else 0, disk.write_bytes if disk else 0,
                net.bytes_sent if net else 0, net.bytes_recv if net else 0)

    def _run(self) -> None:
        while not self._stop.wait(self._pause):
            self.samples.append(self.sample())

    def sample(self) -> dict[str, Any]:
        now = self._counters()
        seconds = max(now[0] - self._before[0], 1e-6)
        rates = [max(0, (a - b) / seconds) for a, b in zip(now[1:], self._before[1:])]
        self._before = now
        used, memory, workers, times = 0.0, 0, 0, {}
        for process in [self._process, *self._children()]:
            try:
                key = process.pid, process.create_time()
                cpu = process.cpu_times()
                times[key] = cpu.user + cpu.system
                memory += process.memory_info().rss
            except psutil.Error:
                continue  # it has just ended
            used += times[key] - self._times.get(key, 0.0 if self._times else times[key])
            workers += process.pid != self._process.pid
        self._times = times
        return {
            "time": time.time(),
            "system_cpu": psutil.cpu_percent(), "system_memory": psutil.virtual_memory().used,
            "disk_read": rates[0], "disk_write": rates[1], "sent": rates[2], "received": rates[3],
            # Share of the whole computer, like the system figure.
            "app_cpu": 100 * used / seconds / self.processors, "app_memory": memory,
            "workers": workers,
        }

    def _children(self) -> list[psutil.Process]:
        try:
            return self._process.children(recursive=True)
        except psutil.Error:
            return []

    def report(self, after: float = 0.0) -> dict[str, Any]:
        return {
            "memory_total": self.memory_total, "processors": self.processors,
            "samples": [s for s in list(self.samples) if s["time"] > after],
        }
