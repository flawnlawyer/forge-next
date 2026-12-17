"""Minimal ctypes bindings for the Windows APIs FORGE uses (private).

Ported from the M0 spike (``forge_m0/winapi.py``); the struct layouts are unchanged and are
checked for x64 size/offset consistency by ``tests/resources/test_winapi.py``. Additions over
M0: job-wide CPU time, active process limit, job accounting including kernel peak memory,
assignment by process handle, job completion-port notifications, process id listing,
``NtResumeProcess`` for suspended-start, and ``IsProcessInJob`` for arbitrary processes.

This module is import-safe on every platform (no ``ctypes.wintypes``, no ``WinDLL`` at import
time). Calling a Windows-only function elsewhere raises :class:`WindowsOnlyError`.
"""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import (POINTER, Structure, byref, c_int, c_int32, c_int64, c_size_t, c_uint8, c_uint16,
                    c_uint32, c_uint64, c_void_p, c_wchar_p, sizeof)
from typing import Any, List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

# Fixed-width aliases (avoids ctypes.wintypes so this imports everywhere).
DWORD = c_uint32
WORD = c_uint16
BYTE = c_uint8
BOOL = c_int32
ULONGLONG = c_uint64
LARGE_INTEGER = c_int64
SIZE_T = c_size_t
ULONG_PTR = c_size_t
HANDLE = c_void_p
LONG = c_int32

# Access rights
PROCESS_TERMINATE = 0x0001
PROCESS_VM_READ = 0x0010
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000

# Process creation flags (subprocess exposes some of these only on Windows)
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

STILL_ACTIVE = 259
STATUS_QUOTA_EXCEEDED = 0xC0000044   # exit code observed in M0 when the job CPU-time limit fired

# Job object limit flags
JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

# Job object information classes
JobObjectBasicAccountingInformation = 1
JobObjectBasicProcessIdList = 3
JobObjectAssociateCompletionPortInformation = 7
JobObjectExtendedLimitInformation = 9
JobObjectCpuRateControlInformation = 15

# Job completion-port message ids (lpNumberOfBytesTransferred of GetQueuedCompletionStatus)
JOB_OBJECT_MSG_END_OF_JOB_TIME = 1
JOB_OBJECT_MSG_END_OF_PROCESS_TIME = 2
JOB_OBJECT_MSG_ACTIVE_PROCESS_LIMIT = 3
JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO = 4
JOB_OBJECT_MSG_NEW_PROCESS = 6
JOB_OBJECT_MSG_EXIT_PROCESS = 7
JOB_OBJECT_MSG_ABNORMAL_EXIT_PROCESS = 8
JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT = 9
JOB_OBJECT_MSG_JOB_MEMORY_LIMIT = 10
JOB_MESSAGE_NAMES = {
    1: "end_of_job_time", 2: "end_of_process_time", 3: "active_process_limit",
    4: "active_process_zero", 6: "new_process", 7: "exit_process", 8: "abnormal_exit_process",
    9: "process_memory_limit", 10: "job_memory_limit",
}

# CPU rate control flags
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4

RelationProcessorCore = 0
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_MORE_DATA = 234
WAIT_TIMEOUT = 258
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class WindowsOnlyError(RuntimeError):
    """Raised when a Windows-only API is called on another platform."""


# ---------------------------------------------------------------- structures
class MEMORYSTATUSEX(Structure):
    _fields_ = [
        ("dwLength", DWORD),
        ("dwMemoryLoad", DWORD),
        ("ullTotalPhys", ULONGLONG),
        ("ullAvailPhys", ULONGLONG),
        ("ullTotalPageFile", ULONGLONG),
        ("ullAvailPageFile", ULONGLONG),
        ("ullTotalVirtual", ULONGLONG),
        ("ullAvailVirtual", ULONGLONG),
        ("ullAvailExtendedVirtual", ULONGLONG),
    ]


class PROCESS_MEMORY_COUNTERS_EX(Structure):
    _fields_ = [
        ("cb", DWORD),
        ("PageFaultCount", DWORD),
        ("PeakWorkingSetSize", SIZE_T),
        ("WorkingSetSize", SIZE_T),
        ("QuotaPeakPagedPoolUsage", SIZE_T),
        ("QuotaPagedPoolUsage", SIZE_T),
        ("QuotaPeakNonPagedPoolUsage", SIZE_T),
        ("QuotaNonPagedPoolUsage", SIZE_T),
        ("PagefileUsage", SIZE_T),
        ("PeakPagefileUsage", SIZE_T),
        ("PrivateUsage", SIZE_T),
    ]


class SYSTEM_POWER_STATUS(Structure):
    _fields_ = [
        ("ACLineStatus", BYTE),
        ("BatteryFlag", BYTE),
        ("BatteryLifePercent", BYTE),
        ("SystemStatusFlag", BYTE),
        ("BatteryLifeTime", DWORD),
        ("BatteryFullLifeTime", DWORD),
    ]


class FILETIME(Structure):
    _fields_ = [("dwLowDateTime", DWORD), ("dwHighDateTime", DWORD)]


class GUID(Structure):
    _fields_ = [
        ("Data1", c_uint32),
        ("Data2", c_uint16),
        ("Data3", c_uint16),
        ("Data4", c_uint8 * 8),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", LARGE_INTEGER),
        ("PerJobUserTimeLimit", LARGE_INTEGER),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", SIZE_T),
        ("MaximumWorkingSetSize", SIZE_T),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", ULONG_PTR),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class IO_COUNTERS(Structure):
    _fields_ = [
        ("ReadOperationCount", ULONGLONG),
        ("WriteOperationCount", ULONGLONG),
        ("OtherOperationCount", ULONGLONG),
        ("ReadTransferCount", ULONGLONG),
        ("WriteTransferCount", ULONGLONG),
        ("OtherTransferCount", ULONGLONG),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", SIZE_T),
        ("JobMemoryLimit", SIZE_T),
        ("PeakProcessMemoryUsed", SIZE_T),
        ("PeakJobMemoryUsed", SIZE_T),
    ]


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(Structure):
    _fields_ = [
        ("TotalUserTime", LARGE_INTEGER),
        ("TotalKernelTime", LARGE_INTEGER),
        ("ThisPeriodTotalUserTime", LARGE_INTEGER),
        ("ThisPeriodTotalKernelTime", LARGE_INTEGER),
        ("TotalPageFaultCount", DWORD),
        ("TotalProcesses", DWORD),
        ("ActiveProcesses", DWORD),
        ("TotalTerminatedProcesses", DWORD),
    ]


class JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(Structure):
    # Native layout: { DWORD ControlFlags; union { DWORD CpuRate; DWORD Weight;
    # struct { WORD MinRate; WORD MaxRate; }; }; } - 8 bytes. We use the CpuRate view.
    _fields_ = [("ControlFlags", DWORD), ("CpuRate", DWORD)]


class JOBOBJECT_ASSOCIATE_COMPLETION_PORT(Structure):
    _fields_ = [("CompletionKey", c_void_p), ("CompletionPort", HANDLE)]


class JOBOBJECT_BASIC_PROCESS_ID_LIST_HEADER(Structure):
    # Followed in memory by ULONG_PTR ProcessIdList[NumberOfProcessIdsInList].
    _fields_ = [("NumberOfAssignedProcesses", DWORD), ("NumberOfProcessIdsInList", DWORD)]


# ------------------------------------------------------------------ helpers
def guid_to_str(g: GUID) -> str:
    d = bytes(g.Data4)
    return "%08x-%04x-%04x-%02x%02x-%02x%02x%02x%02x%02x%02x" % (
        g.Data1, g.Data2, g.Data3, d[0], d[1], d[2], d[3], d[4], d[5], d[6], d[7])


def filetime_to_int(f: FILETIME) -> int:
    return (int(f.dwHighDateTime) << 32) | int(f.dwLowDateTime)


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise WindowsOnlyError("Windows-only API called on " + sys.platform)


def _last_error() -> int:
    return ctypes.get_last_error()  # type: ignore[attr-defined]


def _winerror() -> OSError:
    return ctypes.WinError(_last_error())  # type: ignore[attr-defined]


def _check(ok: Any) -> None:
    if not ok:
        raise _winerror()


class _Api:
    k: Any
    ps: Any
    nt: Any


_api: Optional[_Api] = None
_api_lock = threading.Lock()


def _load() -> _Api:
    global _api
    if _api is not None:
        return _api
    _require_windows()
    with _api_lock:
        if _api is not None:
            return _api
        api = _Api()
        k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        ps = ctypes.WinDLL("psapi", use_last_error=True)  # type: ignore[attr-defined]
        nt = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]

        def sig(fn: Any, restype: Any, *argtypes: Any) -> None:
            fn.restype = restype
            fn.argtypes = list(argtypes)

        sig(k.GlobalMemoryStatusEx, BOOL, POINTER(MEMORYSTATUSEX))
        sig(k.GetSystemPowerStatus, BOOL, POINTER(SYSTEM_POWER_STATUS))
        sig(k.GetCurrentProcess, HANDLE)
        sig(k.OpenProcess, HANDLE, DWORD, BOOL, DWORD)
        sig(k.CloseHandle, BOOL, HANDLE)
        sig(k.GetExitCodeProcess, BOOL, HANDLE, POINTER(DWORD))
        sig(k.TerminateProcess, BOOL, HANDLE, c_uint32)
        sig(k.GetProcessTimes, BOOL, HANDLE, POINTER(FILETIME), POINTER(FILETIME),
            POINTER(FILETIME), POINTER(FILETIME))
        sig(k.GetSystemTimes, BOOL, POINTER(FILETIME), POINTER(FILETIME), POINTER(FILETIME))
        sig(k.IsProcessInJob, BOOL, HANDLE, HANDLE, POINTER(BOOL))
        sig(k.CreateJobObjectW, HANDLE, c_void_p, c_wchar_p)
        sig(k.SetInformationJobObject, BOOL, HANDLE, c_int, c_void_p, DWORD)
        sig(k.QueryInformationJobObject, BOOL, HANDLE, c_int, c_void_p, DWORD, POINTER(DWORD))
        sig(k.AssignProcessToJobObject, BOOL, HANDLE, HANDLE)
        sig(k.TerminateJobObject, BOOL, HANDLE, c_uint32)
        sig(k.GetActiveProcessorCount, DWORD, WORD)
        sig(k.GetLogicalProcessorInformationEx, BOOL, c_int, c_void_p, POINTER(DWORD))
        sig(k.CreateIoCompletionPort, HANDLE, HANDLE, HANDLE, ULONG_PTR, DWORD)
        sig(k.GetQueuedCompletionStatus, BOOL, HANDLE, POINTER(DWORD), POINTER(ULONG_PTR),
            POINTER(c_void_p), DWORD)
        sig(ps.GetProcessMemoryInfo, BOOL, HANDLE, POINTER(PROCESS_MEMORY_COUNTERS_EX), DWORD)
        sig(nt.NtResumeProcess, LONG, HANDLE)
        sig(nt.NtSuspendProcess, LONG, HANDLE)
        api.k, api.ps, api.nt = k, ps, nt
        _api = api
        return api


def _open_process(pid: int, access_options: List[int]) -> Tuple[int, int]:
    api = _load()
    for access in access_options:
        h = api.k.OpenProcess(access, False, int(pid))
        if h:
            return h, access
    raise _winerror()


def _as_handle(h: Any) -> c_void_p:
    """Accept an int, a ``subprocess.Handle`` (int subclass) or a c_void_p."""
    if isinstance(h, c_void_p):
        return h
    return c_void_p(int(h))


# ------------------------------------------------------------ system queries
def global_memory_status() -> dict:
    api = _load()
    s = MEMORYSTATUSEX()
    s.dwLength = sizeof(s)
    _check(api.k.GlobalMemoryStatusEx(byref(s)))
    return {
        "memory_load_pct": int(s.dwMemoryLoad),
        "total_phys": int(s.ullTotalPhys),
        "avail_phys": int(s.ullAvailPhys),
        # Commit limit / available commit. Documented as "system or current process,
        # whichever is smaller"; kept raw (not a swap figure).
        "total_pagefile_raw": int(s.ullTotalPageFile),
        "avail_pagefile_raw": int(s.ullAvailPageFile),
        "total_virtual_process": int(s.ullTotalVirtual),
        "avail_virtual_process": int(s.ullAvailVirtual),
    }


def _memory_counters(h: Any) -> dict:
    api = _load()
    c = PROCESS_MEMORY_COUNTERS_EX()
    c.cb = sizeof(c)
    _check(api.ps.GetProcessMemoryInfo(_as_handle(h), byref(c), sizeof(c)))
    return {
        "working_set": int(c.WorkingSetSize),
        "peak_working_set": int(c.PeakWorkingSetSize),
        "commit": int(c.PagefileUsage),
        "peak_commit": int(c.PeakPagefileUsage),
        "private_bytes": int(c.PrivateUsage),
        "page_fault_count": int(c.PageFaultCount),
    }


def process_memory(pid: Optional[int] = None) -> dict:
    """Working set, kernel peak working set, commit, peak commit, private bytes."""
    api = _load()
    if pid is None:
        return _memory_counters(api.k.GetCurrentProcess())
    h, _ = _open_process(pid, [PROCESS_QUERY_INFORMATION | PROCESS_VM_READ,
                               PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ,
                               PROCESS_QUERY_LIMITED_INFORMATION])
    try:
        return _memory_counters(h)
    finally:
        api.k.CloseHandle(h)


def process_times(handle: Any) -> dict:
    """User and kernel CPU-seconds of a process given an open handle."""
    api = _load()
    c, e, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    _check(api.k.GetProcessTimes(_as_handle(handle), byref(c), byref(e), byref(kt), byref(ut)))
    return {"user_s": filetime_to_int(ut) / 1e7, "kernel_s": filetime_to_int(kt) / 1e7,
            "create_filetime": filetime_to_int(c)}


def process_cpu_seconds(pid: Optional[int] = None) -> dict:
    """User and kernel CPU-seconds consumed by one process (GetProcessTimes)."""
    api = _load()
    if pid is None:
        t = process_times(api.k.GetCurrentProcess())
    else:
        h, _ = _open_process(pid, [PROCESS_QUERY_LIMITED_INFORMATION])
        try:
            t = process_times(h)
        finally:
            api.k.CloseHandle(h)
    return {"user_s": t["user_s"], "kernel_s": t["kernel_s"]}


def system_times() -> dict:
    """System-wide cumulative times in seconds. Kernel time INCLUDES idle time."""
    api = _load()
    i, k, u = FILETIME(), FILETIME(), FILETIME()
    _check(api.k.GetSystemTimes(byref(i), byref(k), byref(u)))
    return {"idle_s": filetime_to_int(i) / 1e7, "kernel_incl_idle_s": filetime_to_int(k) / 1e7,
            "user_s": filetime_to_int(u) / 1e7}


def power_status() -> dict:
    api = _load()
    s = SYSTEM_POWER_STATUS()
    _check(api.k.GetSystemPowerStatus(byref(s)))
    ac = {0: "offline (on battery)", 1: "online (AC)", 255: "unknown"}.get(int(s.ACLineStatus), "other")
    pct = None if s.BatteryLifePercent == 255 else int(s.BatteryLifePercent)
    life = None if s.BatteryLifeTime == 0xFFFFFFFF else int(s.BatteryLifeTime)
    return {
        "ac_line_status": ac,
        "ac_line_raw": int(s.ACLineStatus),
        "battery_flag_raw": int(s.BatteryFlag),
        "battery_percent": pct,
        "battery_saver_on": int(s.SystemStatusFlag) == 1,
        "battery_seconds_remaining": life,
        "no_system_battery": bool(int(s.BatteryFlag) & 128) and int(s.BatteryFlag) != 255,
    }


def logical_processors() -> dict:
    """Active logical processors (all groups) and physical core count."""
    api = _load()
    active = int(api.k.GetActiveProcessorCount(0xFFFF))
    needed = DWORD(0)
    api.k.GetLogicalProcessorInformationEx(RelationProcessorCore, None, byref(needed))
    if _last_error() != ERROR_INSUFFICIENT_BUFFER or needed.value == 0:
        raise _winerror()
    buf = ctypes.create_string_buffer(needed.value)
    _check(api.k.GetLogicalProcessorInformationEx(RelationProcessorCore, buf, byref(needed)))
    raw = buf.raw[: needed.value]
    offset, cores = 0, 0
    while offset + 8 <= len(raw):
        rel = int.from_bytes(raw[offset:offset + 4], "little")
        size = int.from_bytes(raw[offset + 4:offset + 8], "little")
        if size == 0:
            break
        if rel == RelationProcessorCore:
            cores += 1
        offset += size
    return {"active_logical": active, "physical_cores": cores}


def is_process_in_job(process: Any = None, job: Any = None) -> bool:
    """IsProcessInJob. ``process``: None (current), a pid (int) or ``handle=`` via a tuple.

    ``job`` None means "any job". Pass ``("handle", h)`` to use an already-open handle.
    """
    api = _load()
    res = BOOL(0)
    jh = None if job is None else _as_handle(job)
    if process is None:
        _check(api.k.IsProcessInJob(api.k.GetCurrentProcess(), jh, byref(res)))
        return bool(res.value)
    if isinstance(process, tuple) and process and process[0] == "handle":
        _check(api.k.IsProcessInJob(_as_handle(process[1]), jh, byref(res)))
        return bool(res.value)
    h, _ = _open_process(int(process), [PROCESS_QUERY_LIMITED_INFORMATION])
    try:
        _check(api.k.IsProcessInJob(h, jh, byref(res)))
        return bool(res.value)
    finally:
        api.k.CloseHandle(h)


def is_current_process_in_job() -> bool:
    return is_process_in_job(None)


def process_alive(pid: int) -> bool:
    """True if ``pid`` names a running process (best effort; pid reuse is not detected)."""
    api = _load()
    h = api.k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    try:
        code = DWORD(0)
        if not api.k.GetExitCodeProcess(h, byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        api.k.CloseHandle(h)


def resume_process(handle: Any) -> None:
    """Resume all threads of a process created with CREATE_SUSPENDED (ntdll.NtResumeProcess)."""
    status = _load().nt.NtResumeProcess(_as_handle(handle))
    if status != 0:
        raise OSError("NtResumeProcess failed: NTSTATUS 0x%08x" % (status & 0xFFFFFFFF))


def suspend_process(handle: Any) -> None:
    status = _load().nt.NtSuspendProcess(_as_handle(handle))
    if status != 0:
        raise OSError("NtSuspendProcess failed: NTSTATUS 0x%08x" % (status & 0xFFFFFFFF))


def terminate_process(handle: Any, exit_code: int = 1) -> bool:
    return bool(_load().k.TerminateProcess(_as_handle(handle), exit_code))


# ---------------------------------------------------------------- job objects
class Job:
    """Windows Job Object wrapper.

    KILL_ON_JOB_CLOSE is set by default so a crashed parent cannot leave orphaned children.
    Children created by a process in the job inherit the job (no BREAKAWAY_OK flag is ever set).
    """

    def __init__(self, kill_on_close: bool = True, *, completion_port: bool = False) -> None:
        api = _load()
        h = api.k.CreateJobObjectW(None, None)
        if not h:
            raise _winerror()
        self.handle = h
        self._closed = False
        self._port: Optional[int] = None
        self._ext = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        if kill_on_close:
            self._ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            self._apply_ext()
            if completion_port:
                self._associate_port()
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------- limits
    def _apply_ext(self) -> None:
        api = _load()
        _check(api.k.SetInformationJobObject(
            self.handle, JobObjectExtendedLimitInformation, byref(self._ext), sizeof(self._ext)))

    def set_process_memory_limit(self, limit_bytes: int) -> None:
        """Per-process committed-memory limit (JOB_OBJECT_LIMIT_PROCESS_MEMORY)."""
        self._ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY
        self._ext.ProcessMemoryLimit = int(limit_bytes)
        self._apply_ext()

    def set_job_memory_limit(self, limit_bytes: int) -> None:
        """Job-wide committed-memory limit (JOB_OBJECT_LIMIT_JOB_MEMORY)."""
        self._ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY
        self._ext.JobMemoryLimit = int(limit_bytes)
        self._apply_ext()

    def set_process_time_limit(self, seconds: float) -> None:
        """Per-process USER-mode CPU-time limit. M0: unreliable; kept for experiments only."""
        self._ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PROCESS_TIME
        self._ext.BasicLimitInformation.PerProcessUserTimeLimit = int(seconds * 1e7)
        self._apply_ext()

    def set_job_time_limit(self, seconds: float) -> None:
        """Job-wide USER-mode CPU-time limit (100 ns units). M0: enforced only if set before assign."""
        self._ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_JOB_TIME
        self._ext.BasicLimitInformation.PerJobUserTimeLimit = int(seconds * 1e7)
        self._apply_ext()

    def set_active_process_limit(self, n: int) -> None:
        """Maximum simultaneously active processes in the job (creation beyond it fails)."""
        if n < 1:
            raise ValueError("active process limit must be >= 1")
        self._ext.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        self._ext.BasicLimitInformation.ActiveProcessLimit = int(n)
        self._apply_ext()

    def set_cpu_rate_hard_cap(self, core_equivalents: float, logical_cpus: int) -> int:
        """Hard cap on CPU rate. CpuRate is in 1/100 of a percent of TOTAL machine capacity."""
        api = _load()
        rate = int(round(core_equivalents / float(logical_cpus) * 10000))
        rate = max(1, min(10000, rate))
        info = JOBOBJECT_CPU_RATE_CONTROL_INFORMATION()
        info.ControlFlags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
        info.CpuRate = rate
        _check(api.k.SetInformationJobObject(
            self.handle, JobObjectCpuRateControlInformation, byref(info), sizeof(info)))
        return rate

    # ------------------------------------------------------- notifications
    def _associate_port(self) -> None:
        api = _load()
        port = api.k.CreateIoCompletionPort(c_void_p(INVALID_HANDLE_VALUE), None, 0, 1)
        if not port:
            raise _winerror()
        info = JOBOBJECT_ASSOCIATE_COMPLETION_PORT()
        info.CompletionKey = c_void_p(self.handle)
        info.CompletionPort = port
        if not api.k.SetInformationJobObject(self.handle, JobObjectAssociateCompletionPortInformation,
                                             byref(info), sizeof(info)):
            err = _winerror()
            api.k.CloseHandle(port)
            raise err
        self._port = port

    @property
    def has_port(self) -> bool:
        return self._port is not None

    def messages(self, max_messages: int = 64) -> List[Tuple[int, int]]:
        """Drain pending job notifications without blocking: list of (message_id, pid)."""
        if self._port is None or self._closed:
            return []
        api = _load()
        out: List[Tuple[int, int]] = []
        for _ in range(max_messages):
            msg, key, ov = DWORD(0), ULONG_PTR(0), c_void_p(None)
            if not api.k.GetQueuedCompletionStatus(self._port, byref(msg), byref(key), byref(ov), 0):
                break
            out.append((int(msg.value), int(ov.value or 0)))
        return out

    # ---------------------------------------------------------- membership
    def assign(self, pid: int) -> None:
        api = _load()
        h, _ = _open_process(pid, [PROCESS_SET_QUOTA | PROCESS_TERMINATE])
        try:
            _check(api.k.AssignProcessToJobObject(self.handle, h))
        finally:
            api.k.CloseHandle(h)

    def assign_handle(self, process_handle: Any) -> None:
        """Assign by an already-open process handle (e.g. ``subprocess.Popen._handle``)."""
        _check(_load().k.AssignProcessToJobObject(self.handle, _as_handle(process_handle)))

    def contains(self, pid: int) -> bool:
        return is_process_in_job(pid, self.handle)

    def pids(self) -> List[int]:
        """Process ids currently in the job (JobObjectBasicProcessIdList)."""
        api = _load()
        n = 64
        while True:
            size = sizeof(JOBOBJECT_BASIC_PROCESS_ID_LIST_HEADER) + n * sizeof(ULONG_PTR)
            buf = ctypes.create_string_buffer(size)
            ok = api.k.QueryInformationJobObject(self.handle, JobObjectBasicProcessIdList, buf, size, None)
            hdr = JOBOBJECT_BASIC_PROCESS_ID_LIST_HEADER.from_buffer_copy(buf)
            if ok or _last_error() == ERROR_MORE_DATA:
                if hdr.NumberOfAssignedProcesses > hdr.NumberOfProcessIdsInList and n < 65536:
                    n = int(hdr.NumberOfAssignedProcesses) + 16
                    continue
                arr = (ULONG_PTR * max(1, hdr.NumberOfProcessIdsInList)).from_buffer_copy(
                    buf, sizeof(JOBOBJECT_BASIC_PROCESS_ID_LIST_HEADER))
                return [int(arr[i]) for i in range(hdr.NumberOfProcessIdsInList)]
            raise _winerror()

    # ---------------------------------------------------------- accounting
    def accounting(self) -> dict:
        """CPU and process counters plus kernel-maintained peak committed memory."""
        api = _load()
        info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        _check(api.k.QueryInformationJobObject(
            self.handle, JobObjectBasicAccountingInformation, byref(info), sizeof(info), None))
        ext = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        _check(api.k.QueryInformationJobObject(
            self.handle, JobObjectExtendedLimitInformation, byref(ext), sizeof(ext), None))
        user, kern = info.TotalUserTime / 1e7, info.TotalKernelTime / 1e7
        return {
            "user_s": user,
            "kernel_s": kern,
            "cpu_s": user + kern,
            "total_processes": int(info.TotalProcesses),
            "active_processes": int(info.ActiveProcesses),
            "terminated_processes": int(info.TotalTerminatedProcesses),
            "page_faults": int(info.TotalPageFaultCount),
            "peak_process_memory": int(ext.PeakProcessMemoryUsed),
            "peak_job_memory": int(ext.PeakJobMemoryUsed),
        }

    def extended(self) -> dict:
        api = _load()
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        _check(api.k.QueryInformationJobObject(
            self.handle, JobObjectExtendedLimitInformation, byref(info), sizeof(info), None))
        b = info.BasicLimitInformation
        return {
            "limit_flags": int(b.LimitFlags),
            "per_process_user_time_limit_s": b.PerProcessUserTimeLimit / 1e7,
            "per_job_user_time_limit_s": b.PerJobUserTimeLimit / 1e7,
            "active_process_limit": int(b.ActiveProcessLimit),
            "process_memory_limit": int(info.ProcessMemoryLimit),
            "job_memory_limit": int(info.JobMemoryLimit),
            "peak_process_memory_used": int(info.PeakProcessMemoryUsed),
            "peak_job_memory_used": int(info.PeakJobMemoryUsed),
        }

    # ------------------------------------------------------------ lifecycle
    def terminate(self, exit_code: int = 1) -> bool:
        if self._closed:
            return False
        return bool(_load().k.TerminateJobObject(self.handle, exit_code))

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            api = _load()
            if self._port is not None:
                api.k.CloseHandle(self._port)
                self._port = None
            api.k.CloseHandle(self.handle)

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> "Job":
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self.terminate()
        finally:
            self.close()
