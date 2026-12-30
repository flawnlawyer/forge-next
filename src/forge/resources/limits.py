"""Process limits for untrusted child process trees.

Windows (Job Object, design from M0 evidence, see ``docs/modules/resources.md``):

1. Create a Job Object with KILL_ON_JOB_CLOSE, a completion port for notifications, a
   per-process committed-memory limit, a **job-wide user CPU-time limit (set before the child
   is assigned)**, an optional CPU-rate hard cap and an optional active-process limit.
2. Start the child with ``CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP``, assign
   ``Popen._handle`` to the job, then resume it with ``ntdll.NtResumeProcess``. The child is
   therefore in the job before it executes a single instruction, and everything it spawns
   (e.g. Chromium) inherits the job.
3. A supervisor thread polls job accounting every 20 ms and terminates the WHOLE job when
   ``cpu_time_s`` (user+kernel, all processes) or ``wall_timeout_s`` (lifetime) is exceeded or
   the cancel callback returns True. When the main child exits, stragglers are terminated.

POSIX: new session (``start_new_session``), ``RLIMIT_CPU`` per process as a backstop,
``RLIMIT_AS`` only when explicitly requested (``rlimit_as=True``; Chromium reserves huge
virtual ranges and breaks under it), and a supervisor polling RSS/CPU of the session via
``/proc`` that kills on violation. On Linux ``RLIMIT_DATA`` also caps each process in the
kernel (private writable memory, not address space that is only reserved). Without it a child
could allocate past the cap between two polls. The sum over the tree is still polled (100 ms
scans) and can miss short spikes. Processes that call ``setsid`` are counted and killed as long
as their parents live (Chromium does this); one whose parent has ended escapes the polling.

``killed_by`` attribution: "wall_timeout", "cpu_time", "cancel" are exact (FORGE killed the
tree, or the job CPU-time limit fired: exit code 0xC0000044 / END_OF_JOB_TIME). "memory" on
Windows is best-effort: the job limit makes allocations FAIL, it does not kill. We report
"memory" when the job posted a PROCESS/JOB_MEMORY_LIMIT notification (or, without a
completion port, the kernel peak reached >= 95 % of the cap) AND the child exited non-zero.
A child that catches the allocation failure and exits 0 is reported with killed_by None and
``stats()["memory_limit_hits"] > 0``.
"""
from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from forge.contracts.errors import LimitsUnavailable, ValidationError
from forge.contracts.types import LimitedRunResult, ProcessLimits

from . import _procfs, _winapi

PIPE = subprocess.PIPE
DEVNULL = subprocess.DEVNULL

POLL_S = 0.020                 # supervisor period (M0: stops a child within one 15.625 ms tick)
POSIX_GROUP_SCAN_EVERY = 5     # full /proc scan every 5 polls (100 ms)
KILL_EXIT_CODE = 137           # exit code FORGE uses when it terminates a job (128 + SIGKILL)
STOP_GRACE_S = 10.0            # extra time a wait() allows beyond wall_timeout_s
MAX_CAPTURE_CHARS = 8 * 1024 * 1024

log = logging.getLogger(__name__)

KILL_REASONS = ("wall_timeout", "cpu_time", "memory", "cancel")
_SIGKILL = int(getattr(signal, "SIGKILL", 9))


def _validate(argv: Sequence[str], limits: ProcessLimits) -> List[str]:
    if isinstance(argv, (str, bytes)) or not argv:
        raise ValidationError("argv must be a non-empty sequence of strings (no shell)")
    out = [os.fspath(a) for a in argv]
    if not all(isinstance(a, str) for a in out):
        raise ValidationError("argv items must be str")
    for name in ("memory_bytes", "cpu_time_s", "cpu_rate_cores"):
        v = getattr(limits, name)
        if v is not None and not v > 0:
            raise ValidationError("ProcessLimits.%s must be > 0 or None" % name, details={name: v})
    if not limits.wall_timeout_s or not limits.wall_timeout_s > 0:
        raise ValidationError("ProcessLimits.wall_timeout_s must be > 0")
    if limits.max_processes is not None and limits.max_processes < 1:
        raise ValidationError("ProcessLimits.max_processes must be >= 1 or None")
    return out


def _polled_memory_cap(limits: ProcessLimits) -> Optional[int]:
    """Cap on the summed memory of the tree on POSIX: the smaller of ``memory_bytes`` and ``job_memory_bytes``."""
    if limits.memory_bytes is None or limits.job_memory_bytes is None:
        return limits.memory_bytes
    return min(limits.memory_bytes, limits.job_memory_bytes)


def _posix_supported() -> bool:
    if _winapi.IS_WINDOWS:
        return False
    try:
        import resource  # noqa: F401
    except ImportError:
        return False
    return hasattr(os, "killpg")


def limits_supported() -> dict:
    """What this platform can enforce. Never raises."""
    notes: List[str] = []
    if _winapi.IS_WINDOWS:
        try:
            _winapi.Job().close()
            ok = True
        except Exception as exc:
            ok = False
            notes.append("cannot create a Job Object: %r" % exc)
        if ok:
            notes += ["memory: Job Object per-process commit limit (allocation fails at the cap)",
                      "cpu_time: job-wide CPU-time limit set before the child runs + 20 ms supervisor",
                      "cpu_rate: Job Object CPU-rate hard cap (holds on average; a run that exceeds it reports cpu_rate_exceeded)",
                      "children inherit the job; the whole tree is killed together"]
        return {"memory": ok, "cpu_time": ok, "cpu_rate": ok, "max_processes": ok, "wall_timeout": True,
                "platform": "windows-job-object", "notes": notes}
    if _posix_supported():
        procfs = _procfs.available()
        notes.append("cpu_time: RLIMIT_CPU per process + supervisor on the session's summed CPU")
        if procfs:
            notes.append("memory: RLIMIT_DATA per process (Linux) + supervisor summing the tree's memory every 100 ms via "
                         "/proc (can miss short spikes of the sum); RLIMIT_AS only when rlimit_as=True (breaks Chromium)")
        else:
            notes.append("memory: no /proc; enforceable only with rlimit_as=True")
        notes.append("cpu_rate and max_processes are not enforced on POSIX (would need cgroups)")
        return {"memory": procfs, "cpu_time": True, "cpu_rate": False, "max_processes": False,
                "wall_timeout": True, "platform": "posix-rlimit-supervisor", "notes": notes}
    return {"memory": False, "cpu_time": False, "cpu_rate": False, "max_processes": False,
            "wall_timeout": False, "platform": sys.platform,
            "notes": ["no Job Objects and no POSIX resource module"]}


# ============================================================ limited process
class LimitedProcess:
    """A child process tree running under ``ProcessLimits``. Use as a context manager.

    Created by :func:`spawn_limited`. ``popen`` gives access to the child's pipes.
    """

    def __init__(self, popen: subprocess.Popen, limits: ProcessLimits, *, backend: "_Backend",
                 cancel: Optional[Callable[[], bool]] = None) -> None:
        self.popen = popen
        self.pid = popen.pid
        self.limits = limits
        self._backend = backend
        self._cancel = cancel
        self._lock = threading.Lock()
        self._killed_by: Optional[str] = None
        self._started = time.monotonic()
        self._ended: Optional[float] = None
        self._cpu_s: Optional[float] = None
        self._peak: Optional[int] = None
        self._active = 1
        self._memory_hits = 0
        self._polls = 0
        self._kill_at: Optional[float] = None
        self._cpu_at_kill: Optional[float] = None
        self._done = threading.Event()
        self._stop = threading.Event()
        self._closed = False
        self.stdout_text = ""
        self.stderr_text = ""
        self._thread = threading.Thread(target=self._supervise, name="forge-limits-%d" % self.pid,
                                        daemon=True)
        self._thread.start()

    # ------------------------------------------------------------- supervisor
    def _supervise(self) -> None:
        lim, polled_cap = self.limits, _polled_memory_cap(self.limits)
        try:
            while True:
                if self.popen.poll() is not None:
                    break
                self._polls += 1
                self._sample(full=(self._polls % POSIX_GROUP_SCAN_EVERY == 1))
                elapsed = time.monotonic() - self._started
                if lim.cpu_time_s is not None and self._cpu_s is not None and self._cpu_s >= lim.cpu_time_s:
                    self.kill("cpu_time")
                elif self._backend.polls_memory and polled_cap is not None and \
                        self._backend.last_rss is not None and self._backend.last_rss > polled_cap:
                    self.kill("memory")
                elif elapsed >= lim.wall_timeout_s:
                    self.kill("wall_timeout")
                elif self._cancel is not None:
                    try:
                        if self._cancel():
                            self.kill("cancel")
                    except Exception:
                        pass
                if self._stop.wait(POLL_S):
                    # close() requested: kill and fall through to reaping
                    self.kill("cancel")
                    try:
                        self.popen.wait(timeout=STOP_GRACE_S)
                    except subprocess.TimeoutExpired:
                        pass
                    break
        except Exception:  # supervisor must never die silently with the child running
            self.kill("cancel")
        finally:
            self._finish()

    def _sample(self, full: bool) -> None:
        try:
            u = self._backend.usage(full=full)
        except Exception:
            return
        if u.get("cpu_s") is not None:
            self._cpu_s = max(self._cpu_s or 0.0, float(u["cpu_s"]))
        if u.get("peak") is not None:
            self._peak = max(self._peak or 0, int(u["peak"]))
        if u.get("active") is not None:
            self._active = int(u["active"])
        self._memory_hits += int(u.get("memory_hits", 0))

    def _finish(self) -> None:
        try:
            if self._ended is None:
                self._ended = time.monotonic()
            try:
                self.popen.wait(timeout=STOP_GRACE_S)
            except subprocess.TimeoutExpired:
                self._backend.kill_tree()
                try:
                    self.popen.wait(timeout=STOP_GRACE_S)
                except subprocess.TimeoutExpired:
                    pass
            self._sample(full=True)
            if self.limits.kill_on_close:
                self._backend.kill_tree()   # stragglers (grandchildren) die with the main child
            self._attribute()
            self._check_cpu_rate()
        finally:
            self._done.set()

    def _check_cpu_rate(self) -> None:
        """Say so if the CPU-rate cap did not hold. Windows accepted it without an error on a computer where it had no effect."""
        cap = self._backend.applied.get("cpu_rate_cores")
        if cap is None or self._cpu_s is None or self._ended is None:
            return
        wall = self._ended - self._started
        # Generous: the cap holds on average, and short runs and the 15.6 ms steps of the CPU clock must not raise a false alarm.
        if self._cpu_s > 1.5 * cap * wall + 0.25:
            used = round(self._cpu_s / wall, 3)
            self._backend.applied["cpu_rate_exceeded"] = used
            log.warning("the CPU-rate cap had no effect: %.2f cores allowed, %.2f used on average", cap, used)

    def _attribute(self) -> None:
        with self._lock:
            if self._killed_by is not None:
                return
            rc = self.popen.returncode
            reason = self._backend.attribute(rc, self.limits, cpu_s=self._cpu_s, peak=self._peak,
                                             memory_hits=self._memory_hits)
            if reason is not None:
                self._killed_by = reason

    # ----------------------------------------------------------------- public
    @property
    def killed_by(self) -> Optional[str]:
        return self._killed_by

    def poll(self) -> Optional[int]:
        return self.popen.poll()

    def wait(self, timeout: Optional[float] = None) -> int:
        """Wait for the main child to exit and the supervisor to finish its accounting.

        Raises ``subprocess.TimeoutExpired`` if ``timeout`` elapses. With ``timeout=None`` the
        wait is still bounded by ``wall_timeout_s`` (enforced by the supervisor) plus a grace.
        """
        if timeout is None:
            timeout = self.limits.wall_timeout_s - (time.monotonic() - self._started) + STOP_GRACE_S * 2
            if not self._done.wait(max(0.0, timeout)):
                self.kill("wall_timeout")
                self._done.wait(STOP_GRACE_S)
        elif not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.popen.args, timeout)
        rc = self.popen.returncode
        return rc if rc is not None else -1

    def kill(self, reason: str = "cancel") -> None:
        """Terminate the whole tree. The first reason recorded wins."""
        if reason not in KILL_REASONS:
            reason = "cancel"
        with self._lock:
            if self._killed_by is None and self.popen.returncode is None:
                self._killed_by = reason
                self._kill_at = time.monotonic()
                self._cpu_at_kill = self._cpu_s
        self._backend.kill_tree()

    def pids(self) -> List[int]:
        """Process ids currently in the limited tree (best effort)."""
        try:
            return self._backend.pids()
        except Exception:
            return [self.pid] if self.popen.poll() is None else []

    def contains(self, pid: int) -> bool:
        try:
            return self._backend.contains(pid)
        except Exception:
            return False

    def stats(self) -> dict:
        end = self._ended if self._ended is not None else time.monotonic()
        return {
            "pid": self.pid,
            "alive": self.popen.poll() is None,
            "exit_code": self.popen.returncode,
            "wall_s": end - self._started,
            "cpu_s": self._cpu_s,
            "cpu_s_at_kill": self._cpu_at_kill,
            "peak_memory_bytes": self._peak,
            "active_processes": self._active if self.popen.poll() is None else 0,
            "memory_limit_hits": self._memory_hits,
            "killed_by": self._killed_by,
            "polls": self._polls,
            "limits_applied": dict(self._backend.applied),
            "backend": self._backend.name,
        }

    def result(self) -> LimitedRunResult:
        self.wait()
        return LimitedRunResult(
            exit_code=self.popen.returncode,
            wall_s=(self._ended or time.monotonic()) - self._started,
            cpu_s=self._cpu_s,
            peak_memory_bytes=self._peak,
            killed_by=self._killed_by,
            stdout=self.stdout_text,
            stderr=self.stderr_text,
            limits_applied=dict(self._backend.applied),
        )

    def close(self) -> None:
        """Kill the tree if still running, reap it, close pipes and the job handle."""
        if self._closed:
            return
        self._closed = True
        if self.popen.poll() is None:
            self.kill("cancel")
        self._stop.set()
        self._done.wait(STOP_GRACE_S * 2)
        self._thread.join(STOP_GRACE_S)
        for s in (self.popen.stdin, self.popen.stdout, self.popen.stderr):
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass
        self._backend.close()

    def __enter__(self) -> "LimitedProcess":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __del__(self) -> None:  # pragma: no cover - safety net only
        try:
            if not self._closed and self.popen.poll() is None:
                self._backend.kill_tree()
        except Exception:
            pass


# ================================================================== backends
class _Backend:
    name = "base"
    polls_memory = False
    last_rss: Optional[int] = None

    def __init__(self) -> None:
        self.applied: Dict[str, Any] = {}

    def usage(self, full: bool) -> dict:
        return {}

    def kill_tree(self) -> None:
        raise NotImplementedError

    def attribute(self, rc: Optional[int], limits: ProcessLimits, *, cpu_s: Optional[float],
                  peak: Optional[int], memory_hits: int) -> Optional[str]:
        return None

    def pids(self) -> List[int]:
        return []

    def contains(self, pid: int) -> bool:
        return pid in self.pids()

    def close(self) -> None:
        pass


class _JobBackend(_Backend):
    name = "windows-job-object"

    def __init__(self, limits: ProcessLimits) -> None:
        super().__init__()
        try:
            try:
                self.job = _winapi.Job(kill_on_close=limits.kill_on_close, completion_port=True)
            except OSError:
                self.job = _winapi.Job(kill_on_close=limits.kill_on_close)
        except Exception as exc:
            raise LimitsUnavailable("cannot create a Windows Job Object: %r" % exc) from exc
        self.popen: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.messages: Dict[str, int] = {}
        a = self.applied
        a["kill_on_close"] = limits.kill_on_close
        a["notifications"] = self.job.has_port
        try:
            if limits.memory_bytes is not None:
                self.job.set_process_memory_limit(int(limits.memory_bytes))
                a["memory_bytes"] = int(limits.memory_bytes)
                a["memory_mode"] = "job-per-process-commit-limit"
            job_mem = getattr(limits, "job_memory_bytes", None)
            if job_mem is not None:
                # Whole-tree commit cap (contract v1.2), e.g. Chromium's ~6-10 processes together.
                self.job.set_job_memory_limit(int(job_mem))
                a["job_memory_bytes"] = int(job_mem)
            if limits.cpu_time_s is not None:
                # Set BEFORE the child is assigned (M0: set-after-assign never fired).
                self.job.set_job_time_limit(float(limits.cpu_time_s))
                a["cpu_time_s"] = float(limits.cpu_time_s)
                a["cpu_time_mode"] = "job-user-time-limit+supervisor-20ms(user+kernel)"
            if limits.cpu_rate_cores is not None:
                logical = _winapi.logical_processors()["active_logical"]
                rate = self.job.set_cpu_rate_hard_cap(float(limits.cpu_rate_cores), logical)
                a["cpu_rate_cores"] = float(limits.cpu_rate_cores)
                a["cpu_rate_value"] = rate
            if limits.max_processes is not None:
                self.job.set_active_process_limit(int(limits.max_processes))
                a["max_processes"] = int(limits.max_processes)
            a["wall_timeout_s"] = float(limits.wall_timeout_s)
        except OSError as exc:
            self.job.close()
            raise LimitsUnavailable("cannot apply Job Object limits: %r" % exc,
                                    details={"applied": dict(a)}) from exc

    def usage(self, full: bool) -> dict:
        with self._lock:
            if self.job.closed:
                return {}
            acct = self.job.accounting()
            msgs = self.job.messages()
        hits = 0
        for msg, _pid in msgs:
            name = _winapi.JOB_MESSAGE_NAMES.get(msg, str(msg))
            self.messages[name] = self.messages.get(name, 0) + 1
            if msg in (_winapi.JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT, _winapi.JOB_OBJECT_MSG_JOB_MEMORY_LIMIT):
                hits += 1
        self.peak_process = acct["peak_process_memory"]
        return {"cpu_s": acct["cpu_s"], "peak": acct["peak_job_memory"],
                "active": acct["active_processes"], "memory_hits": hits}

    def kill_tree(self) -> None:
        with self._lock:
            if not self.job.closed:
                self.job.terminate(KILL_EXIT_CODE)

    def attribute(self, rc: Optional[int], limits: ProcessLimits, *, cpu_s: Optional[float],
                  peak: Optional[int], memory_hits: int) -> Optional[str]:
        if rc is None:
            return None
        urc = rc & 0xFFFFFFFF
        if limits.cpu_time_s is not None and (urc == _winapi.STATUS_QUOTA_EXCEEDED
                                              or self.messages.get("end_of_job_time")):
            return "cpu_time"
        if limits.memory_bytes is not None and rc != 0:
            if memory_hits > 0:
                return "memory"
            if not self.job.has_port and getattr(self, "peak_process", 0) >= 0.95 * limits.memory_bytes:
                return "memory"
        return None

    def pids(self) -> List[int]:
        with self._lock:
            if self.job.closed:
                return []
            return self.job.pids()

    def contains(self, pid: int) -> bool:
        with self._lock:
            if self.job.closed:
                return False
            return self.job.contains(pid)

    def close(self) -> None:
        with self._lock:
            self.job.close()


class _PosixBackend(_Backend):
    name = "posix-rlimit-supervisor"

    def __init__(self, limits: ProcessLimits, *, rlimit_as: bool) -> None:
        super().__init__()
        self.limits = limits
        self.rlimit_as = bool(rlimit_as)
        self.pgid: Optional[int] = None
        self.polls_memory = limits.memory_bytes is not None and _procfs.available()
        self.kernel_cap = limits.memory_bytes is not None and sys.platform.startswith("linux")
        self.last_rss: Optional[int] = None
        self._hwm = 0
        self._group_rss = 0
        self._group_cpu = 0.0
        self._main_cpu = 0.0
        a = self.applied
        a["kill_on_close"] = limits.kill_on_close
        a["wall_timeout_s"] = float(limits.wall_timeout_s)
        if limits.cpu_time_s is not None:
            a["cpu_time_s"] = float(limits.cpu_time_s)
            a["cpu_time_mode"] = "RLIMIT_CPU(per-process)+supervisor(session sum)"
        if limits.memory_bytes is not None:
            if not self.polls_memory and not self.rlimit_as:
                raise LimitsUnavailable("memory limit requested but neither /proc nor rlimit_as is available")
            a["memory_bytes"] = int(limits.memory_bytes)
            if limits.job_memory_bytes is not None and self.polls_memory:
                a["job_memory_bytes"] = int(_polled_memory_cap(limits))
            a["memory_mode"] = ("RLIMIT_AS+" if self.rlimit_as else "") + \
                ("RLIMIT_DATA(per-process)+" if self.kernel_cap else "") + \
                ("supervisor-rss-poll-100ms" if self.polls_memory else "")
        if limits.cpu_rate_cores is not None:
            a["cpu_rate_cores_not_enforced"] = float(limits.cpu_rate_cores)
        if limits.max_processes is not None:
            a["max_processes_not_enforced"] = int(limits.max_processes)

    def preexec(self) -> Optional[Callable[[], None]]:
        lim, use_as = self.limits, self.rlimit_as
        data = int(lim.memory_bytes) if (self.kernel_cap and lim.memory_bytes is not None) else None
        if lim.cpu_time_s is None and data is None and not (use_as and lim.memory_bytes is not None):
            return None
        cpu_soft = int(math.ceil(lim.cpu_time_s)) if lim.cpu_time_s is not None else None
        mem = int(lim.memory_bytes) if (use_as and lim.memory_bytes is not None) else None

        def _apply() -> None:  # runs in the child between fork and exec
            import resource
            if cpu_soft is not None:
                resource.setrlimit(resource.RLIMIT_CPU, (max(1, cpu_soft), max(1, cpu_soft) + 1))
            if mem is not None:
                resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
            if data is not None:
                hard = resource.getrlimit(resource.RLIMIT_DATA)[1]
                cap = data if hard == resource.RLIM_INFINITY else min(data, hard)
                resource.setrlimit(resource.RLIMIT_DATA, (cap, cap))
        return _apply

    def usage(self, full: bool) -> dict:
        if self.pgid is None or not _procfs.available():
            return {}
        out: Dict[str, Any] = {}
        tck = float(_procfs.clk_tck())
        st = _procfs.proc_stat(self.pgid)
        rss_main = None
        if st:
            self._main_cpu = (st["utime"] + st["stime"] + st["cutime"] + st["cstime"]) / tck
            rss_main = st["rss_pages"] * _procfs.page_size()
        if full:
            g = _procfs.group_usage(self.pgid)
            self._group_cpu = float(g["cpu_s"])
            self._group_rss = int(g["memory_bytes"])
            out["active"] = int(g["processes"])
            hwm = _procfs.proc_status(self.pgid).get("VmHWM")
            if hwm:
                self._hwm = max(self._hwm, hwm)
        # Between group scans, the main child's fresh RSS can only raise the estimate.
        self.last_rss = max(self._group_rss, rss_main or 0)
        out["cpu_s"] = max(self._group_cpu, self._main_cpu)
        out["peak"] = max(self._hwm, self.last_rss or 0) or None
        return out

    def kill_tree(self) -> None:
        if self.pgid is None:
            return
        moved = [p for p in self.pids() if (_procfs.proc_stat(p) or {}).get("pgrp", self.pgid) != self.pgid]
        try:
            os.killpg(self.pgid, _SIGKILL)  # type: ignore[attr-defined]
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for pid in moved:                   # descendants in a session or group of their own
            try:
                os.kill(pid, _SIGKILL)
            except OSError:
                pass

    def attribute(self, rc: Optional[int], limits: ProcessLimits, *, cpu_s: Optional[float],
                  peak: Optional[int], memory_hits: int) -> Optional[str]:
        if rc is None:
            return None
        sigxcpu = getattr(signal, "SIGXCPU", None)
        if limits.cpu_time_s is not None:
            if sigxcpu is not None and rc == -int(sigxcpu):
                return "cpu_time"
            if rc == -_SIGKILL and cpu_s is not None and cpu_s >= limits.cpu_time_s * 0.99:
                return "cpu_time"
        if limits.memory_bytes is not None and rc != 0 and (self.rlimit_as or self.kernel_cap) and peak is not None \
                and peak >= 0.9 * _polled_memory_cap(limits):
            return "memory"
        return None

    def pids(self) -> List[int]:
        if self.pgid is None:
            return []
        return list(_procfs.group_usage(self.pgid)["pids"])  # type: ignore[arg-type]


# ================================================================== spawning
def spawn_limited(argv: Sequence[str], limits: ProcessLimits, *, cwd: Optional[str] = None,
                  env: Optional[Mapping[str, str]] = None, stdin: Any = PIPE, stdout: Any = PIPE,
                  stderr: Any = PIPE, text: bool = True, cancel: Optional[Callable[[], bool]] = None,
                  rlimit_as: bool = False,
                  _before_resume: Optional[Callable[[subprocess.Popen, Any], None]] = None) -> LimitedProcess:
    """Start ``argv`` (no shell) under ``limits`` and return a supervised :class:`LimitedProcess`.

    ``text=True`` decodes the pipes as UTF-8 with ``errors="replace"``. ``cancel`` is polled
    every 20 ms; returning True kills the tree (killed_by "cancel"). ``rlimit_as`` (POSIX only)
    additionally applies RLIMIT_AS = memory_bytes. Raises ``LimitsUnavailable`` if limits
    cannot be enforced and ``ValidationError`` for bad arguments.
    """
    args = _validate(argv, limits)
    popen_kw: Dict[str, Any] = dict(cwd=cwd, env=dict(env) if env is not None else None,
                                    stdin=stdin, stdout=stdout, stderr=stderr)
    if text:
        popen_kw.update(text=True, encoding="utf-8", errors="replace")
    if _winapi.IS_WINDOWS:
        return _spawn_windows(args, limits, popen_kw, cancel, _before_resume)
    if _posix_supported():
        return _spawn_posix(args, limits, popen_kw, cancel, rlimit_as)
    raise LimitsUnavailable("process limits are not supported on %s" % sys.platform)


def _spawn_windows(args: List[str], limits: ProcessLimits, popen_kw: Dict[str, Any],
                   cancel: Optional[Callable[[], bool]],
                   before_resume: Optional[Callable[[subprocess.Popen, Any], None]]) -> LimitedProcess:
    backend = _JobBackend(limits)
    flags = _winapi.CREATE_SUSPENDED | _winapi.CREATE_NEW_PROCESS_GROUP
    try:
        popen = subprocess.Popen(args, creationflags=flags, **popen_kw)
    except OSError:
        backend.close()
        raise
    try:
        backend.job.assign_handle(popen._handle)  # type: ignore[attr-defined]
    except OSError as exc:
        _abort_suspended(popen, backend)
        raise LimitsUnavailable("cannot assign the child to the Job Object: %r" % exc) from exc
    try:
        if before_resume is not None:
            before_resume(popen, backend.job)
        _winapi.resume_process(popen._handle)  # type: ignore[attr-defined]
    except BaseException:
        _abort_suspended(popen, backend)
        raise
    backend.popen = popen
    return LimitedProcess(popen, limits, backend=backend, cancel=cancel)


def _abort_suspended(popen: subprocess.Popen, backend: _JobBackend) -> None:
    try:
        _winapi.terminate_process(popen._handle, KILL_EXIT_CODE)  # type: ignore[attr-defined]
        popen.wait(timeout=STOP_GRACE_S)
    except Exception:
        pass
    for s in (popen.stdin, popen.stdout, popen.stderr):
        try:
            if s is not None:
                s.close()
        except Exception:
            pass
    backend.close()


def _spawn_posix(args: List[str], limits: ProcessLimits, popen_kw: Dict[str, Any],
                 cancel: Optional[Callable[[], bool]], rlimit_as: bool) -> LimitedProcess:
    backend = _PosixBackend(limits, rlimit_as=rlimit_as)
    pre = backend.preexec()
    if pre is not None:
        popen_kw["preexec_fn"] = pre
    popen = subprocess.Popen(args, start_new_session=True, **popen_kw)
    backend.pgid = popen.pid
    return LimitedProcess(popen, limits, backend=backend, cancel=cancel)


# ================================================================== limiter
class _Collector(threading.Thread):
    """Reads a text stream to EOF on a thread (prevents pipe deadlock); bounded capture."""

    def __init__(self, stream: Any, limit: int = MAX_CAPTURE_CHARS) -> None:
        super().__init__(daemon=True, name="forge-limits-reader")
        self.stream, self.limit = stream, limit
        self.parts: List[str] = []
        self.size = 0
        self.truncated = False
        self.start()

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read(8192)
                if not chunk:
                    break
                if self.size < self.limit:
                    keep = chunk[: self.limit - self.size]
                    self.parts.append(keep)
                    self.size += len(keep)
                    if len(keep) < len(chunk):
                        self.truncated = True
                else:
                    self.truncated = True
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        s = "".join(self.parts)
        return s + ("\n[forge: output truncated]" if self.truncated else "")


class SubprocessLimiter:
    """``ProcessLimiter`` implementation over :func:`spawn_limited` (both platforms)."""

    def __init__(self, *, rlimit_as: bool = False) -> None:
        self.rlimit_as = rlimit_as
        self.name = "windows-job-object" if _winapi.IS_WINDOWS else "posix-rlimit-supervisor"

    def available(self) -> bool:
        s = limits_supported()
        return bool(s["memory"] or s["cpu_time"])

    def run(self, argv: Sequence[str], limits: ProcessLimits, *, stdin: Optional[str] = None,
            cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
            cancel: Optional[Callable[[], bool]] = None) -> LimitedRunResult:
        lp = spawn_limited(argv, limits, cwd=cwd, env=env, stdin=PIPE if stdin is not None else DEVNULL,
                           stdout=PIPE, stderr=PIPE, text=True, cancel=cancel, rlimit_as=self.rlimit_as)
        with lp:
            out, err = _Collector(lp.popen.stdout), _Collector(lp.popen.stderr)
            writer = None
            if stdin is not None:
                def _write() -> None:
                    try:
                        lp.popen.stdin.write(stdin)  # type: ignore[union-attr]
                        lp.popen.stdin.close()  # type: ignore[union-attr]
                    except (OSError, ValueError):
                        pass
                writer = threading.Thread(target=_write, daemon=True, name="forge-limits-writer")
                writer.start()
            lp.wait()
            for t in (out, err) + ((writer,) if writer else ()):
                t.join(STOP_GRACE_S)
            lp.stdout_text, lp.stderr_text = out.text(), err.text()
            return lp.result()


JobObjectLimiter = SubprocessLimiter     # name used in docs/ARCHITECTURE.md
PosixLimiter = SubprocessLimiter


class _UnavailableLimiter:
    name = "unavailable"

    def available(self) -> bool:
        return False

    def run(self, argv: Sequence[str], limits: ProcessLimits, **kw: Any) -> LimitedRunResult:
        raise LimitsUnavailable("process limits are not supported on %s" % sys.platform)


def default_limiter() -> Any:
    """Windows Job Object or POSIX rlimit+supervisor limiter; a stub whose ``available()`` is
    False (and whose ``run`` raises ``LimitsUnavailable``) when neither exists."""
    if _winapi.IS_WINDOWS or _posix_supported():
        return SubprocessLimiter()
    return _UnavailableLimiter()
