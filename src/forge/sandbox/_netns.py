"""Linux namespaces: the operating-system network boundary of the sandbox on Linux.

Chromium starts in a user, network, mount, process and IPC namespace of its own. The network namespace has no address and no
route, so the kernel has nowhere to send a packet, loopback included; abstract Unix sockets of the host are out of reach too.
Unix sockets with a path (D-Bus, Docker, X11) are files, which a network namespace does not hide, so the browser also gets a
file system of its own that holds only system libraries, fonts and the browser. A system call filter refuses socket families that
have no namespaces (vsock). No root is needed. Chromium's native sandbox stays on: it makes further namespaces inside these.

``python -I _netns.py --launch <worker pid> <browser> <args...>`` is the launcher that Playwright starts in place of the browser:

    launcher (host's file system and processes) -> first process of the container -> browser

Each ends with the one before it (PR_SET_PDEATHSIG), and when the first process of a process namespace ends, the kernel kills all
others in it, whatever session they moved to. ``--check`` does the same without a browser and tries what Chromium will need.
It must stay importable on its own (standard library only, no ``forge`` imports) and on every platform.
"""
from __future__ import annotations

import ctypes
import errno
import os
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

LAUNCH_FAILED_EXIT = 97
PROFILE = "/tmp/profile"            # inside the container: in memory, gone with it
CHECK_S = 20

_NEWNS, _NEWUTS, _NEWIPC, _NEWUSER, _NEWPID, _NEWNET = 0x20000, 0x4000000, 0x8000000, 0x10000000, 0x20000000, 0x40000000
_MS_RDONLY, _MS_NOSUID, _MS_NODEV, _MS_NOEXEC, _MS_REMOUNT, _MS_BIND, _MS_REC, _MS_PRIVATE = 1, 2, 4, 8, 32, 4096, 16384, 1 << 18
_MNT_DETACH = 2
_PR_SET_PDEATHSIG, _PR_SET_SECCOMP, _PR_CAPBSET_DROP, _PR_SET_NO_NEW_PRIVS = 1, 22, 24, 38
_NS_GET_USERNS, _NS_GET_PARENT = 0xB701, 0xB702
# machine: (audit architecture, number of the socket system call)
_MACHINES = {"x86_64": (0xC000003E, 41), "aarch64": (0xC00000B7, 198)}
_IO_URING_SETUP = 425               # the same everywhere; its requests could open sockets past the filter
_SOCKET_FAMILIES = (1, 2, 10, 16)   # AF_UNIX, AF_INET, AF_INET6, AF_NETLINK: all bound to the network namespace or the file system
_SYSTEM = ("usr", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "nix/store", "gnu/store", "var/cache/fontconfig",
           "etc/fonts", "etc/ld.so.cache", "etc/ld.so.conf", "etc/ld.so.conf.d", "etc/alternatives", "etc/localtime")
_DEVICES = ("null", "zero", "full", "random", "urandom")


class NamespaceError(OSError):
    """The container could not be created, entered or verified. Callers must not fall back to an open process."""


# ------------------------------------------------------------------ system calls
_libc_handle: Any = None


def _libc() -> Any:
    global _libc_handle
    if _libc_handle is None:
        if not sys.platform.startswith("linux"):
            raise NamespaceError("namespaces exist only on Linux")
        _libc_handle = ctypes.CDLL(None, use_errno=True)
        _libc_handle.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        _libc_handle.mount.argtypes = [ctypes.c_char_p] * 3 + [ctypes.c_ulong, ctypes.c_char_p]
    return _libc_handle


def _ok(result: int, what: str) -> None:
    if result != 0:
        err = ctypes.get_errno()
        raise NamespaceError(err, "%s failed: %s" % (what, os.strerror(err)))


def _mount(source: str, target: str, kind: Optional[str], flags: int, data: str = "") -> None:
    _ok(_libc().mount(os.fsencode(source), os.fsencode(target), kind.encode() if kind else None, flags, data.encode() or None),
        "mount(%s)" % target)


def _prctl(option: int, *args: int, what: str) -> None:
    _ok(_libc().prctl(option, *(list(args) + [0] * (4 - len(args)))), what)


def _die_with_parent() -> None:
    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, what="prctl(PDEATHSIG)")


# ------------------------------------------------------------------ why it does not work here
def _sysctl(name: str) -> Optional[int]:
    try:
        with open("/proc/sys/" + name) as fh:
            return int(fh.read())
    except (OSError, ValueError):
        return None


def _hint() -> str:
    """Settings that commonly forbid user namespaces. FORGE only reports them; it never changes a setting of the system."""
    if _sysctl("kernel/apparmor_restrict_unprivileged_userns") == 1:
        return ("; this system lets only programs with an AppArmor profile use user namespaces "
                "(kernel.apparmor_restrict_unprivileged_userns=1): see docs/modules/sandbox.md, 'Linux'")
    if _sysctl("kernel/unprivileged_userns_clone") == 0:
        return "; user namespaces are turned off (kernel.unprivileged_userns_clone=0)"
    if _sysctl("user/max_user_namespaces") == 0:
        return "; user namespaces are turned off (user.max_user_namespaces=0)"
    return ""


def _machine() -> Tuple[int, int]:
    found = _MACHINES.get(os.uname().machine) if ctypes.sizeof(ctypes.c_void_p) == 8 else None   # type: ignore[attr-defined]
    if found is None:
        raise NamespaceError("not implemented for this processor type")
    return found


# ------------------------------------------------------------------ set-up
def _enter_user_namespace(uid: int, gid: int, flags: int) -> None:
    """New namespaces in which this process may mount and configure. The user keeps its number and gets no right outside."""
    _ok(_libc().unshare(_NEWUSER | flags), "unshare")
    for name, text in (("setgroups", "deny"), ("uid_map", "%d %d 1" % (uid, uid)), ("gid_map", "%d %d 1" % (gid, gid))):
        with open("/proc/self/" + name, "w") as fh:
            fh.write(text)


def _locked_flags(path: str) -> int:
    """Flags of a mount that an unprivileged remount has to repeat."""
    have = os.statvfs(path).f_flag                              # type: ignore[attr-defined]
    return (have & (_MS_NOSUID | _MS_NODEV | _MS_NOEXEC | 1024 | 2048)) | ((1 << 21) if have & 4096 else 0)


def _show(old: str, path: str) -> None:
    """Make ``path`` of the host visible, read-only, in the new root. Missing paths are skipped."""
    source, target = os.path.join(old, path), "/" + path
    if os.path.islink(source):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        link = os.readlink(source)
        if not os.path.lexists(target):
            os.symlink(link, target)
        return
    if os.path.isdir(source):
        os.makedirs(target, exist_ok=True)
    elif os.path.isfile(source):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        open(target, "a").close()
    else:
        return
    _mount(source, target, None, _MS_BIND | _MS_REC)
    _mount("none", target, None, _MS_REMOUNT | _MS_BIND | _MS_RDONLY | _MS_NOSUID | _MS_NODEV | _locked_flags(target))


def _new_root(folder: Optional[str]) -> None:
    """Replace the file system by one with only what the browser needs. The host's /home, /run, /tmp and /var are not in it."""
    _mount("none", "/", None, _MS_REC | _MS_PRIVATE)
    _mount("tmpfs", "/tmp", "tmpfs", _MS_NOSUID | _MS_NODEV, "mode=0755,size=4m")
    os.mkdir("/tmp/old")
    os.chdir("/tmp")
    _ok(_libc().pivot_root(b".", b"old"), "pivot_root")          # the host's own /tmp is visible again below /old
    os.chdir("/")
    for path in _SYSTEM:
        _show("/old", path)
    for name in ("dev", "dev/shm", "proc", "tmp"):
        os.mkdir("/" + name)
    for name in _DEVICES:
        open("/dev/" + name, "a").close()
        _mount("/old/dev/" + name, "/dev/" + name, None, _MS_BIND)
    _mount("proc", "/proc", "proc", _MS_NOSUID | _MS_NODEV | _MS_NOEXEC)
    _mount("tmpfs", "/dev/shm", "tmpfs", _MS_NOSUID | _MS_NODEV | _MS_NOEXEC, "mode=1777,size=64m")
    _mount("tmpfs", "/tmp", "tmpfs", _MS_NOSUID | _MS_NODEV | _MS_NOEXEC, "mode=0700,size=512m")
    if folder and not os.path.isdir(folder):
        _show("/old", folder.lstrip("/"))
    _ok(_libc().umount2(b"/old", _MNT_DETACH), "umount")
    os.rmdir("/old")
    _mount("none", "/", None, _MS_REMOUNT | _MS_BIND | _MS_RDONLY | _MS_NOSUID | _MS_NODEV | _locked_flags("/"))


class _Header(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _Instruction(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _Program(ctypes.Structure):
    _fields_ = [("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_Instruction))]


def _drop_rights() -> None:
    """Give up every capability, for good, and allow only socket families that the namespaces cover."""
    for cap in range(64):
        if _libc().prctl(_PR_CAPBSET_DROP, cap, 0, 0, 0) != 0:
            break                                               # past the last capability of this kernel
    header, data = _Header(0x20080522, 0), (ctypes.c_uint32 * 6)()
    _ok(_libc().capset(ctypes.byref(header), data), "capset")
    _prctl(_PR_SET_NO_NEW_PRIVS, 1, what="prctl(NO_NEW_PRIVS)")
    arch, nr_socket = _machine()
    load, equal, at_least, ret = 0x20, 0x15, 0x35, 0x06
    refuse = 0x00050000
    code = [(load, 0, 0, 4), (equal, 1, 0, arch), (ret, 0, 0, 0x80000000),                          # another ABI: killed
            (load, 0, 0, 0),
            (at_least, 0, 1, 0x40000000), (ret, 0, 0, refuse | errno.EPERM),                         # x32 numbers
            (equal, 0, 1, _IO_URING_SETUP), (ret, 0, 0, refuse | errno.EPERM),
            (equal, 1, 0, nr_socket), (ret, 0, 0, 0x7FFF0000),
            (load, 0, 0, 16)]
    for family in _SOCKET_FAMILIES:
        code += [(equal, 0, 1, family), (ret, 0, 0, 0x7FFF0000)]
    code.append((ret, 0, 0, refuse | errno.EAFNOSUPPORT))
    array = (_Instruction * len(code))(*[_Instruction(*c) for c in code])
    program = _Program(len(code), array)
    _prctl(_PR_SET_SECCOMP, 2, ctypes.addressof(program), what="prctl(SECCOMP)")


def _plain_descriptors() -> None:
    """Keep only the standard streams and Playwright's pipe (3 and 4). None of them may be a socket of the host's network."""
    os.closerange(5, 1 << 20)
    for fd in range(5):
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                continue
        except OSError:
            continue
        with socket.socket(fileno=os.dup(fd)) as s:
            if s.family != socket.AF_UNIX:                       # type: ignore[attr-defined]
                raise NamespaceError("descriptor %d is a network socket" % fd)


# ------------------------------------------------------------------ launcher
def _in_child(action: Any, *args: Any) -> int:
    """Run ``action`` in a new process, which ends with it; return its process id."""
    pid = os.fork()                                             # type: ignore[attr-defined]
    if pid:
        return pid
    code = LAUNCH_FAILED_EXIT
    try:
        code = action(*args)
    except BaseException as exc:
        _report(exc)
    finally:
        os._exit(code)


def _report(exc: BaseException) -> None:
    denied = isinstance(exc, OSError) and exc.errno in (errno.EPERM, errno.EACCES, errno.ENOSPC, errno.EUSERS)
    os.write(2, ("forge-netns: %s%s\n" % (exc, _hint() if denied else "")).encode("utf-8", "replace"))


def _wait(pid: int) -> int:
    """Exit code of ``pid``. Other children, which the first process of a container inherits, are collected on the way."""
    while True:
        done, status = os.waitpid(-1, 0)
        if done == pid:
            code = os.waitstatus_to_exitcode(status)
            return code if code >= 0 else 128 - code


def _first_process(host: Dict[str, str], alive: Tuple[int, int], argv: List[str]) -> int:
    _die_with_parent()
    os.close(alive[1])
    if select.select([alive[0]], [], [], 0)[0]:                 # end of file: the launcher ended before the line above
        return LAUNCH_FAILED_EXIT
    _new_root(os.path.dirname(argv[0]) if argv else None)
    _drop_rights()
    return _wait(_in_child(_browser, host, argv))


def _browser(host: Dict[str, str], argv: List[str]) -> int:
    require_contained(inspect_process(os.getpid()), host)       # like every later check, from kernel state
    if not argv:
        _try_nested_namespaces()
        return 0
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": os.environ.get("LANG", "C.UTF-8"),
           "DBUS_SESSION_BUS_ADDRESS": "disabled:"}
    os.execve(argv[0], argv, env)  # policy: allow FP004 the launcher becomes the browser: fixed program, list argv, no shell


def _try_nested_namespaces() -> None:
    """What Chromium's native sandbox does first. Fails here with a clear message instead of in Chromium."""
    _enter_user_namespace(os.getuid(), os.getgid(), _NEWPID | _NEWNET)      # type: ignore[attr-defined]
    _ok(_libc().unshare(_NEWNET), "nested unshare")             # needs the rights in the namespace just made


def _has_ancestor(pid: int) -> bool:
    at = os.getppid()
    while at > 1 and at != pid:
        at = parent_of(at)
    return at == pid


def launch(worker: int, argv: List[str]) -> int:
    """Run ``argv`` in a container with this process's descriptors 0 to 4; return its exit code. No ``argv``: only check."""
    uid, gid = os.getuid(), os.getgid()                         # type: ignore[attr-defined]
    if uid == 0 or os.geteuid() != uid:                         # type: ignore[attr-defined]
        raise NamespaceError("refusing to run as root: Chromium's native sandbox does not work for root")
    _machine()
    if argv and os.path.dirname(argv[0]) == "/":
        raise NamespaceError("the browser must be in a folder of its own")        # its folder is shown in the container
    _plain_descriptors()
    host = {k: _ns(os.getpid(), k) for k in ("net", "user", "pid", "mnt")}
    alive = os.pipe()
    _enter_user_namespace(uid, gid, _NEWNET | _NEWNS | _NEWPID | _NEWIPC | _NEWUTS)
    _die_with_parent()
    if not _has_ancestor(worker):                               # the worker's tree ended before the line above
        return LAUNCH_FAILED_EXIT
    pid = _in_child(_first_process, host, alive, argv)
    os.close(alive[0])
    return _wait(pid)


_checked: Optional[str] = None


def problem() -> str:
    """Why the container cannot be used on this computer, or "". Tries it once per process, without a browser."""
    global _checked
    if _checked is None:
        try:
            out = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--check"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=CHECK_S)
            text = out.stderr.decode("utf-8", "replace").strip().split("forge-netns: ")[-1]
            _checked = "" if out.returncode == 0 else (text or "exit code %d" % out.returncode)[:600]
        except (OSError, subprocess.TimeoutExpired) as exc:
            _checked = "cannot check namespaces: %s" % str(exc)[:200]
    return _checked


# ------------------------------------------------------------------ verification
def _read(pid: int, name: str) -> str:
    with open("/proc/%d/%s" % (pid, name), "rb") as fh:
        return fh.read().decode("utf-8", "replace")


def _ns(pid: int, kind: str) -> str:
    return os.readlink("/proc/%d/ns/%s" % (pid, kind))


def parent_of(pid: int) -> int:
    try:
        return int(_read(pid, "stat").rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def running(pid: int) -> bool:
    """False if the process is gone or a zombie, which executes nothing any more."""
    try:
        return _read(pid, "stat").rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except (OSError, IndexError):
        return False


def ends(pid: int, within_s: float = 0.5) -> bool:
    """True if the process is gone, or goes within that time. While it exits, the kernel removes its namespaces before it marks it
    as ended, so for a moment it looks alive and cannot be inspected."""
    until = time.monotonic() + within_s
    while running(pid):
        if time.monotonic() > until:
            return False
        time.sleep(0.005)
    return True


def processes() -> Dict[int, Tuple[int, str]]:
    """{pid: (parent pid, short name)} of all processes that this one can see."""
    out: Dict[int, Tuple[int, str]] = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                text = _read(int(name), "stat")
                out[int(name)] = (int(text.rsplit(")", 1)[1].split()[1]), text.split("(", 1)[1].rsplit(")", 1)[0])
            except (OSError, IndexError, ValueError):
                pass                                            # it ended
    return out


def _owners(pid: int) -> Iterator[str]:
    """User namespace that owns the process's network, then its parents, as far as this process may look."""
    import fcntl
    net = os.open("/proc/%d/ns/net" % pid, os.O_RDONLY)
    try:
        fd = fcntl.ioctl(net, _NS_GET_USERNS)                   # type: ignore[attr-defined]
    finally:
        os.close(net)
    while True:
        try:
            yield "user:[%d]" % os.fstat(fd).st_ino
            above = fcntl.ioctl(fd, _NS_GET_PARENT)             # type: ignore[attr-defined]
        except OSError:                                         # EPERM: above our own namespace
            return
        finally:
            os.close(fd)
        fd = above


def inspect_process(pid: int) -> Dict[str, Any]:
    """Protections of a process read from the kernel, not from our own settings, and its role.

    ``type`` is Chromium's ("browser" for the main one). ``ways_out`` counts routes and IPv6 addresses of its network."""
    status = dict(line.split(":", 1) for line in _read(pid, "status").splitlines() if ":" in line)
    routes = _read(pid, "net/route").splitlines()[1:]
    try:
        routes += _read(pid, "net/if_inet6").splitlines()
    except FileNotFoundError:
        if not os.path.exists("/proc/%d/net/route" % pid):
            raise
    command = _read(pid, "cmdline").replace("\0", " ")
    return {"net": _ns(pid, "net"), "user": _ns(pid, "user"), "pid": _ns(pid, "pid"), "mnt": _ns(pid, "mnt"),
            "net_owners": list(_owners(pid)), "ways_out": len(routes), "capabilities": int(status["CapEff"], 16),
            "no_new_privs": int(status.get("NoNewPrivs", 0)), "seccomp": int(status.get("Seccomp", 0)),
            "seccomp_filters": int(status.get("Seccomp_filters", 0)),
            "type": command.split("--type=", 1)[1].split()[0] if "--type=" in command else "browser"}


def require_contained(info: Dict[str, Any], host: Dict[str, str], container: Optional[Dict[str, Any]] = None) -> None:
    """Raise unless the process is cut off from the host. ``container``: its first process, whose network, or one made below it, it
    must have (Chromium gives its sandboxed processes further, equally empty ones)."""
    if any(info[k] == host[k] for k in ("net", "user", "pid", "mnt")):
        raise NamespaceError("it shares a namespace with the host")
    if host["user"] == info["net_owners"][0]:
        raise NamespaceError("its network belongs to the host's user namespace")
    if info["ways_out"]:
        raise NamespaceError("its network has a route or an address")
    if container is not None and container["user"] not in info["net_owners"]:
        raise NamespaceError("its network does not belong to the container")
    if not info["no_new_privs"] or info["seccomp"] != 2:
        raise NamespaceError("the system call filter is missing")
    if info["capabilities"] and (container is None or info["user"] == container["user"]):
        raise NamespaceError("it has rights over the container")


def native_problem(info: Dict[str, Any], container: Dict[str, Any]) -> Optional[str]:
    """Why a renderer is not confined by Chromium's native sandbox, or None. Compared with the container it runs in, because the
    container alone also sets a system call filter."""
    if info["user"] == container["user"] or info["net"] == container["net"] or info["pid"] == container["pid"]:
        return "it has no namespaces of its own"
    if info["seccomp"] != 2 or info["seccomp_filters"] <= container["seccomp_filters"]:
        return "it has no system call filter of its own"
    if info["capabilities"] or not info["no_new_privs"]:
        return "it has not given up its rights"
    return None


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args == ["--check"]:
            return launch(os.getppid(), [])
        if len(args) >= 3 and args[0] == "--launch" and args[1].isdigit() and os.path.isabs(args[2]):
            return launch(int(args[1]), args[2:])
    except OSError as exc:
        _report(exc)
        return LAUNCH_FAILED_EXIT
    sys.stderr.write("usage: _netns.py --check | --launch <worker pid> </path/of/program> [args...]\n")
    return LAUNCH_FAILED_EXIT


if __name__ == "__main__":
    sys.exit(main())
