"""Host side of the Playwright sandbox: manages the limited worker process.

Layers of defence (see docs/modules/sandbox.md):
  1. Separate worker process (never the host interpreter) placed under ``forge.resources.limits``
     (Windows Job Object / POSIX rlimits): memory cap, job-wide CPU time, kill-on-close.
  2. Host-enforced per-request deadline: a reader thread delivers worker output; if the reply does
     not arrive by the effective timeout + ``GRACE_S`` the whole worker tree is killed and restarted
     lazily, and a reply later than the effective timeout is never accepted as a success. The effective
     timeout is the request's, capped by ``SandboxConfig.timeout_s``, in every execution mode.
     The worker itself lives at most ``worker_limits.wall_timeout_s``, idle or not; it is replaced
     between requests, and a request that cannot fit in that time is refused.
  3. Network boundary: Chromium runs in a Windows AppContainer without network capabilities, or in Linux namespaces without a
     network (``_isolation``).
     A worker that does not report verified isolation is refused; there is no unrestricted fallback.
  4. Inside Chromium: fresh offline BrowserContext per request, every request aborted by interception,
     CSP ``default-src 'none'``, API stubs, V8 heap cap. Chromium's native sandbox is on
     and verified on the renderer from outside (on Windows ``_session`` makes it work inside the container).
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import glob
import importlib.util
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import forge
from forge.contracts.config import SandboxConfig
from forge.contracts.errors import (ForgeError, LimitsUnavailable, ResourceExhausted, SandboxError, SandboxTimeout,
                                    SandboxUnavailable, ValidationError)
from forge.contracts.types import (ArtifactRef, CheckResult, LimitedRunResult, ProcessLimits, SandboxRequest,
                                   SandboxResult)
from forge.sandbox import _isolation, _session
from forge.sandbox._png import PNG_SIGNATURE
from forge.sandbox._timeout import check_timeout, resolve_timeout

GRACE_S = 2.0                      # the host kills at effective timeout + GRACE_S: time for the worker to report
STARTUP_TIMEOUT_S = 60.0           # cold start of python + playwright driver + Chromium
LIFETIME_MARGIN_S = 1.0            # a request must end this long before the worker's lifetime does
MIN_STARTUP_S = 10.0               # start-up time the lifetime must leave room for
RECYCLE_FRACTION = 0.7             # restart before the job-wide CPU limit is reached
MAX_REQUESTS_PER_WORKER = 500
MAX_LINE_BYTES = 64 * 1024 * 1024
MAX_LIST = 200
NOT_STARTED = {"program_started": False}     # in the details of an error: the generated program cannot have caused it
MIN_PROCESSES = 32                 # Chromium spawns ~6-10 processes; a low active-process cap breaks launch
DEFAULT_MAX_PROCESSES = 64
# Linux counts memory a process only reserves (RLIMIT_DATA). Playwright's driver reserves 714 MiB on x86-64, uses 77 MiB and
# does not start below that (evidence/posix/memory-*.json).
LINUX_MIN_PROCESS_MEMORY = 1024 * 1024 * 1024
_SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|CREDENTIAL|PRIVATE|AUTH)", re.I)
_EOF = object()


# ======================================================================= discovery
def _browsers_root() -> Optional[Path]:
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env == "0":
        spec = importlib.util.find_spec("playwright")
        if spec is None or not spec.submodule_search_locations:
            return None
        return Path(list(spec.submodule_search_locations)[0]) / "driver" / "package" / ".local-browsers"
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return Path(base) / "ms-playwright" if base else None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "ms-playwright"


def _channel_candidates(channel: str) -> List[str]:
    family = channel.split("-")[0]
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
        rel = {"msedge": r"Microsoft\Edge\Application\msedge.exe",
               "chrome": r"Google\Chrome\Application\chrome.exe"}.get(family)
        return [str(Path(r) / rel) for r in roots if r and rel]
    names = {"msedge": ["microsoft-edge", "microsoft-edge-stable"],
             "chrome": ["google-chrome", "google-chrome-stable"]}.get(family, [])
    found = [shutil.which(n) for n in names]
    mac = {"msedge": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
           "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"}.get(family)
    return [f for f in found if f] + ([mac] if mac else [])


def find_browser(channel: str = "", *, headless: bool = True) -> Optional[str]:
    """Locate a Chromium executable without starting Playwright (cheap filesystem checks)."""
    if channel:
        for c in _channel_candidates(channel):
            if os.path.isfile(c):
                return c
        return None
    root = _browsers_root()
    if root is None or not root.is_dir():
        return None
    patterns = ["chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell*",
                "chromium_headless_shell-*/chrome-linux/headless_shell",
                "chromium-*/chrome-*/chrome.exe", "chromium-*/chrome-*/chrome",
                "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"]
    for pat in patterns if headless else patterns[2:]:
        for hit in sorted(glob.glob(str(root / pat))):
            if os.path.isfile(hit):
                return hit
    return None


_AVAILABLE_CACHE: Dict[str, Tuple[bool, str]] = {}


def probe_available(channel: str = "") -> Tuple[bool, str]:
    """(available, executable-or-reason). Cached per channel; never starts a process."""
    if channel in _AVAILABLE_CACHE:
        return _AVAILABLE_CACHE[channel]
    if not _has_pkg("playwright"):
        res = (False, "playwright is not installed (pip install forge-next[browser])")
    else:
        exe = find_browser(channel)
        res = (True, exe) if exe else (False, "no Chromium executable found for channel %r "
                                               "(run `playwright install chromium`)" % (channel or "bundled"))
    _AVAILABLE_CACHE[channel] = res
    return res


def _has_pkg(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# ======================================================================= worker handle
# E9: ALLOWLIST of what Python, the Playwright driver and Chromium need. Anything else (database
# URLs, personal access tokens, cookies, cloud credentials) never reaches the sandbox worker.
_ENV_ALLOW = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "OS", "USERNAME", "USER",
    "LANG", "LANGUAGE", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
    "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "PYTHONUTF8", "SSL_CERT_FILE",
}
_ENV_ALLOW_PREFIX = ("PLAYWRIGHT_", "LC_", "XDG_", "FONTCONFIG_", "FORGE_SANDBOX_")


def _env_allowed(name: str) -> bool:
    up = name.upper()
    if _SECRET_ENV.search(up):
        return False
    return up in _ENV_ALLOW or up.startswith(_ENV_ALLOW_PREFIX)


def _child_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if _env_allowed(k)}
    src_root = str(Path(forge.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONUNBUFFERED"] = "1"
    env.pop(_session.CALLER, None)               # only the worker itself may set this
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a process and all its descendants (fallback when no Job Object owns the tree)."""
    if proc.poll() is None:
        try:
            if sys.platform == "win32":
                taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
                subprocess.run([taskkill, "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
    elif sys.platform != "win32":
        try:  # parent gone: still reap the session's stragglers
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


def _stat(stats: Dict[str, Any], *names: str) -> Optional[float]:
    for n in names:
        v = stats.get(n)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
    return None


_CPU_KEYS = ("cpu_s", "cpu_seconds", "cpu_time_s", "job_cpu_s")
_PEAK_KEYS = ("peak_memory_bytes", "peak_job_memory_bytes", "peak_process_memory_bytes", "peak_rss")


class _WorkerHandle:
    def __init__(self, argv: List[str], limits: ProcessLimits) -> None:
        self.limits = limits
        self.lp: Any = None
        self._reaper: Optional[threading.Timer] = None
        self.applied: Dict[str, Any] = {}
        self.started = time.monotonic()
        self.requests = 0
        self.ready: Dict[str, Any] = {}
        self.q: "queue.Queue[Any]" = queue.Queue()
        self.stderr_tail: Deque[str] = deque(maxlen=30)
        env = _child_env()
        spawn_limited = None
        try:
            from forge.resources.limits import spawn_limited  # type: ignore[no-redef]
        except ImportError:
            self.applied["fallback"] = "no forge.resources"
        if spawn_limited is not None:
            try:
                self.lp = spawn_limited(argv, limits, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=False)
                self.proc = self.lp.popen
                self.applied.update({"mode": "spawn_limited", "limits": limits.to_dict()})
            except LimitsUnavailable as exc:
                self.lp = None
                self.applied["fallback"] = "limits unavailable: %s" % exc.message
        if self.lp is None:
            kw: Dict[str, Any] = {}
            if sys.platform == "win32":
                kw["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                       | getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                kw["start_new_session"] = True
            self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, env=env, **kw)
            self.applied.setdefault("mode", "subprocess")
            self.applied["host_wall_timeout"] = True
            # no supervisor in this mode, so the lifetime limit is enforced here
            self._reaper = threading.Timer(float(limits.wall_timeout_s), _kill_tree, args=(self.proc,))
            self._reaper.daemon = True
            self._reaper.start()
        self.pid = self.proc.pid
        self._out_t = threading.Thread(target=self._read_out, name="forge-sandbox-out-%d" % self.pid, daemon=True)
        self._err_t = threading.Thread(target=self._read_err, name="forge-sandbox-err-%d" % self.pid, daemon=True)
        self._out_t.start()
        self._err_t.start()

    def _read_out(self) -> None:
        stream = self.proc.stdout
        try:
            while True:
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    while line and not line.endswith(b"\n"):  # discard the rest of the oversize line
                        line = stream.readline(MAX_LINE_BYTES)
                    self.q.put({"event": "oversize"})
                    continue
                try:
                    obj = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    self.q.put(obj)
        except (OSError, ValueError):
            pass
        finally:
            self.q.put(_EOF)

    def _read_err(self) -> None:
        try:
            for raw in iter(lambda: self.proc.stderr.readline(65536), b""):
                self.stderr_tail.append(raw.decode("utf-8", "replace").rstrip()[:300])
        except (OSError, ValueError):
            pass

    def tail(self) -> str:
        return "\n".join(list(self.stderr_tail)[-10:])[-2000:]

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, obj: Dict[str, Any]) -> None:
        data = (json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def stats(self) -> Dict[str, Any]:
        if self.lp is None:
            return {}
        try:
            st = self.lp.stats()
            return st if isinstance(st, dict) else {}
        except Exception:
            return {}

    def cpu_used(self) -> Optional[float]:
        return _stat(self.stats(), *_CPU_KEYS)

    def out_of_memory(self) -> bool:
        """Whether this worker's processes ever reached a memory limit. What is left may not be enough for another page."""
        return bool(self.stats().get("memory_limit_hits"))

    def kill(self, reason: str = "cancel") -> None:
        if self.lp is not None:
            try:
                self.lp.kill(reason)
            except Exception:
                pass
        _kill_tree(self.proc)
        self._finish()

    def shutdown(self, timeout: float = 5.0) -> None:
        if self.alive():
            try:
                self.send({"op": "shutdown"})
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        self.kill("cancel")  # no-op for an exited process except reaping stragglers / job close

    def _finish(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
        if self.lp is not None:
            try:
                self.lp.close()
            except Exception:
                pass
        for s in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass
        self._out_t.join(timeout=2)
        self._err_t.join(timeout=2)


def _finalize(holder: List[Optional[_WorkerHandle]]) -> None:
    h = holder[0]
    holder[0] = None
    if h is not None:
        try:
            h.kill("cancel")
        except Exception:
            pass


# ======================================================================= sandbox
def _strlist(v: Any, cap: int = MAX_LIST, n: int = 1000) -> List[str]:
    if not isinstance(v, list):
        return []
    return [(x if isinstance(x, str) else str(x))[:n] for x in v[:cap]]


def _isolated(ready: Dict[str, Any]) -> bool:
    net = ready.get("network")
    return isinstance(net, dict) and net.get("isolation") == "enforced" and ready.get("chromium_sandbox") is True


def _browser_version(channel: str) -> Any:
    """Version of the browser Playwright will launch, from its own manifest (no browser is started)."""
    if channel:
        return {"unknown": "a system browser; its version is known only once it has started"}
    try:
        import playwright
        path = Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
        for b in json.loads(path.read_text(encoding="utf-8"))["browsers"]:
            if b["name"] == "chromium":
                return "%s (revision %s)" % (b["browserVersion"], b["revision"])
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        pass
    return {"unknown": "Playwright does not report its bundled browser version"}


class PlaywrightSandbox:
    """Implements :class:`forge.contracts.protocols.Sandbox` with headless Chromium in a limited worker."""

    name = "playwright"

    def __init__(self, config: Optional[SandboxConfig] = None, *, artifacts: Any, limiter: Any = None) -> None:
        self.config = config or SandboxConfig()
        check_timeout(self.config.timeout_s, "sandbox.timeout_s")
        self.artifacts = artifacts
        self.limiter = limiter
        self._lock = threading.Lock()          # one request at a time
        self._state = threading.Lock()         # guards the worker holder / closed flag
        self._holder: List[Optional[_WorkerHandle]] = [None]
        self._closed = False
        self._seq = 0
        self._available: Optional[bool] = None
        self._unavailable_reason = ""
        self.last_start_s: Optional[float] = None
        self.starts = 0
        self._finalizer = weakref.finalize(self, _finalize, self._holder)

    def effective_config(self) -> Dict[str, Any]:
        """Settings the worker really gets. The process and tree-memory limits are filled in or raised by
        ``_worker_limits``; the wall limit is the configured one. A program gets the task's timeout capped by
        ``timeout_s``; the host kills it ``timeout_grace_s`` later if the worker has not reported by then."""
        c = self.config
        return {"name": self.name, "browser": {"channel": c.browser_channel or "bundled chromium",
                                               "version": _browser_version(c.browser_channel)},
                "network_isolation": _isolation.MECHANISM, "chromium_sandbox": True,
                "timeout_s": c.timeout_s, "headless": c.headless, "reuse_browser": c.reuse_browser, "max_code_bytes": c.max_code_bytes,
                "worker_limits": self._worker_limits(c.worker_limits).to_dict(), "timeout_grace_s": GRACE_S,
                "max_task_timeout_s": self._max_timeout_s(c.worker_limits),
                "max_requests_per_worker": MAX_REQUESTS_PER_WORKER,
                "random_seeding": {"Math.random": "mulberry32(seed mod 2**32)",      # as in _harness
                                   "crypto": "mulberry32((seed mod 2**32) xor 0x9E3779B9)"}}

    # ------------------------------------------------------------ availability
    def available(self) -> bool:
        if self._available is None:
            ok, info = probe_available(self.config.browser_channel)
            if ok and not _isolation.platform_supported():
                ok, info = False, _isolation.refused().message
            self._available = ok
            self._unavailable_reason = "" if ok else info
        return self._available

    @property
    def worker_pid(self) -> Optional[int]:
        h = self._holder[0]
        return h.pid if h is not None and h.alive() else None

    def worker_job_pids(self) -> List[int]:
        """PIDs inside the worker's Job Object / process group (empty without forge.resources)."""
        h = self._holder[0]
        if h is None or h.lp is None:
            return []
        try:
            return list(h.lp.pids())
        except Exception:
            return []

    @property
    def worker_info(self) -> Dict[str, Any]:
        h = self._holder[0]
        return dict(h.ready, applied=dict(h.applied)) if h is not None else {}

    # ------------------------------------------------------------ worker mgmt
    def _argv(self, once: bool = False) -> List[str]:
        argv = [sys.executable, "-m", "forge.sandbox._worker"]
        if self.config.browser_channel:
            argv += ["--channel", self.config.browser_channel]
        if not self.config.headless:
            argv.append("--headed")
        if not self.config.reuse_browser:
            argv.append("--fresh-browser")
        if once:
            argv.append("--once")
        return argv

    def _worker_limits(self, limits: ProcessLimits) -> ProcessLimits:
        """Worker limits: enough processes for Chromium, whole-tree memory cap. ``wall_timeout_s`` is the
        worker's lifetime and is passed on as configured. (It used to be raised to 6 h without notice.)

        On Windows ``memory_bytes`` is a PER-PROCESS commit cap (each Chromium process gets it);
        ``job_memory_bytes`` (contracts v1.2) caps the whole tree and defaults to ``memory_bytes``.
        On Linux the tree's cap is never above ``memory_bytes``, but the kernel's cap per process is at least
        ``LINUX_MIN_PROCESS_MEMORY``, because it counts reserved memory too.
        """
        maxp = limits.max_processes
        maxp = DEFAULT_MAX_PROCESSES if maxp is None else max(int(maxp), MIN_PROCESSES)
        job_mem = getattr(limits, "job_memory_bytes", None)
        if job_mem is None:
            job_mem = limits.memory_bytes
        kw: Dict[str, Any] = dict(kill_on_close=True, max_processes=maxp)
        if sys.platform.startswith("linux") and limits.memory_bytes is not None:
            job_mem = min(job_mem, limits.memory_bytes)
            kw["memory_bytes"] = max(limits.memory_bytes, LINUX_MIN_PROCESS_MEMORY)
        if hasattr(limits, "job_memory_bytes"):
            kw["job_memory_bytes"] = job_mem
        return dataclasses.replace(limits, **kw)

    @staticmethod
    def _max_timeout_s(limits: ProcessLimits) -> float:
        """Longest request that fits in a new worker's lifetime."""
        return max(0.0, float(limits.wall_timeout_s) - GRACE_S - LIFETIME_MARGIN_S - MIN_STARTUP_S)

    def _drop_worker(self, h: Optional[_WorkerHandle], *, kill: bool, reason: str = "cancel") -> None:
        with self._state:
            if self._holder[0] is h:
                self._holder[0] = None
        if h is not None:
            if kill:
                h.kill(reason)
            else:
                h.shutdown()

    def _needs_recycle(self, h: _WorkerHandle, limits: ProcessLimits, needed_s: float) -> bool:
        if not h.alive() or h.limits != limits:
            return True
        if h.requests >= MAX_REQUESTS_PER_WORKER or h.out_of_memory():
            return True
        if time.monotonic() - h.started + needed_s > h.limits.wall_timeout_s:
            return True
        cpu_cap = h.limits.cpu_time_s
        used = h.cpu_used()
        return bool(cpu_cap and used is not None and used >= RECYCLE_FRACTION * cpu_cap)

    def _ensure_worker(self, base_limits: ProcessLimits, timeout_s: float = 0.0) -> _WorkerHandle:
        """A worker whose remaining lifetime covers a request of ``timeout_s``."""
        needed_s = float(timeout_s) + GRACE_S + LIFETIME_MARGIN_S
        limits = self._worker_limits(base_limits)
        h = self._holder[0]
        if h is not None and self._needs_recycle(h, limits, needed_s):
            self._drop_worker(h, kill=not h.alive() or h.out_of_memory())
            h = None
        if h is not None:
            return h
        t0 = time.monotonic()
        try:
            h = _WorkerHandle(self._argv(), limits)
        except OSError as exc:
            raise SandboxUnavailable("cannot start sandbox worker", details={"error": str(exc)[:300]}) from exc
        with self._state:
            if self._closed:
                h.kill("cancel")
                raise SandboxError("sandbox is closed", details=dict(NOT_STARTED))
            self._holder[0] = h
        startup_s = min(STARTUP_TIMEOUT_S, float(limits.wall_timeout_s) - needed_s)
        deadline = t0 + startup_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._drop_worker(h, kill=True, reason="wall_timeout")
                raise SandboxError("sandbox worker did not start within %.0fs" % startup_s,
                                   details={"stderr": h.tail(), **NOT_STARTED})
            try:
                msg = h.q.get(timeout=remaining)
            except queue.Empty:
                continue
            if msg is _EOF:
                self._drop_worker(h, kill=True)
                raise SandboxError("sandbox worker exited during startup",
                                   details={"exit_code": h.proc.poll(), "stderr": h.tail(), **NOT_STARTED})
            if msg.get("event") == "fatal":
                self._drop_worker(h, kill=True)
                err = msg.get("error") if isinstance(msg.get("error"), dict) else {}
                raise SandboxUnavailable(str(err.get("message", "sandbox worker failed to start"))[:500],
                                         details={"worker": err.get("details", {})})
            if msg.get("event") == "ready":
                h.ready = {k: msg.get(k) for k in ("pid", "launch_s", "browser_version", "chromium_sandbox", "network")}
                if not _isolated(h.ready):
                    self._drop_worker(h, kill=True)
                    raise _isolation.unavailable("the sandbox worker did not report enforced isolation")
                break
        self.last_start_s = time.monotonic() - t0
        self.starts += 1
        return h

    # ------------------------------------------------------------ execute
    def _validate(self, request: Any) -> Optional[SandboxResult]:
        if not isinstance(request, SandboxRequest):
            return SandboxResult(ok=False, error=ValidationError(
                "execute() requires a SandboxRequest", details={"type": type(request).__name__}).to_dict())
        if not isinstance(request.code, str):
            return SandboxResult(ok=False, error=ValidationError("code must be a string").to_dict())
        size = len(request.code.encode("utf-8", "surrogatepass"))
        if size > self.config.max_code_bytes:
            return SandboxResult(ok=False, error=ValidationError(
                "code exceeds max_code_bytes", details={"size": size, "max": self.config.max_code_bytes}).to_dict())
        if not isinstance(request.checks, list) or not all(isinstance(c, str) for c in request.checks):
            return SandboxResult(ok=False, error=ValidationError("checks must be a list of strings").to_dict())
        try:
            t = resolve_timeout(request.timeout_s, self.config.timeout_s)["effective_s"]
        except ValidationError as exc:
            return SandboxResult(ok=False, error=exc.to_dict())
        longest = self._max_timeout_s(request.limits or self.config.worker_limits)
        if t > longest:
            return SandboxResult(ok=False, error=ValidationError(
                "effective timeout %g s does not fit in the sandbox worker's lifetime: worker_limits.wall_timeout_s allows at "
                "most %g" % (t, longest), details={"timeout_s": t, "max_timeout_s": longest}).to_dict())
        s = request.settle_ms
        if isinstance(s, bool) or not isinstance(s, (int, float)) or not (0 <= s <= 600000):
            return SandboxResult(ok=False, error=ValidationError("settle_ms must be in [0, 600000]").to_dict())
        from forge.sandbox._harness import harness_config
        try:
            harness_config(request)
        except ValidationError as exc:
            return SandboxResult(ok=False, error=exc.to_dict())
        return None

    def execute(self, request: SandboxRequest) -> SandboxResult:
        bad = self._validate(request)
        if bad is not None:
            return bad
        if not self.available():
            raise SandboxUnavailable(self._unavailable_reason)
        # Capped once, here: worker payload, host deadlines and lifetime all use the effective value.
        timeouts = resolve_timeout(request.timeout_s, self.config.timeout_s)
        request = dataclasses.replace(request, timeout_s=timeouts["effective_s"])
        with self._lock:
            if self._closed:
                raise SandboxError("sandbox is closed", details=dict(NOT_STARTED))
            base_limits = request.limits or self.config.worker_limits
            if self._use_one_shot():
                return self._execute_one_shot(request, base_limits, timeouts)
            cold = self._holder[0] is None
            try:
                h = self._ensure_worker(base_limits, request.timeout_s)
            except SandboxUnavailable:
                raise
            except SandboxError as exc:
                return SandboxResult(ok=False, error=exc.to_dict())
            return self._execute_on(h, request, cold, timeouts)

    def _use_one_shot(self) -> bool:
        """Limiter (run-to-completion) mode only when the long-lived spawn_limited API is missing."""
        return self.limiter is not None and not _has_pkg("forge.resources.limits")

    def _payload(self, rid: int, request: SandboxRequest) -> Dict[str, Any]:
        d = request.to_dict()
        d.pop("limits", None)
        return {"op": "execute", "id": rid, "request": d}

    def _execute_on(self, h: _WorkerHandle, request: SandboxRequest, cold: bool,
                    timeouts: Dict[str, float]) -> SandboxResult:
        self._seq += 1
        rid = self._seq
        h.requests += 1
        cpu_before = h.cpu_used()
        t0 = time.monotonic()
        blocked: List[str] = []
        applied = dict(h.applied, worker_pid=h.pid, chromium_sandbox=h.ready.get("chromium_sandbox"),
                       timeouts=timeouts)
        if cold:
            applied["worker_cold_start_s"] = round(self.last_start_s or 0.0, 4)
        applied["network"] = _isolation.describe(h.ready.get("network"), 0)
        try:
            h.send(self._payload(rid, request))
        except (OSError, ValueError):
            return self._crash_result(h, t0, blocked, applied, "sandbox worker is not accepting requests", **NOT_STARTED)
        deadline = t0 + float(request.timeout_s) + GRACE_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._timeout_result(h, t0, blocked, applied, request, cpu_before)
            try:
                msg = h.q.get(timeout=remaining)
            except queue.Empty:
                continue
            if msg is _EOF:
                return self._crash_result(h, t0, blocked, applied, "sandbox worker exited unexpectedly")
            if msg.get("event") == "blocked" and msg.get("id") == rid:
                if len(blocked) < MAX_LIST:
                    blocked.append(str(msg.get("url"))[:500])
                continue
            if msg.get("event") == "oversize":
                return self._crash_result(h, t0, blocked, applied, "sandbox worker reply exceeded size limit")
            if msg.get("id") == rid and ("result" in msg or "error" in msg):
                elapsed = time.monotonic() - t0
                usage = self._usage(h, t0, applied, cpu_before)
                if "result" not in msg:
                    err = msg["error"] if isinstance(msg.get("error"), dict) else SandboxError("worker error").to_dict()
                    return SandboxResult(ok=False, duration_s=usage.wall_s, error=err, resource_usage=usage)
                return self._not_late(self._result_from_worker(msg, request, usage), request, elapsed)

    def _usage(self, h: _WorkerHandle, t0: float, applied: Dict[str, Any], cpu_before: Optional[float],
               killed_by: Optional[str] = None) -> LimitedRunResult:
        st = h.stats()
        cpu_after = _stat(st, *_CPU_KEYS)
        cpu = (cpu_after - cpu_before) if (cpu_after is not None and cpu_before is not None) else None
        peak = _stat(st, *_PEAK_KEYS)
        if peak is not None:
            applied = dict(applied, peak_memory_scope="worker lifetime")
        if isinstance(st.get("limits_applied"), dict):
            applied = dict(applied, enforced=st["limits_applied"], backend=st.get("backend"))
        if isinstance(st.get("active_processes"), int):
            applied = dict(applied, active_processes=st["active_processes"])
        if killed_by is None and isinstance(st.get("killed_by"), str):
            killed_by = st["killed_by"]
        usage = LimitedRunResult(exit_code=h.proc.poll(), wall_s=round(time.monotonic() - t0, 4),
                                 cpu_s=round(cpu, 4) if cpu is not None else None,
                                 peak_memory_bytes=int(peak) if peak is not None else None,
                                 killed_by=killed_by, limits_applied=applied)
        hits = st.get("memory_limit_hits")
        if isinstance(hits, int) and hasattr(usage, "memory_limit_hits"):
            usage.memory_limit_hits = hits
        return usage

    @staticmethod
    def _not_late(out: SandboxResult, request: SandboxRequest, elapsed: float) -> SandboxResult:
        """The grace period is for reporting, not for running: a late success is a timeout, by the host's clock."""
        if elapsed > request.timeout_s and out.error is None:
            out.ok, out.timed_out = False, True
            out.error = SandboxTimeout("sandbox request took %.2fs, over its %.1fs timeout" % (elapsed, request.timeout_s),
                                       details={"timeout_s": float(request.timeout_s), "elapsed_s": round(elapsed, 4)}).to_dict()
        return out

    def _timeout_result(self, h, t0, blocked, applied, request, cpu_before) -> SandboxResult:
        applied["network"] = _isolation.describe(h.ready.get("network"), len(blocked))
        usage = self._usage(h, t0, applied, cpu_before, killed_by="wall_timeout")
        self._drop_worker(h, kill=True, reason="wall_timeout")
        usage.exit_code = h.proc.poll()
        usage.wall_s = round(time.monotonic() - t0, 4)
        err = SandboxTimeout("sandbox request exceeded %.1fs; worker killed and will restart"
                             % float(request.timeout_s), details={"timeout_s": float(request.timeout_s)})
        return SandboxResult(ok=False, timed_out=True, duration_s=usage.wall_s, error=err.to_dict(),
                             blocked_requests=blocked, resource_usage=usage)

    def _crash_result(self, h, t0, blocked, applied, message, **details: Any) -> SandboxResult:
        if h.alive():
            try:
                h.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self._drop_worker(h, kill=True)
        applied["network"] = _isolation.describe(h.ready.get("network"), len(blocked))
        code = h.proc.poll()
        usage = LimitedRunResult(exit_code=code, wall_s=round(time.monotonic() - t0, 4), limits_applied=applied)
        err = SandboxError(message, details={"exit_code": code, "stderr": h.tail(), **details})
        # On Windows an allocation fails at the limit and the page crashes. On Linux the supervisor ends the whole worker.
        if sys.platform != "win32" and h.stats().get("killed_by") == "memory":
            usage.killed_by = "memory"
            err = ResourceExhausted("the sandbox worker exceeded its memory limit and was stopped", details={"exit_code": code, **details})
        return SandboxResult(ok=False, duration_s=usage.wall_s, error=err.to_dict(), blocked_requests=blocked,
                             resource_usage=usage)

    def _result_from_worker(self, msg: Dict[str, Any], request: SandboxRequest,
                            usage: LimitedRunResult) -> SandboxResult:
        res = msg.get("result") if isinstance(msg.get("result"), dict) else {}
        if isinstance(res.get("network"), dict):
            usage.limits_applied["network"] = _isolation.describe(res["network"], len(_strlist(res.get("blocked_requests"))))
        raw_checks = res.get("checks") if isinstance(res.get("checks"), list) else []
        checks = []
        for c in raw_checks[:len(request.checks)]:
            if isinstance(c, dict):
                checks.append(CheckResult(expression=str(c.get("expression", ""))[:2000],
                                          passed=c.get("passed") is True, value=c.get("value"),
                                          error=str(c["error"])[:1000] if c.get("error") is not None else None))
        dom = dict(res["dom_stats"]) if isinstance(res.get("dom_stats"), dict) else {}
        if isinstance(res.get("duration_s"), (int, float)):
            dom["worker_duration_s"] = res["duration_s"]
        error = res.get("error") if isinstance(res.get("error"), dict) else None
        out = SandboxResult(
            ok=res.get("ok") is True and error is None,
            duration_s=usage.wall_s,
            timed_out=res.get("timed_out") is True,
            error=error,
            console=_strlist(res.get("console")),
            page_errors=_strlist(res.get("page_errors")),
            blocked_requests=_strlist(res.get("blocked_requests")),
            checks=checks,
            dom_stats=dom,
            resource_usage=usage,
        )
        shot = msg.get("screenshot_b64")
        if request.capture_screenshot and isinstance(shot, str):
            out.screenshot = self._store_screenshot(shot, request, out)
        return out

    def _store_screenshot(self, b64: str, request: SandboxRequest, out: SandboxResult) -> Optional[ArtifactRef]:
        try:
            png = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            out.dom_stats["screenshot_error"] = "invalid base64"
            return None
        if not png.startswith(PNG_SIGNATURE):
            out.dom_stats["screenshot_error"] = "not a PNG"
            return None
        if self.artifacts is None:
            out.dom_stats["screenshot_error"] = "no artifact store"
            return None
        try:
            return self.artifacts.put_bytes(png, kind="screenshot", mime="image/png",
                                            meta={"width": int(request.width), "height": int(request.height),
                                                  "seed": int(request.seed), "sandbox": self.name})
        except ForgeError as exc:
            out.dom_stats["screenshot_error"] = exc.message[:300]
            return None

    # ------------------------------------------------------------ one-shot (limiter) mode
    def _execute_one_shot(self, request: SandboxRequest, base_limits: ProcessLimits,
                          timeouts: Dict[str, float]) -> SandboxResult:
        """One worker process per request, run to completion under ``self.limiter``.

        The wall limit has to include start-up, so it cannot be the deadline of the program. The worker creates
        a file when it starts the request, and the host has the limiter kill it at that moment + timeout + grace.
        """
        with tempfile.TemporaryDirectory(prefix="forge-once-", ignore_cleanup_errors=True) as tmp:
            return self._run_one_shot(request, base_limits, timeouts, Path(tmp) / "started")

    def _run_one_shot(self, request: SandboxRequest, base_limits: ProcessLimits, timeouts: Dict[str, float],
                      marker: Path) -> SandboxResult:
        clock: Dict[str, float] = {}

        def overdue() -> bool:
            if "started" not in clock:
                if marker.exists():
                    clock["started"] = time.monotonic()
                return False
            if time.monotonic() - clock["started"] < request.timeout_s + GRACE_S:
                return False
            clock["killed"] = time.monotonic()
            return True
        self._seq += 1
        rid = self._seq
        limits = dataclasses.replace(base_limits, wall_timeout_s=min(
            float(base_limits.wall_timeout_s), float(request.timeout_s) + STARTUP_TIMEOUT_S))
        line = json.dumps(self._payload(rid, request), ensure_ascii=True) + "\n"
        t0 = time.monotonic()
        try:
            run = self.limiter.run(self._argv(once=True) + ["--started-file", str(marker)], limits, stdin=line,
                                   env=_child_env(), cancel=overdue)
        except ForgeError as exc:
            return SandboxResult(ok=False, error=SandboxError("limiter failed: %s" % exc.message, details=dict(NOT_STARTED)).to_dict())
        usage = LimitedRunResult(exit_code=run.exit_code, wall_s=round(time.monotonic() - t0, 4), cpu_s=run.cpu_s,
                                 peak_memory_bytes=run.peak_memory_bytes, killed_by=run.killed_by,
                                 limits_applied=dict(run.limits_applied or {}, mode="limiter_one_shot",
                                                     timeouts=timeouts))
        blocked: List[str] = []
        reply = None
        ready: Dict[str, Any] = {}
        for raw in (run.stdout or "").splitlines():
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("event") == "fatal":
                err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
                raise SandboxUnavailable(str(err.get("message", "sandbox worker failed to start"))[:500],
                                         details=err.get("details") if isinstance(err.get("details"), dict) else {})
            if obj.get("event") == "ready":
                ready = obj
            elif obj.get("event") == "blocked" and obj.get("id") == rid:
                blocked.append(str(obj.get("url"))[:500])
            elif obj.get("id") == rid and ("result" in obj or "error" in obj):
                reply = obj
        if reply is not None and not _isolated(ready):
            raise _isolation.unavailable("the sandbox worker did not report enforced isolation")
        usage.limits_applied["network"] = _isolation.describe(ready.get("network"), len(blocked))
        if reply is None:
            timed_out = run.killed_by == "wall_timeout" or "killed" in clock
            begun = {} if marker.exists() else NOT_STARTED
            if "killed" in clock:
                usage.killed_by = "wall_timeout"        # the limiter only knows that the host asked for it
            err = (SandboxTimeout("sandbox request exceeded %.1fs; worker killed" % request.timeout_s,
                                  details={"timeout_s": float(request.timeout_s), **begun}) if timed_out else
                   SandboxError("sandbox worker produced no reply",
                                details={"exit_code": run.exit_code, "killed_by": run.killed_by, **begun}))
            return SandboxResult(ok=False, timed_out=timed_out, duration_s=usage.wall_s, error=err.to_dict(),
                                 blocked_requests=blocked[:MAX_LIST], resource_usage=usage)
        if "result" not in reply:
            err = reply["error"] if isinstance(reply.get("error"), dict) else SandboxError("worker error").to_dict()
            return SandboxResult(ok=False, duration_s=usage.wall_s, error=err, resource_usage=usage)
        out = self._result_from_worker(reply, request, usage)
        return self._not_late(out, request, float(out.dom_stats.get("worker_duration_s") or 0.0))

    # ------------------------------------------------------------ lifecycle
    def warm(self) -> float:
        """Start the worker now (otherwise lazily on first execute). Returns start seconds."""
        if not self.available():
            raise SandboxUnavailable(self._unavailable_reason)
        with self._lock:
            if self._closed:
                raise SandboxError("sandbox is closed", details=dict(NOT_STARTED))
            self._ensure_worker(self.config.worker_limits)
            return self.last_start_s or 0.0

    def close(self) -> None:
        with self._state:
            if self._closed:
                return
            self._closed = True
            h = self._holder[0]
            self._holder[0] = None
        if h is not None:
            h.shutdown()

    def __enter__(self) -> "PlaywrightSandbox":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
