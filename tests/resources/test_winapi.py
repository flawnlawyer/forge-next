"""Struct layouts (ported from M0 test_m0.py) and Windows binding behaviour."""
import ctypes
import subprocess
import sys
import time

import pytest

from forge.resources import _winapi as w

from _res_helpers import windows_only

X64 = ctypes.sizeof(ctypes.c_void_p) == 8


@pytest.mark.skipif(not X64, reason="documented layouts below are for 64-bit")
class TestStructLayouts:
    def test_sizes(self):
        expected = {
            w.MEMORYSTATUSEX: 64,
            w.PROCESS_MEMORY_COUNTERS_EX: 80,
            w.SYSTEM_POWER_STATUS: 12,
            w.FILETIME: 8,
            w.GUID: 16,
            w.JOBOBJECT_BASIC_LIMIT_INFORMATION: 64,
            w.IO_COUNTERS: 48,
            w.JOBOBJECT_EXTENDED_LIMIT_INFORMATION: 144,
            w.JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: 48,
            w.JOBOBJECT_CPU_RATE_CONTROL_INFORMATION: 8,
            w.JOBOBJECT_ASSOCIATE_COMPLETION_PORT: 16,
            w.JOBOBJECT_BASIC_PROCESS_ID_LIST_HEADER: 8,
        }
        for cls, size in expected.items():
            assert ctypes.sizeof(cls) == size, cls.__name__

    def test_offsets(self):
        E = w.JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        B = w.JOBOBJECT_BASIC_LIMIT_INFORMATION
        A = w.JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        expected = [
            (w.MEMORYSTATUSEX, "ullTotalPhys", 8),
            (w.PROCESS_MEMORY_COUNTERS_EX, "PeakWorkingSetSize", 8),
            (w.PROCESS_MEMORY_COUNTERS_EX, "PagefileUsage", 56),
            (w.PROCESS_MEMORY_COUNTERS_EX, "PrivateUsage", 72),
            (B, "LimitFlags", 16),
            (B, "MinimumWorkingSetSize", 24),
            (B, "ActiveProcessLimit", 40),
            (B, "Affinity", 48),
            (E, "IoInfo", 64),
            (E, "ProcessMemoryLimit", 112),
            (E, "JobMemoryLimit", 120),
            (E, "PeakProcessMemoryUsed", 128),
            (E, "PeakJobMemoryUsed", 136),
            (A, "TotalPageFaultCount", 32),
            (A, "ActiveProcesses", 40),
            (w.JOBOBJECT_ASSOCIATE_COMPLETION_PORT, "CompletionPort", 8),
        ]
        for cls, field, off in expected:
            assert getattr(cls, field).offset == off, (cls.__name__, field)


def test_guid_to_str():
    g = w.GUID(0x381B4222, 0xF694, 0x41F0, (ctypes.c_uint8 * 8)(0x96, 0x85, 0xFF, 0x5B, 0xB2, 0x60, 0xDF, 0x2E))
    assert w.guid_to_str(g) == "381b4222-f694-41f0-9685-ff5bb260df2e"


@pytest.mark.skipif(w.IS_WINDOWS, reason="checks non-Windows behaviour")
def test_windows_api_raises_elsewhere():
    with pytest.raises(w.WindowsOnlyError):
        w.global_memory_status()


@windows_only
class TestWindowsBindings:
    def test_memory_status_plausible(self):
        m = w.global_memory_status()
        assert 0 < m["avail_phys"] <= m["total_phys"]
        assert 0 <= m["memory_load_pct"] <= 100

    def test_process_memory_plausible(self):
        m = w.process_memory()
        assert m["working_set"] > 0
        assert m["peak_working_set"] >= m["working_set"]

    def test_cpu_times_agree_with_stdlib(self):
        end = time.perf_counter() + 0.3
        while time.perf_counter() < end:
            pass
        c = w.process_cpu_seconds()
        assert abs(c["user_s"] + c["kernel_s"] - time.process_time()) < 0.1

    def test_logical_processors(self):
        p = w.logical_processors()
        assert p["active_logical"] >= p["physical_cores"] >= 1

    def test_power_status_fields(self):
        s = w.power_status()
        assert "ac_line_raw" in s and "battery_percent" in s

    def test_system_times_monotonic(self):
        a = w.system_times()
        time.sleep(0.05)
        b = w.system_times()
        assert b["kernel_incl_idle_s"] + b["user_s"] > a["kernel_incl_idle_s"] + a["user_s"]

    def test_job_limits_readback(self):
        with w.Job() as job:
            job.set_process_memory_limit(256 * 1024 * 1024)
            job.set_job_time_limit(1.5)
            job.set_active_process_limit(3)
            ext = job.extended()
            assert ext["process_memory_limit"] == 256 * 1024 * 1024
            assert ext["per_job_user_time_limit_s"] == pytest.approx(1.5)
            assert ext["active_process_limit"] == 3
            flags = ext["limit_flags"]
            for f in (w.JOB_OBJECT_LIMIT_PROCESS_MEMORY, w.JOB_OBJECT_LIMIT_JOB_TIME,
                      w.JOB_OBJECT_LIMIT_ACTIVE_PROCESS, w.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE):
                assert flags & f
            acct = job.accounting()
            assert acct["total_processes"] == 0 and acct["cpu_s"] == 0
            assert job.pids() == []

    def test_cpu_rate_value(self):
        with w.Job() as job:
            assert job.set_cpu_rate_hard_cap(0.5, 10) == 500

    def test_suspended_child_assign_resume_and_messages(self):
        """A CREATE_SUSPENDED child is in the job with zero CPU before NtResumeProcess."""
        with w.Job(completion_port=True) as job:
            p = subprocess.Popen([sys.executable, "-c", "print('ran')"], stdout=subprocess.PIPE, text=True,
                                 creationflags=w.CREATE_SUSPENDED | w.CREATE_NEW_PROCESS_GROUP)
            try:
                job.assign_handle(p._handle)
                assert w.is_process_in_job(("handle", p._handle), job.handle)
                time.sleep(0.2)
                t = w.process_times(p._handle)
                assert t["user_s"] == 0 and t["kernel_s"] == 0
                assert job.accounting()["cpu_s"] == 0
                assert job.pids() == [p.pid]
                w.resume_process(p._handle)
                out, _ = p.communicate(timeout=20)
                assert out.strip() == "ran"
                msgs = [m for m, _ in job.messages()]
                assert w.JOB_OBJECT_MSG_NEW_PROCESS in msgs
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(5)

    def test_process_alive(self):
        import os
        assert w.process_alive(os.getpid())
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait(20)
        time.sleep(0.05)
        assert not w.process_alive(p.pid)
