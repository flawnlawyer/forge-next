"""Windows AppContainer without network capabilities: the operating-system network boundary of the sandbox.

A process in an AppContainer that holds no network capability cannot open connections: Windows' own filtering
platform refuses them in the kernel, for every process of the tree, loopback included. No administrator rights are
needed. Only Chromium runs in the container. It is driven over inherited pipe handles, so nothing has to be exempted.

``python -I _appcontainer.py --launch <container name> <browser.exe> <args...>`` is the launcher that Playwright starts in place of the
browser. It must stay importable on its own (standard library only, no ``forge`` imports) and on every platform.
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import POINTER, Structure, byref, c_size_t, c_ubyte, c_uint32, c_void_p, c_wchar_p, sizeof
from typing import Any, Dict, List, Optional

IS_WINDOWS = sys.platform == "win32"
NAME_PREFIX = "forge.sandbox."
LAUNCH_FAILED_EXIT = 97

_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_SUSPENDED = 0x00000004
_STARTF_USESTDHANDLES = 0x00000100
_ATTR_HANDLE_LIST = 0x00020002
_ATTR_SECURITY_CAPABILITIES = 0x00020009
_TOKEN_QUERY = 0x0008
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TokenIntegrityLevel, _TokenIsAppContainer, _TokenCapabilities, _TokenAppContainerSid = 25, 29, 30, 31
_ProcessCommandLineInformation = 60
_INFINITE = 0xFFFFFFFF


class AppContainerError(OSError):
    """The container could not be created, entered or verified. Callers must not fall back to an open process."""


class _STARTUPINFOW(Structure):
    _fields_ = [("cb", c_uint32), ("lpReserved", c_void_p), ("lpDesktop", c_void_p), ("lpTitle", c_void_p),
                ("dwX", c_uint32), ("dwY", c_uint32), ("dwXSize", c_uint32), ("dwYSize", c_uint32),
                ("dwXCountChars", c_uint32), ("dwYCountChars", c_uint32), ("dwFillAttribute", c_uint32),
                ("dwFlags", c_uint32), ("wShowWindow", ctypes.c_uint16), ("cbReserved2", ctypes.c_uint16),
                ("lpReserved2", c_void_p), ("hStdInput", c_void_p), ("hStdOutput", c_void_p), ("hStdError", c_void_p)]


class _STARTUPINFOEXW(Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", c_void_p)]


class _PROCESS_INFORMATION(Structure):
    _fields_ = [("hProcess", c_void_p), ("hThread", c_void_p), ("dwProcessId", c_uint32), ("dwThreadId", c_uint32)]


class _SECURITY_CAPABILITIES(Structure):
    _fields_ = [("AppContainerSid", c_void_p), ("Capabilities", c_void_p), ("CapabilityCount", c_uint32),
                ("Reserved", c_uint32)]


_libs: Any = None


def _api() -> Any:
    global _libs
    if _libs is not None:
        return _libs
    if not IS_WINDOWS:
        raise AppContainerError("AppContainer exists only on Windows")

    class L:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        u = ctypes.WinDLL("userenv", use_last_error=True)
        o = ctypes.WinDLL("ole32", use_last_error=True)

    def sig(fn: Any, res: Any, *args: Any) -> None:
        fn.restype, fn.argtypes = res, list(args)
    k, a, u = L.k, L.a, L.u
    sig(u.CreateAppContainerProfile, c_uint32, c_wchar_p, c_wchar_p, c_wchar_p, c_void_p, c_uint32, POINTER(c_void_p))
    sig(u.DeleteAppContainerProfile, c_uint32, c_wchar_p)
    sig(u.GetAppContainerFolderPath, c_uint32, c_wchar_p, POINTER(c_void_p))
    sig(L.o.CoTaskMemFree, None, c_void_p)
    sig(u.DeriveAppContainerSidFromAppContainerName, c_uint32, c_wchar_p, POINTER(c_void_p))
    sig(a.FreeSid, c_void_p, c_void_p)
    sig(a.ConvertSidToStringSidW, c_uint32, c_void_p, POINTER(c_void_p))
    sig(a.OpenProcessToken, c_uint32, c_void_p, c_uint32, POINTER(c_void_p))
    sig(a.IsTokenRestricted, c_uint32, c_void_p)
    sig(a.GetTokenInformation, c_uint32, c_void_p, c_uint32, c_void_p, c_uint32, POINTER(c_uint32))
    sig(k.LocalFree, c_void_p, c_void_p)
    sig(k.CloseHandle, c_uint32, c_void_p)
    sig(k.OpenProcess, c_void_p, c_uint32, c_uint32, c_uint32)
    sig(k.GetStartupInfoW, None, POINTER(_STARTUPINFOW))
    sig(k.GetHandleInformation, c_uint32, c_void_p, POINTER(c_uint32))
    sig(k.SetHandleInformation, c_uint32, c_void_p, c_uint32, c_uint32)
    sig(k.InitializeProcThreadAttributeList, c_uint32, c_void_p, c_uint32, c_uint32, POINTER(c_size_t))
    sig(k.UpdateProcThreadAttribute, c_uint32, c_void_p, c_uint32, c_size_t, c_void_p, c_size_t, c_void_p, c_void_p)
    sig(k.DeleteProcThreadAttributeList, None, c_void_p)
    sig(k.CreateProcessW, c_uint32, c_wchar_p, c_void_p, c_void_p, c_void_p, c_uint32, c_uint32, c_void_p, c_wchar_p,
        c_void_p, POINTER(_PROCESS_INFORMATION))
    sig(k.ResumeThread, c_uint32, c_void_p)
    sig(k.TerminateProcess, c_uint32, c_void_p, c_uint32)
    sig(k.WaitForSingleObject, c_uint32, c_void_p, c_uint32)
    sig(k.GetExitCodeProcess, c_uint32, c_void_p, POINTER(c_uint32))
    _libs = L
    return L


def _win(ok: Any, what: str) -> None:
    if not ok:
        err = ctypes.get_last_error()
        raise AppContainerError(err, "%s failed: %s" % (what, ctypes.FormatError(err).strip()))


# ------------------------------------------------------------------ profile
def _sid_text(sid: Any) -> str:
    L, p = _api(), c_void_p()
    _win(L.a.ConvertSidToStringSidW(sid, byref(p)), "ConvertSidToStringSid")
    try:
        return ctypes.wstring_at(p.value)
    finally:
        L.k.LocalFree(p)


def container_sid(name: str) -> c_void_p:
    """SID of the container ``name``, computed from the name. Free it with FreeSid."""
    L, sid = _api(), c_void_p()
    hr = L.u.DeriveAppContainerSidFromAppContainerName(name, byref(sid))
    if hr:
        raise AppContainerError("cannot derive the AppContainer SID (HRESULT 0x%08X)" % hr)
    return sid


def container_sid_text(name: str) -> str:
    sid = container_sid(name)
    try:
        return _sid_text(sid)
    finally:
        _api().a.FreeSid(sid)


def container_folder(name: str) -> Optional[str]:
    """The container's own storage, or None if it is not registered. Other containers have no access to it."""
    L, p = _api(), c_void_p()
    if L.u.GetAppContainerFolderPath(container_sid_text(name), byref(p)):
        return None
    try:
        folder = ctypes.wstring_at(p.value)
    finally:
        L.o.CoTaskMemFree(p)
    return folder if os.path.isdir(folder) else None


def register(name: str) -> str:
    """Register the container for this user, with NO capabilities, and return its folder. Windows starts only registered ones."""
    L = _api()
    for attempt in range(20):                   # may fail while another process registers one: look again
        folder = container_folder(name)
        if folder:
            return folder
        made = c_void_p()
        hr = L.u.CreateAppContainerProfile(name, "FORGE sandbox", "Chromium without network access", None, 0, byref(made))
        if made:
            L.a.FreeSid(made)
        if hr:
            time.sleep(0.05)
    raise AppContainerError("cannot register the AppContainer (HRESULT 0x%08X)" % hr)


def unregister(name: str) -> bool:
    """Remove the container and its folder. False if something still uses it."""
    if not name.startswith(NAME_PREFIX):
        raise ValueError("not a FORGE container")
    return _api().u.DeleteAppContainerProfile(name) == 0


_own_name: Optional[str] = None


def own_container() -> str:
    """Name of this worker's container. Random per process, so that no two sandboxes share an identity: programs in one container
    cannot open the processes or the files of another."""
    global _own_name
    if _own_name is None:
        _own_name = "%s%d.%s" % (NAME_PREFIX, os.getpid(), os.urandom(12).hex())
    return _own_name


# ------------------------------------------------------------------ verification
def _token_info(token: Any, cls: int) -> bytes:
    L, n = _api(), c_uint32()
    L.a.GetTokenInformation(token, cls, None, 0, byref(n))
    buf = ctypes.create_string_buffer(max(n.value, 8))
    _win(L.a.GetTokenInformation(token, cls, buf, len(buf), byref(n)), "GetTokenInformation")
    if cls == _TokenAppContainerSid:            # resolve the pointer while the buffer is alive
        sid = c_void_p.from_buffer(buf).value
        return _sid_text(sid).encode() if sid else b""
    if cls == _TokenIntegrityLevel:             # S-1-16-<level>
        return _sid_text(c_void_p.from_buffer(buf)).encode()
    return buf.raw


def _inspect_handle(process: Any) -> Dict[str, Any]:
    L, tok = _api(), c_void_p()
    _win(L.a.OpenProcessToken(process, _TOKEN_QUERY, byref(tok)), "OpenProcessToken")
    try:
        return {"app_container": int.from_bytes(_token_info(tok, _TokenIsAppContainer)[:4], "little") != 0,
                "capabilities": int.from_bytes(_token_info(tok, _TokenCapabilities)[:4], "little"),
                "sid": _token_info(tok, _TokenAppContainerSid).decode() or None,
                "restricted": bool(L.a.IsTokenRestricted(tok)),
                "integrity": int(_token_info(tok, _TokenIntegrityLevel).decode().rsplit("-", 1)[1])}
    finally:
        L.k.CloseHandle(tok)


def inspect_process(pid: int) -> Dict[str, Any]:
    """Protections read from the token the kernel enforces, not from our own settings, and the process's role.

    ``{app_container, capabilities, sid, restricted, integrity, type}``; ``type`` is Chromium's ("browser" for the main one).
    """
    L = _api()
    h = L.k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
    _win(h, "OpenProcess(%d)" % pid)
    try:
        return dict(_inspect_handle(h), type=_chromium_type(_command_line(h)))
    finally:
        L.k.CloseHandle(h)


def _command_line(process: Any) -> str:
    fn = ctypes.WinDLL("ntdll").NtQueryInformationProcess       # type: ignore[attr-defined]
    fn.restype, fn.argtypes = c_uint32, [c_void_p, c_uint32, c_void_p, c_uint32, POINTER(c_uint32)]
    n, buf = c_uint32(), ctypes.create_string_buffer(70000)     # a command line has at most 32,767 characters
    if fn(process, _ProcessCommandLineInformation, buf, len(buf), byref(n)):
        raise AppContainerError("cannot read a process's command line")
    start = 2 * sizeof(c_void_p)                                # after the UNICODE_STRING header
    return buf.raw[start:start + int.from_bytes(buf.raw[:2], "little")].decode("utf-16-le", "replace")


def _chromium_type(command: str) -> str:
    return command.split("--type=", 1)[1].split()[0].strip('"') if "--type=" in command else "browser"


def _require_isolated(info: Dict[str, Any], sid: str) -> None:
    if not info["app_container"] or info["capabilities"] != 0 or info["sid"] != sid:
        raise AppContainerError("the process is not in the expected network-less container: %r" % (info,))


# ------------------------------------------------------------------ launcher
def _quote(args: List[str]) -> str:
    import subprocess
    return subprocess.list2cmdline(args)


def _inheritable(handles: List[Optional[int]]) -> List[int]:
    L, out = _api(), []
    for h in handles:
        flags = c_uint32()
        if h and h not in (c_void_p(-1).value, c_void_p(-2).value) and h not in out \
                and L.k.GetHandleInformation(h, byref(flags)):
            _win(L.k.SetHandleInformation(h, 1, 1), "SetHandleInformation")
            out.append(h)
    return out


def _crt_handles(si: _STARTUPINFOW) -> List[Optional[int]]:
    """Handles in the C runtime's inheritance block (int count, count flag bytes, count handles).

    Playwright passes its debugging pipe as descriptors 3 and 4 this way."""
    if not si.lpReserved2 or si.cbReserved2 < 4:
        return []
    raw = ctypes.string_at(si.lpReserved2, si.cbReserved2)
    n, size = int.from_bytes(raw[:4], "little"), sizeof(c_void_p)
    if 4 + n * (1 + size) > len(raw):
        raise AppContainerError("malformed descriptor block")
    return [int.from_bytes(raw[4 + n + i * size:4 + n + (i + 1) * size], "little") for i in range(n)]


def launch(name: str, argv: List[str]) -> int:
    """Run ``argv`` in the container with this process's standard and C-runtime handles; return its exit code.

    The child is created suspended and starts only after its token has been checked."""
    L = _api()
    parent = _STARTUPINFOW()
    L.k.GetStartupInfoW(byref(parent))
    register(name)
    sid = container_sid(name)
    caps = _SECURITY_CAPABILITIES(sid, None, 0, 0)
    six = _STARTUPINFOEXW()
    six.StartupInfo.cb = sizeof(six)
    si = six.StartupInfo
    si.cbReserved2, si.lpReserved2 = parent.cbReserved2, parent.lpReserved2
    if parent.dwFlags & _STARTF_USESTDHANDLES:
        si.dwFlags = _STARTF_USESTDHANDLES
        si.hStdInput, si.hStdOutput, si.hStdError = parent.hStdInput, parent.hStdOutput, parent.hStdError
    handles = _inheritable(_crt_handles(parent) + [si.hStdInput, si.hStdOutput, si.hStdError])
    harr = (c_void_p * max(1, len(handles)))(*handles)
    count, size = 2 if handles else 1, c_size_t()
    L.k.InitializeProcThreadAttributeList(None, count, 0, byref(size))
    attrs = (c_ubyte * size.value)()
    _win(L.k.InitializeProcThreadAttributeList(attrs, count, 0, byref(size)), "InitializeProcThreadAttributeList")
    pi = _PROCESS_INFORMATION()
    try:
        _win(L.k.UpdateProcThreadAttribute(attrs, 0, _ATTR_SECURITY_CAPABILITIES, byref(caps), sizeof(caps), None, None),
             "UpdateProcThreadAttribute(capabilities)")
        if handles:
            _win(L.k.UpdateProcThreadAttribute(attrs, 0, _ATTR_HANDLE_LIST, harr, sizeof(c_void_p) * len(handles),
                                               None, None), "UpdateProcThreadAttribute(handles)")
        six.lpAttributeList = ctypes.cast(attrs, c_void_p)
        cmd = ctypes.create_unicode_buffer(_quote(argv))
        _win(L.k.CreateProcessW(argv[0], cmd, None, None, 1 if handles else 0,
                                _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT | _CREATE_SUSPENDED,
                                None, os.path.dirname(argv[0]) or None, byref(six), byref(pi)), "CreateProcess")
    finally:
        L.k.DeleteProcThreadAttributeList(attrs)
    try:
        try:
            _require_isolated(_inspect_handle(pi.hProcess), _sid_text(sid))
        except BaseException:
            L.k.TerminateProcess(pi.hProcess, LAUNCH_FAILED_EXIT)
            raise
        L.k.ResumeThread(pi.hThread)
        L.k.WaitForSingleObject(pi.hProcess, _INFINITE)
        code = c_uint32()
        L.k.GetExitCodeProcess(pi.hProcess, byref(code))
        return code.value
    finally:
        L.k.CloseHandle(pi.hThread)
        L.k.CloseHandle(pi.hProcess)
        L.a.FreeSid(sid)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[0] != "--launch" or not args[1].startswith(NAME_PREFIX):
        sys.stderr.write("usage: _appcontainer.py --launch <container name> <program> [args...]\n")
        return LAUNCH_FAILED_EXIT
    try:
        return launch(args[1], args[2:])
    except OSError as exc:
        sys.stderr.write("forge-appcontainer: %s\n" % exc)
        return LAUNCH_FAILED_EXIT


if __name__ == "__main__":
    sys.exit(main())
