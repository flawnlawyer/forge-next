"""A Windows logon session of its own for the sandbox worker, so that Chromium's native sandbox works inside the container.

Chromium's sandbox puts its restricted processes on a desktop in an extra window station. Windows names an unnamed station
after the logon session, so all Chromium programs of a user session share one, and its access list does not let an
AppContainer create a desktop there; Chromium then aborts. Changing the shared station would weaken other programs.

Instead the worker starts itself again with ``LOGON_NETCREDENTIALS_ONLY``: same user, same rights, same Job Object, but a new
logon session, whose window station does not exist yet. The worker creates it with an access list that names the container.
No administrator rights are needed and no password is used: the credentials given are placeholders, which Windows would
offer only to network servers. Needs the Windows service "Secondary Logon".
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from ctypes import POINTER, Structure, byref, c_uint32, c_void_p, c_wchar_p, sizeof
from typing import Any, List

from forge.sandbox import _appcontainer as ac

CALLER = "FORGE_SANDBOX_CALLER_LOGON"      # logon session of the process that started this one
_LOGON_NETCREDENTIALS_ONLY = 2
_CREATE_NO_WINDOW = 0x08000000
_CWF_CREATE_ONLY = 1
_WINSTA_ALL = 0xF037F
_MAX_COMMAND = 1023                 # documented limit of CreateProcessWithLogonW
# READ_CONTROL | WINSTA_ENUMERATE | WINSTA_CREATEDESKTOP | WINSTA_READATTRIBUTES | WINSTA_ENUMDESKTOPS: no clipboard, atoms, hooks
_CONTAINER_RIGHTS = 0x2010B
_TokenUser, _TokenStatistics = 1, 10


class _SECURITY_ATTRIBUTES(Structure):
    _fields_ = [("nLength", c_uint32), ("lpSecurityDescriptor", c_void_p), ("bInheritHandle", c_uint32)]


def _own_token() -> Any:
    L, tok = ac._api(), c_void_p()
    L.k.GetCurrentProcess.restype = c_void_p
    ac._win(L.a.OpenProcessToken(c_void_p(L.k.GetCurrentProcess()), ac._TOKEN_QUERY, byref(tok)), "OpenProcessToken")
    return tok


def logon_id() -> str:
    """Identifier (LUID) of this process's logon session, from its token."""
    tok = _own_token()
    try:
        return ac._token_info(tok, _TokenStatistics)[8:16].hex()
    finally:
        ac._api().k.CloseHandle(tok)


def entered() -> bool:
    """True if this process was started by :func:`run_in_new_session` and really has another logon session than its caller."""
    caller = os.environ.get(CALLER, "")
    return len(caller) == 16 and caller != logon_id()


def _user_sid() -> str:
    L, tok = ac._api(), _own_token()
    try:
        n = c_uint32()
        L.a.GetTokenInformation(tok, _TokenUser, None, 0, byref(n))
        buf = ctypes.create_string_buffer(max(n.value, 16))
        ac._win(L.a.GetTokenInformation(tok, _TokenUser, buf, len(buf), byref(n)), "GetTokenInformation(user)")
        return ac._sid_text(c_void_p.from_buffer(buf))
    finally:
        L.k.CloseHandle(tok)


def run_in_new_session(argv: List[str]) -> int:
    """Run ``argv`` in a new logon session with this process's standard handles; return its exit code.

    The new process stays in the caller's Job Object, so its limits and kill-on-close apply unchanged."""
    L = ac._api()
    command = subprocess.list2cmdline(argv)
    if len(command) > _MAX_COMMAND:
        raise ac.AppContainerError("the worker's command line is too long for a new logon session")
    fn = L.a.CreateProcessWithLogonW
    fn.restype = c_uint32
    fn.argtypes = [c_wchar_p, c_wchar_p, c_wchar_p, c_uint32, c_wchar_p, c_void_p, c_uint32, c_void_p, c_wchar_p, c_void_p,
                   POINTER(ac._PROCESS_INFORMATION)]
    L.k.GetStdHandle.restype, L.k.GetStdHandle.argtypes = c_void_p, [c_uint32]
    std = [L.k.GetStdHandle(n & 0xFFFFFFFF) for n in (-10, -11, -12)]
    ac._inheritable(std)
    si = ac._STARTUPINFOW()
    si.cb, si.dwFlags = sizeof(si), ac._STARTF_USESTDHANDLES
    si.hStdInput, si.hStdOutput, si.hStdError = std
    env = dict(os.environ, **{CALLER: logon_id()})
    block = ctypes.create_unicode_buffer("".join("%s=%s\0" % kv for kv in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0")
    pi = ac._PROCESS_INFORMATION()
    ac._win(fn("forge-sandbox", ".", "unused", _LOGON_NETCREDENTIALS_ONLY, None, ctypes.create_unicode_buffer(command),
               ac._CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW, block, os.getcwd(), byref(si), byref(pi)),
            "CreateProcessWithLogonW (is the Secondary Logon service disabled?)")
    try:
        L.k.WaitForSingleObject(pi.hProcess, ac._INFINITE)
        code = c_uint32()
        L.k.GetExitCodeProcess(pi.hProcess, byref(code))
        return code.value
    finally:
        L.k.CloseHandle(pi.hThread)
        L.k.CloseHandle(pi.hProcess)


def create_window_station() -> Any:
    """Create this logon session's window station with access for the container. Fails if it exists already, so a station
    shared with other programs is never opened or changed. It lives until the returned handle is closed."""
    if not entered():
        raise ac.AppContainerError("not in a logon session of its own")
    L = ac._api()
    user32 = ctypes.WinDLL("user32", use_last_error=True)       # type: ignore[attr-defined]
    create = user32.CreateWindowStationW
    create.restype, create.argtypes = c_void_p, [c_wchar_p, c_uint32, c_uint32, c_void_p]
    convert = L.a.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.restype, convert.argtypes = c_uint32, [c_wchar_p, c_uint32, c_void_p, c_void_p]
    # owner and system: everything; container: create its desktop. Low label, as the container runs at low integrity.
    sddl = "D:P(A;;GA;;;SY)(A;;GA;;;%s)(A;;0x%X;;;%s)S:(ML;;NW;;;LW)" % (_user_sid(), _CONTAINER_RIGHTS, ac.container_sid_text(ac.own_container()))
    sd = c_void_p()
    ac._win(convert(sddl, 1, byref(sd), None), "ConvertStringSecurityDescriptor")
    try:
        sa = _SECURITY_ATTRIBUTES(sizeof(_SECURITY_ATTRIBUTES), sd, 0)
        station = create(None, _CWF_CREATE_ONLY, _WINSTA_ALL, byref(sa))
        ac._win(station, "CreateWindowStation (the worker needs a logon session of its own)")
        return station
    finally:
        L.k.LocalFree(sd)
