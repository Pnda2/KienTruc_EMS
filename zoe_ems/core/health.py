"""Bounded telemetry and inexpensive host/cgroup metrics."""
from __future__ import annotations

import ctypes
import os
import shutil
from collections import deque
from pathlib import Path

MIB = 1024 * 1024


def clock_synced() -> bool | None:
    """Kernel NTP state via adjtimex (works for timesyncd and chrony). None when unknown (not Linux)."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        buffer = ctypes.create_string_buffer(512)  # struct timex with modes=0: read only
        return libc.adjtimex(buffer) != 5  # TIME_ERROR: clock not synchronized
    except (OSError, AttributeError, TypeError):
        return None


class Health:
    def __init__(self, directory: Path, limits: dict):
        self.directory, self.limits = directory, limits
        self.telemetry: deque[dict] = deque(maxlen=900)
        self.metrics: dict = {}
        self.previous_cpu: tuple[int, int] | None = None
        self.cgroup = None
        self.reduced = False
        try:
            relative = Path("/proc/self/cgroup").read_text().split("0::", 1)[1].strip().lstrip("/")
            self.cgroup = Path("/sys/fs/cgroup") / relative
        except (OSError, IndexError):
            pass

    @staticmethod
    def _number(path: Path) -> int | None:
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            return None

    def sample(self) -> dict:
        cpu = None
        try:
            values = [int(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
            total, idle = sum(values), sum(values[3:5])
            if self.previous_cpu and total > self.previous_cpu[0]:
                cpu = round(100 * (1 - (idle - self.previous_cpu[1]) / (total - self.previous_cpu[0])), 1)
            self.previous_cpu = total, idle
        except (OSError, IndexError, ValueError):
            pass
        memory = self._number(self.cgroup / "memory.current") if self.cgroup else None
        try:
            available = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, ValueError, OSError):
            available = None
        temp = self._number(Path("/sys/class/thermal/thermal_zone0/temp"))
        free = shutil.disk_usage(self.directory).free
        database = 0
        for path in self.directory.glob("*.db*"):
            try:
                database += path.stat().st_size
            except OSError:
                pass
        return {"cpu_pct": cpu, "memory_mib": None if memory is None else round(memory / MIB, 1),
                "host_available_mib": None if available is None else round(available / MIB, 1),
                "temperature_c": None if temp is None else temp / 1000,
                "disk_free_mib": round(free / MIB, 1), "database_mib": round(database / MIB, 2),
                "clock_synced": clock_synced()}

    def update(self, metrics: dict) -> None:
        self.metrics = metrics
        settings = self.limits
        self.reduced = any(metrics[key] is not None and predicate(metrics[key]) for key, predicate in (
            ("cpu_pct", lambda x: x >= 90),
            ("memory_mib", lambda x: x >= settings["memory_reduce_mib"]),
            ("host_available_mib", lambda x: x < 128),
            ("temperature_c", lambda x: x >= settings["temp_reduce_c"]),
            ("disk_free_mib", lambda x: x < settings["disk_min_mib"] * 2),
        ))
        if self.reduced:
            while len(self.telemetry) > 60:
                self.telemetry.popleft()
