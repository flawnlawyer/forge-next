"""Shared helpers for tests/resources (unique module name: tests/ has no __init__.py)."""
import queue
import sys
import threading
import time

import pytest

from forge.resources import _winapi

MiB = 1024 * 1024
MIN_AVAILABLE = 2 * 1024 * MiB

windows_only = pytest.mark.skipif(not _winapi.IS_WINDOWS, reason="Windows-only")


def available_bytes():
    from forge.resources.monitor import SystemMonitor
    return SystemMonitor(use_psutil=False).snapshot().mem_available


class LineQueue:
    """Read a text stream on a thread; wait for lines with a timeout."""

    def __init__(self, stream):
        self.q = queue.Queue()
        self.lines = []
        self.t = threading.Thread(target=self._run, args=(stream,), daemon=True)
        self.t.start()

    def _run(self, stream):
        try:
            for line in stream:
                self.q.put(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        self.q.put(None)

    def get(self, timeout=10.0):
        end = time.monotonic() + timeout
        while True:
            rem = end - time.monotonic()
            if rem <= 0:
                return None
            try:
                item = self.q.get(timeout=rem)
            except queue.Empty:
                return None
            if item is None:
                return None
            self.lines.append(item)
            return item


PY = sys.executable
