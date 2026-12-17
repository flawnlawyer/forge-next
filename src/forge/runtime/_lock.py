"""Per-home runtime lock: only one process may run (and recover) jobs for a FORGE home.

Uses an OS lock on an open handle (Windows ``msvcrt.locking`` on a byte far past the content,
POSIX ``fcntl.flock``), so the OS releases it when the process dies: no stale locks. The file
holds ``{"pid", "started_at", "host"}`` for diagnostics only; the lock itself is authoritative.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from ..contracts.errors import RuntimeFailure

_WIN_LOCK_OFFSET = 1 << 30   # lock a byte beyond the diagnostics text so others can still read it


class RuntimeLocked(RuntimeFailure):
    """Another live process holds ``<home>/runtime.lock`` (code: ``runtime_error``)."""


def _try_lock(fh: Any) -> bool:
    if sys.platform == "win32":
        import msvcrt
        fh.seek(_WIN_LOCK_OFFSET)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fh: Any) -> None:
    if sys.platform == "win32":
        import msvcrt
        fh.seek(_WIN_LOCK_OFFSET)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def read_holder(path: Path) -> Dict[str, Any]:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").strip("\x00 \r\n")
        return json.loads(text) if text else {}
    except (OSError, ValueError):
        return {}


class RuntimeLock:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self._fh: Optional[Any] = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self) -> None:
        if self._fh is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        if not _try_lock(fh):
            fh.close()
            h = read_holder(self.path)
            started = h.get("started_at")
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)) if started else "unknown time"
            raise RuntimeLocked(
                "another FORGE runtime is active for this home (pid %s on %s, started %s; lock %s). "
                "Stop it (e.g. the running `forge worker` / `forge dashboard`) or use a different --home."
                % (h.get("pid", "?"), h.get("host", "?"), when, self.path),
                details={"lock": str(self.path), "holder": h})
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({"pid": os.getpid(), "started_at": time.time(),
                                 "host": socket.gethostname()}).encode("utf-8"))
            fh.flush()
        except OSError:
            pass  # diagnostics only
        self._fh = fh

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            _unlock(fh)
        except OSError:
            pass
        finally:
            fh.close()


def lock_path_for(store: Any) -> Optional[str]:
    """``<dir of the DB file>/runtime.lock`` for file stores; None for in-memory stores."""
    p = getattr(store, "path", None)
    if not p or p == ":memory:" or str(p).startswith("file:"):
        return None
    return str(Path(p).resolve().parent / "runtime.lock")
