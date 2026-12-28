"""Network isolation of the sandbox browser: what the trusted worker sets up, checks and reports.

Boundary (enforcement): Chromium runs in a container that the operating system keeps off the network. On Windows: an AppContainer
without network capabilities (``_appcontainer``). On Linux: namespaces of its own (``_netns``). Other systems have none.
Chromium's native sandbox stays on inside the container (on Windows ``_session`` makes that possible); ``verify_browser`` checks it.
Second layer: Chromium's proxy is a :class:`Tripwire` held by the worker. While the boundary holds nothing can reach it. If
the boundary ever fails, traffic arrives there instead of at its target and the request is reported as an isolation failure.
Everything in the page (request interception, CSP, replaced APIs) is reporting and defence in depth, not a boundary.

There is no unrestricted fallback: without a boundary the sandbox is unavailable.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from ctypes import byref, c_uint32, c_void_p, sizeof
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from forge.contracts.errors import SandboxUnavailable
from forge.sandbox import _appcontainer, _netns

LINUX = sys.platform.startswith("linux")
MECHANISM = "windows-appcontainer" if sys.platform == "win32" else "linux-namespaces" if LINUX else "none"
NEEDS_SESSION = sys.platform == "win32"     # the worker must run in a logon session of its own (``_session``)
# Chromium answers every name itself with "not found": whether Windows would forward a lookup made from the container could
# not be observed, so none is made. The address exception is the tripwire.
NO_NAMES = "MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"
NATIVE_MS = 1000                    # a new renderer drops to its final integrity level within this time
ENDING_MS = 2000                 # how long a process may stay listed after it can no longer be read
CLOCK_STEP = 10_000_000          # 1 s in 100 ns: a correction of the clock must not hide a real child
PROBE_MS = 300                      # an open browser reaches the tripwire in a few ms
_ALL_CONTAINERS = "*S-1-15-2-1"      # like Program Files: the browser is public, every container may read it, none may change it

# Playwright's own switches (1.62), because its defaults cannot be combined with a launcher. They keep rendering as it was.
# Only the last --disable-features counts in Chromium; FORGE's, in ``_worker.CHROMIUM_ARGS``, has always been that one.
_PLAYWRIGHT_ARGS = [
    "--disable-field-trial-config", "--disable-background-networking", "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows", "--disable-back-forward-cache", "--disable-breakpad",
    "--disable-client-side-phishing-detection", "--disable-component-extensions-with-background-pages",
    "--disable-component-update", "--no-default-browser-check", "--disable-default-apps", "--disable-dev-shm-usage",
    "--disable-edgeupdater", "--disable-extensions", "--enable-features=CDPScreenshotNewSurface",
    "--allow-pre-commit-input", "--disable-hang-monitor", "--disable-ipc-flooding-protection", "--disable-popup-blocking",
    "--disable-prompt-on-repost", "--disable-renderer-backgrounding", "--disable-updater-scheduler",
    "--force-color-profile=srgb", "--metrics-recording-only", "--no-first-run", "--password-store=basic",
    "--use-mock-keychain", "--no-service-autorun", "--export-tagged-pdf", "--disable-search-engine-choice-screen",
    "--unsafely-disable-devtools-self-xss-warnings", "--edge-skip-compat-layer-relaunch", "--disable-infobars",
    "--disable-sync", "--enable-unsafe-swiftshader",
]
_HEADLESS_ARGS = [
    "--headless", "--hide-scrollbars", "--mute-audio",
    "--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4",
]


def platform_problem() -> str:
    """Why there is no boundary on this computer, or "". On Linux this tries the namespaces once, without a browser."""
    if sys.platform == "win32":
        return ""
    return _netns.problem() if LINUX else "implemented only for Windows and Linux"


def platform_supported() -> bool:
    return not platform_problem()


def refused() -> SandboxUnavailable:
    return unavailable(platform_problem() or "implemented only for Windows and Linux")


def require_tested_browser(channel: str, headless: bool) -> None:
    """On Linux only the bundled headless Chromium is supported. (On Windows the others fail to start in the container.)"""
    if LINUX and (channel or not headless):
        raise unavailable("only the bundled headless Chromium is supported on Linux")


def unavailable(message: str, **details: Any) -> SandboxUnavailable:
    return SandboxUnavailable("network isolation unavailable: " + message,
                              details=dict(details, network={"isolation": "unavailable", "mechanism": MECHANISM}))


def enforcement_failed(message: str, **details: Any) -> SandboxUnavailable:
    return SandboxUnavailable("network isolation enforcement failed: " + message,
                              details=dict(details, network={"isolation": "failed", "mechanism": MECHANISM}))


def native_sandbox_failed(message: str) -> SandboxUnavailable:
    return SandboxUnavailable("Chromium's native sandbox is not in force: " + message,
                              details={"network": {"isolation": "failed", "mechanism": MECHANISM}, "chromium_sandbox": False})


# ------------------------------------------------------------------ tripwire
class Tripwire:
    """Loopback listener that a contained browser cannot reach. Any connection means the boundary is open."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(50)
        self.port: int = self._sock.getsockname()[1]
        self.hits = 0
        threading.Thread(target=self._run, name="forge-tripwire", daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            self.hits += 1
            conn.close()

    def close(self) -> None:
        self._sock.close()


# ------------------------------------------------------------------ browser files
def _readable_by_containers(exe: Path) -> bool:
    """Programs installed under Program Files are readable by every AppContainer already."""
    roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432")]
    return any(r and Path(r) in exe.parents for r in roots)


def _local_folder(name: str, parent: str = "forge") -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise unavailable("LOCALAPPDATA is not set")
    return Path(base) / parent / name


def container_browser(exe: str) -> str:
    """Path of ``exe`` that the container may read and execute, but not change.

    Playwright's browsers are in the user's profile, which containers cannot read. FORGE copies the browser once per
    version to its own folder and grants access there, so permissions of the Playwright installation stay as they are.
    """
    src = Path(exe).resolve()
    if LINUX or _readable_by_containers(src):    # Linux: the launcher shows the browser's folder in the container, read-only
        return str(src)
    st = src.stat()
    root = _local_folder("sandbox-browser-2")
    final = root / ("%s-%s-%d-%d" % (src.parent.parent.name, src.parent.name, st.st_size, int(st.st_mtime)))
    if not (final / src.name).is_file():
        tmp = root / ("tmp-%s" % uuid.uuid4().hex)
        try:
            tmp.mkdir(parents=True)
            _icacls(tmp, "/grant", _ALL_CONTAINERS + ":(OI)(CI)(RX)")
            shutil.copytree(src.parent, tmp, dirs_exist_ok=True, copy_function=shutil.copyfile)
            try:
                tmp.rename(final)
            except OSError:
                if not (final / src.name).is_file():     # else another worker finished first
                    raise
        except OSError as exc:
            raise unavailable("cannot prepare the browser files", error=str(exc)[:300]) from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return str(final / src.name)


def _icacls(folder: Path, *args: str) -> None:
    exe = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "icacls.exe")
    res = subprocess.run([exe, str(folder), *args, "/Q"], capture_output=True, text=True, timeout=30)
    if res.returncode:
        raise OSError("icacls failed with exit code %d" % res.returncode)


def new_user_data_dir() -> str:
    """Empty browser profile in this worker's container storage. Containers of workers that were killed are removed.

    "" on Linux: the profile is in the container's own memory (``_netns.PROFILE``) and ends with it."""
    if LINUX:
        return ""
    remove_leftovers()
    path = Path(_appcontainer.register(_appcontainer.own_container())) / ("run-" + uuid.uuid4().hex[:8])
    path.mkdir()
    return str(path)


def remove_container() -> None:
    """Remove this worker's container at shutdown. On Linux it ended with the browser."""
    if sys.platform == "win32":
        _appcontainer.unregister(_appcontainer.own_container())


def remove_leftovers() -> None:
    found = list(_local_folder("", "Packages").glob(_appcontainer.NAME_PREFIX + "*.*"))
    running = _processes()                       # listed second, so a worker that starts meanwhile is seen as running
    for old in found:
        pid = old.name[len(_appcontainer.NAME_PREFIX):].split(".")[0]
        if pid.isdigit() and int(pid) not in running:
            _appcontainer.unregister(old.name)


# ------------------------------------------------------------------ launch arguments
def launch_options(exe: str, user_data_dir: str, tripwire_port: int, extra: List[str], *, headless: bool) -> Dict[str, Any]:
    """Playwright launch options that start ``exe`` through the container launcher.

    Chromium's own sandbox stays on. It starts inside the container only if ``_session`` prepared the logon session.
    """
    if LINUX:
        launcher, user_data_dir = [os.path.abspath(_netns.__file__), "--launch", str(os.getpid())], _netns.PROFILE
    else:
        launcher = [os.path.abspath(_appcontainer.__file__), "--launch", _appcontainer.own_container()]
    args = (_PLAYWRIGHT_ARGS + (_HEADLESS_ARGS if headless else []) + list(extra) + [
        "--proxy-server=http://127.0.0.1:%d" % tripwire_port, "--proxy-bypass-list=<-loopback>",
        "--host-resolver-rules=" + NO_NAMES,
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--user-data-dir=" + user_data_dir, "--remote-debugging-pipe", "--no-startup-window"])
    return {"executable_path": sys.executable, "ignore_default_args": True,
            "args": ["-I"] + launcher + [exe] + args}


# ------------------------------------------------------------------ verification
_table_lock = threading.Lock()
_table_buffer: List[Any] = []       # one, kept: a page may leave the worker no memory for another when the check runs


def _process_table() -> Dict[int, Any]:
    """{pid: (parent pid, image name, creation time in 100 ns)} of all processes, from one kernel snapshot."""
    with _table_lock:
        return _read_process_table()


def _read_process_table() -> Dict[int, Any]:
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation         # type: ignore[attr-defined]
    query.restype, query.argtypes = c_uint32, [c_uint32, c_void_p, c_uint32, c_void_p]
    status = 0
    for _ in range(8):
        if not _table_buffer:
            _table_buffer.append(ctypes.create_string_buffer(1 << 20))
        buf, need = _table_buffer[0], c_uint32()
        size = len(buf)
        status = query(5, buf, size, byref(need))                   # SystemProcessInformation
        if status != 0xC0000004:                                    # STATUS_INFO_LENGTH_MISMATCH
            break
        _table_buffer[:] = [ctypes.create_string_buffer(max(size * 2, need.value + (1 << 16)))]
    if status:
        raise _appcontainer.AppContainerError("cannot list processes (status 0x%08X)" % status)
    ptr, base, out, at = sizeof(c_void_p), ctypes.addressof(buf), {}, 0

    def number(offset: int, n: int) -> int:
        return int.from_bytes(ctypes.string_at(base + at + offset, n), "little")
    name_at = 56 + ptr                                              # after the lengths of the UNICODE_STRING
    pid_at = name_at + 2 * ptr                                      # after the name and the base priority
    while True:
        chars, name = number(56, 2) // 2, number(name_at, ptr)
        out[number(pid_at, ptr)] = (number(pid_at + ptr, ptr), ctypes.wstring_at(name, chars) if name else "", number(32, 8))
        step = number(0, 4)
        if not step:
            return out
        at += step


def _true_parents(table: Dict[int, Any]) -> Dict[int, Any]:
    """{pid: (parent pid, image name)}; the parent is 0 where the number now belongs to a younger, unrelated process.

    Windows keeps the number of a parent that ended and gives that number to new processes. If one of our processes gets
    the number of a dead ancestor of the system, all other programs, also other workers' browsers, seem to be below us."""
    return {pid: (0 if parent in table and table[parent][2] > created + CLOCK_STEP else parent, name)
            for pid, (parent, name, created) in table.items()}


def _processes() -> Dict[int, Any]:
    """{pid: (parent pid, image name)} of all processes."""
    if LINUX:                                   # no reused parent numbers there: an orphan gets a new, living parent
        return dict(_netns.processes())
    return _true_parents(_process_table())


_linux_container = ""                       # network namespace of the browser that was verified last


def own_identity() -> str:
    if LINUX:
        return _linux_container
    return _appcontainer.container_sid_text(_appcontainer.own_container())


def _ended(pid: int) -> bool:
    """Whether a process that cannot be read is ending. It stays listed for a moment; one that stays longer is a problem."""
    until = time.monotonic() + ENDING_MS / 1000.0
    while pid in _processes():
        if time.monotonic() >= until:
            return False
        time.sleep(0.01)
    return True


def _native_problem(info: Dict[str, Any]) -> Optional[str]:
    """Why a renderer, the process that runs generated code, is not confined by Chromium's native sandbox."""
    if not info["restricted"]:
        return "its token is not restricted"
    if info["integrity"] != 0:
        return "its integrity level is not 'untrusted'"
    return None


def verify_browser(exe: str, *, need_renderer: bool = False) -> int:
    """Check the kernel token of every browser process below this one; return how many there are.

    Raises ``SandboxUnavailable`` if there is none, if any is outside the network-less container, or if a renderer is not
    also confined by Chromium's native sandbox. ``need_renderer``: at least one renderer must have been checked."""
    checked, renderers = _verify_linux(exe) if LINUX else _verify_windows(exe)
    if not checked:
        raise enforcement_failed("no browser process found to verify")
    if need_renderer and not renderers:
        raise native_sandbox_failed("no renderer found to verify")
    return checked


def _verify_linux(exe: str) -> Tuple[int, int]:
    """(browser processes, renderers) checked. Every process below this one is either trusted and not the browser, or is in a
    container: its first process is the one whose parent is outside, and all others are compared with it."""
    global _linux_container
    host = {k: os.readlink("/proc/self/ns/" + k) for k in ("net", "user", "pid", "mnt")}
    procs, browser = _processes(), os.stat(exe)
    children: Dict[int, List[int]] = {}
    for pid, (parent, _) in procs.items():
        children.setdefault(parent, []).append(pid)
    todo: List[Tuple[int, Optional[Dict[str, Any]]]] = [(c, None) for c in children.get(os.getpid(), [])]
    checked = renderers = 0
    while todo:
        pid, container = todo.pop()
        try:
            info = _netns.inspect_process(pid)
            if container is None and info["pid"] == host["pid"]:        # driver or launcher, unless it is the browser itself
                if os.path.samestat(os.stat("/proc/%d/exe" % pid), browser):
                    raise enforcement_failed("a browser process is outside the network-less container")
                todo += [(c, None) for c in children.get(pid, [])]
                continue
            try:
                _netns.require_contained(info, host, container)
            except _netns.NamespaceError as exc:
                raise enforcement_failed("a browser process is outside the network-less container", reason=str(exc)) from exc
            todo += [(c, container or info) for c in children.get(pid, [])]
            if container is None:
                _linux_container = info["net"]
                continue
            if info["type"] == "renderer":
                until = time.monotonic() + NATIVE_MS / 1000.0
                while _netns.native_problem(info, container) and time.monotonic() < until:
                    time.sleep(0.01)
                    info = _netns.inspect_process(pid)
                problem = _netns.native_problem(info, container)
                if problem and not _netns.ends(pid):
                    raise native_sandbox_failed("a renderer is not in Chromium's native sandbox: " + problem)
                renderers += 1
            checked += 1
        except (OSError, KeyError) as exc:
            if _netns.ends(pid):                    # it ended in the meantime
                continue
            raise enforcement_failed("cannot inspect a browser process", error=str(exc)[:200]) from exc
    return checked, renderers


def _verify_windows(exe: str) -> Tuple[int, int]:
    renderers = 0
    procs, name = _processes(), os.path.basename(exe).lower()
    children: Dict[int, List[int]] = {}
    for pid, (parent, _) in procs.items():
        children.setdefault(parent, []).append(pid)
    todo, seen, checked = [os.getpid()], set(), 0
    sid = own_identity()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        todo += children.get(pid, [])
        if procs.get(pid, (0, ""))[1].lower() != name:
            continue
        try:
            info = _appcontainer.inspect_process(pid)
        except OSError as exc:
            if _ended(pid):
                continue
            raise enforcement_failed("cannot inspect a browser process", error=str(exc)[:200]) from exc
        if not info["app_container"] or info["capabilities"] or info["sid"] != sid:
            raise enforcement_failed("a browser process is outside the network-less container",
                                     app_container=info["app_container"], capabilities=info["capabilities"])
        if info["type"] == "renderer":
            until = time.monotonic() + NATIVE_MS / 1000.0
            while _native_problem(info) == "its integrity level is not 'untrusted'" and time.monotonic() < until:
                time.sleep(0.01)
                try:
                    info = dict(_appcontainer.inspect_process(pid))
                except OSError:
                    break                          # it ended, or is judged by its last known state
            problem = _native_problem(info)
            if problem and pid in _processes():
                raise native_sandbox_failed("a renderer is not in Chromium's native sandbox: " + problem)
            renderers += 1
        checked += 1
    return checked, renderers


# ------------------------------------------------------------------ attempts that bypass request interception
# Runs first in every frame, also in frames the page creates itself, where the harness replacements are absent.
FRAME_GUARD_JS = r"""(() => {
  const E = console.error.bind(console), S = String, X = DOMException, slice = Function.prototype.call.bind(S.prototype.slice);
  for (const n of ['RTCPeerConnection', 'webkitRTCPeerConnection']) {
    const f = function () { try { E('__MARKER__ ' + n); } catch (e) {} throw new X(n + ' is disabled in the FORGE sandbox', 'SecurityError'); };
    try { Object.defineProperty(window, n, {value: f, writable: false, configurable: false, enumerable: false}); } catch (e) {}
  }
})()"""


def speculation_urls(event: Any) -> List[str]:
    """Targets named by a CDP ``Preload.ruleSetUpdated`` event (page data: untrusted, only reported)."""
    out: List[str] = []
    try:
        rules = json.loads(event["ruleSet"]["sourceText"])
        for action in ("prefetch", "prerender", "prerender_until_script"):
            for rule in rules.get(action) or []:
                out += ["%s %s" % (action, str(u)[:300]) for u in (rule.get("urls") or ["(document rule)"])[:20]]
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return out[:50] or ["(unreadable rule set)"]


def describe(network: Optional[Dict[str, Any]], observed: int) -> Dict[str, Any]:
    """What a result may claim. ``not_observed`` means no attempt was SEEN, not that there was none."""
    net = dict(network) if isinstance(network, dict) else {"isolation": "unknown"}
    if net.get("isolation") == "failed":
        net["attempts"] = "allowed" if net.get("escaped") else "unknown"
    else:
        net["attempts"] = "blocked" if observed else "not_observed"
    net["observed_attempts"] = observed
    return net
