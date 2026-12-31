"""Process limits. Windows tests run real Job Objects with tiny children (<= 256 MiB, <= 3 s CPU).

Measured values are printed (run with ``-s``) so overshoots can be recorded.
"""
import os
import signal
import subprocess
import sys
import time

import pytest

from forge.contracts.errors import LimitsUnavailable, ValidationError
from forge.contracts.protocols import ProcessLimiter
from forge.contracts.types import LimitedRunResult, ProcessLimits
from forge.resources import _winapi, default_limiter, limits_supported, spawn_limited
from forge.resources import limits as limmod

from _res_helpers import PY, LineQueue, MiB, windows_only

ALLOC_CHILD = (
    "import sys\n"
    "chunks=[]\n"
    "try:\n"
    "    for i in range(16):\n"
    "        b=bytearray(16*1024*1024); b[::4096]=b'\\x01'*len(range(0,len(b),4096)); chunks.append(b)\n"
    "        print('alloc', (i+1)*16, flush=True)\n"
    "except MemoryError:\n"
    "    print('memoryerror', len(chunks)*16, flush=True); sys.exit(3)\n"
    "print('completed', flush=True)\n"
)
SPIN_CHILD = "import time\nend=time.perf_counter()+3.0\nwhile time.perf_counter()<end: pass\nprint('done', flush=True)\n"
SLEEP_CHILD = "import time; print('sleeping', flush=True); time.sleep(30); print('woke', flush=True)"
GRANDCHILD_PARENT = (
    "import subprocess, sys, time\n"
    "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
    "print(g.pid, flush=True)\n"
    "time.sleep(30)\n"
)


def _report(name, r):
    print("\n[limits] %s: killed_by=%s exit=%s cpu_s=%s wall_s=%.3f peak=%s" % (
        name, r.killed_by, r.exit_code, r.cpu_s, r.wall_s,
        None if r.peak_memory_bytes is None else "%.1f MiB" % (r.peak_memory_bytes / MiB)))


# ------------------------------------------------------------- portable
def test_validation_errors():
    with pytest.raises(ValidationError):
        spawn_limited("python -c pass", ProcessLimits())
    with pytest.raises(ValidationError):
        spawn_limited([], ProcessLimits())
    for bad in (dict(memory_bytes=0), dict(cpu_time_s=-1), dict(wall_timeout_s=0), dict(max_processes=0),
                dict(cpu_rate_cores=0)):
        with pytest.raises(ValidationError):
            spawn_limited([PY, "-c", "pass"], ProcessLimits(**bad))


def test_limits_supported_shape():
    s = limits_supported()
    assert set(s) >= {"memory", "cpu_time", "cpu_rate", "platform", "notes"}
    if sys.platform == "win32":
        assert s["memory"] and s["cpu_time"] and s["cpu_rate"] and s["platform"] == "windows-job-object"


def test_default_limiter_protocol():
    lim = default_limiter()
    assert isinstance(lim, ProcessLimiter)
    assert lim.available() == bool(limits_supported()["memory"] or limits_supported()["cpu_time"])


def test_unavailable_platform(monkeypatch):
    monkeypatch.setattr(_winapi, "IS_WINDOWS", False)
    monkeypatch.setattr(limmod, "_posix_supported", lambda: False)
    assert limits_supported()["memory"] is False
    lim = default_limiter()
    assert lim.available() is False
    with pytest.raises(LimitsUnavailable):
        lim.run([PY, "-c", "pass"], ProcessLimits())
    with pytest.raises(LimitsUnavailable):
        spawn_limited([PY, "-c", "pass"], ProcessLimits())


def test_posix_backend_attribution_and_preexec_logic(monkeypatch):
    """Pure logic of the POSIX backend (runs on any OS; the real POSIX path is untested here)."""
    monkeypatch.setattr(limmod._procfs, "available", lambda root=None: True)
    lim = ProcessLimits(cpu_time_s=1.0, memory_bytes=64 * MiB)
    for platform, mode in (("darwin", "supervisor-rss-poll-100ms"), ("linux", "RLIMIT_DATA(per-process)+supervisor-rss-poll-100ms")):
        with monkeypatch.context() as m:
            m.setattr(limmod.sys, "platform", platform)
            b = limmod._PosixBackend(lim, rlimit_as=False)
        assert b.polls_memory and b.applied["memory_mode"] == mode
    assert b.preexec() is not None   # RLIMIT_CPU
    sigxcpu = getattr(signal, "SIGXCPU", None)
    if sigxcpu is not None:
        assert b.attribute(-int(sigxcpu), lim, cpu_s=1.0, peak=None, memory_hits=0) == "cpu_time"
    assert b.attribute(-limmod._SIGKILL, lim, cpu_s=1.2, peak=None, memory_hits=0) == "cpu_time"
    assert b.attribute(0, lim, cpu_s=0.1, peak=None, memory_hits=0) is None
    b2 = limmod._PosixBackend(ProcessLimits(memory_bytes=64 * MiB), rlimit_as=True)
    assert b2.applied["memory_mode"].startswith("RLIMIT_AS")
    assert b2.attribute(1, b2.limits, cpu_s=0.1, peak=63 * MiB, memory_hits=0) == "memory"
    assert limmod._PosixBackend(ProcessLimits(), rlimit_as=False).preexec() is None
    monkeypatch.setattr(limmod._procfs, "available", lambda root=None: False)
    with pytest.raises(LimitsUnavailable):
        limmod._PosixBackend(ProcessLimits(memory_bytes=MiB), rlimit_as=False)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX path")
def test_posix_real_cpu_and_wall_limits():
    lim = default_limiter()
    r = lim.run([PY, "-c", SPIN_CHILD], ProcessLimits(cpu_time_s=1.0, wall_timeout_s=10))
    _report("posix cpu", r)
    assert r.killed_by == "cpu_time" and "done" not in r.stdout
    r = lim.run([PY, "-c", SLEEP_CHILD], ProcessLimits(wall_timeout_s=1.0))
    assert r.killed_by == "wall_timeout" and r.wall_s < 3


@pytest.mark.linux
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_linux_children_in_other_sessions_are_counted_and_killed():
    """Regression: Playwright starts Chromium like this, so its memory was not counted and the kill did not reach it."""
    child = "import time; b = bytearray(90 << 20); time.sleep(30)"
    parent = ("import subprocess, sys, time; ps = [subprocess.Popen([sys.executable, '-c', %r], start_new_session=True) for _ in 'ab'];"
              "print(*[p.pid for p in ps], flush=True); time.sleep(30)" % child)      # each fits in the cap, both together do not
    r = default_limiter().run([PY, "-c", parent], ProcessLimits(memory_bytes=128 * MiB, wall_timeout_s=10))
    pids = [int(x) for x in r.stdout.split()]
    until = time.monotonic() + 3
    while any(map(limmod._procfs.proc_stat, pids)) and time.monotonic() < until:
        time.sleep(0.02)
    assert r.killed_by == "memory" and len(pids) == 2 and not any(map(limmod._procfs.proc_stat, pids))


@pytest.mark.linux
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA covers mappings only on Linux")
@pytest.mark.parametrize("size_mib", [1, 16])
def test_linux_memory_cap_does_not_depend_on_polling(size_mib):
    """300 MiB took under 100 ms, the time between two polls, so a child could finish above its cap."""
    code = "b=[bytearray(%d*1024*1024) for _ in range(%d)]; print('allocated-all')" % (size_mib, 304 // size_mib)
    for _ in range(10):
        r = default_limiter().run([PY, "-c", code], ProcessLimits(memory_bytes=256 * MiB, wall_timeout_s=20))
        assert "allocated-all" not in r.stdout and r.exit_code != 0
        assert r.killed_by == "memory" or "MemoryError" in r.stderr
        assert "RLIMIT_DATA" in r.limits_applied["memory_mode"]
    r = default_limiter().run([PY, "-c", "import mmap; m=mmap.mmap(-1, 2**32, prot=0, flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS); print('reserved')"],
                              ProcessLimits(memory_bytes=256 * MiB, wall_timeout_s=20))
    assert "reserved" in r.stdout, r.stderr[-300:]          # reserving address space, as Chromium does, stays possible


@pytest.mark.linux
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="POSIX supervisor")
def test_linux_tree_cap_is_enforced_below_the_per_process_cap():
    code = "import time; b=bytearray(b'x')*(200*1024*1024); time.sleep(20)"
    r = default_limiter().run([PY, "-c", code], ProcessLimits(memory_bytes=1024 * MiB, job_memory_bytes=100 * MiB, wall_timeout_s=10))
    assert r.killed_by == "memory" and r.limits_applied["job_memory_bytes"] == 100 * MiB
    r = default_limiter().run([PY, "-c", "print('ok')"], ProcessLimits(memory_bytes=100 * MiB, job_memory_bytes=1024 * MiB, wall_timeout_s=10))
    assert r.exit_code == 0 and r.limits_applied["job_memory_bytes"] == 100 * MiB       # never above memory_bytes


# ------------------------------------------------------- Windows (real)
@windows_only
def test_memory_cap_stops_256mb_child_at_128mb(ram_floor):
    r = default_limiter().run([PY, "-c", ALLOC_CHILD], ProcessLimits(memory_bytes=128 * MiB, wall_timeout_s=20))
    _report("memory 128MiB cap", r)
    assert "completed" not in r.stdout
    assert "memoryerror" in r.stdout
    assert r.exit_code == 3
    assert r.killed_by == "memory"
    assert r.peak_memory_bytes is not None and r.peak_memory_bytes <= 128 * MiB
    assert r.limits_applied["memory_bytes"] == 128 * MiB


@windows_only
def test_memory_cap_child_crash_without_handler(ram_floor):
    code = "b=[bytearray(16*1024*1024) for _ in range(16)]; print('completed')"
    r = default_limiter().run([PY, "-c", code], ProcessLimits(memory_bytes=96 * MiB, wall_timeout_s=20))
    _report("memory 96MiB cap, unhandled", r)
    assert r.killed_by == "memory" and r.exit_code != 0 and "MemoryError" in r.stderr


TREE_ALLOC_PARENT = (
    "import subprocess, sys\n"
    "g = subprocess.Popen([sys.executable, '-c', "
    "\"import sys,time\\nb=[bytearray(16*1024*1024) for _ in range(6)]\\n"
    "[x.__setitem__(slice(None,None,4096), b'\\\\x01'*len(range(0,len(x),4096))) for x in b]\\n"
    "print('g-held', flush=True)\\ntime.sleep(20)\"], stdout=subprocess.PIPE, text=True)\n"
    "assert g.stdout.readline().strip() == 'g-held'\n"
    "chunks = []\n"
    "try:\n"
    "    for i in range(6):\n"
    "        b = bytearray(16*1024*1024); b[::4096] = b'\\x01'*len(range(0, len(b), 4096)); chunks.append(b)\n"
    "    print('parent-completed', flush=True)\n"
    "except MemoryError:\n"
    "    print('parent-memoryerror', len(chunks)*16, flush=True)\n"
    "g.kill()\n"
)


@windows_only
def test_job_wide_memory_cap_limits_the_whole_tree(ram_floor):
    """Regression (A4 defect 1): job_memory_bytes must cap the tree, not each process.

    Each process stays under the 128 MiB per-process cap (96 MiB + interpreter), but together
    they exceed the 160 MiB job-wide cap, so the second allocator must fail.
    """
    limits = ProcessLimits(memory_bytes=128 * MiB, job_memory_bytes=160 * MiB, wall_timeout_s=30)
    r = default_limiter().run([PY, "-c", TREE_ALLOC_PARENT], limits)
    _report("job-wide 160MiB cap, two processes", r)
    assert r.limits_applied.get("job_memory_bytes") == 160 * MiB
    assert "parent-completed" not in r.stdout, r.stdout + r.stderr
    assert "parent-memoryerror" in r.stdout, r.stdout + r.stderr
    # control: without the job-wide cap the same tree completes
    ok = default_limiter().run([PY, "-c", TREE_ALLOC_PARENT],
                               ProcessLimits(memory_bytes=128 * MiB, wall_timeout_s=30))
    assert "parent-completed" in ok.stdout, ok.stdout + ok.stderr


@windows_only
def test_cpu_time_cap_stops_spinner_near_1s(ram_floor):
    over = []
    for _ in range(3):
        r = default_limiter().run([PY, "-c", SPIN_CHILD], ProcessLimits(cpu_time_s=1.0, wall_timeout_s=15))
        _report("cpu 1.0 s cap", r)
        assert r.killed_by == "cpu_time"
        assert "done" not in r.stdout
        assert 1.0 <= r.cpu_s <= 1.25
        over.append(r.cpu_s - 1.0)
    print("[limits] cpu overshoot_s per trial:", over)


@windows_only
def test_cpu_time_is_job_wide_across_processes(ram_floor):
    """Two spinning processes share one CPU budget (job accounting, not per-process)."""
    code = ("import subprocess,sys,time\n"
            "g=subprocess.Popen([sys.executable,'-c','import time\\nend=time.perf_counter()+3\\nwhile time.perf_counter()<end: pass'])\n"
            "end=time.perf_counter()+3\nwhile time.perf_counter()<end: pass\nprint('done')\n")
    r = default_limiter().run([PY, "-c", code], ProcessLimits(cpu_time_s=1.0, wall_timeout_s=15))
    _report("cpu 1.0 s cap, two processes", r)
    assert r.killed_by == "cpu_time" and r.wall_s < 1.5 and r.cpu_s <= 1.3


@windows_only
def test_wall_timeout_kills_sleeper(ram_floor):
    r = default_limiter().run([PY, "-c", SLEEP_CHILD], ProcessLimits(wall_timeout_s=1.0))
    _report("wall 1.0 s", r)
    assert r.killed_by == "wall_timeout"
    assert 1.0 <= r.wall_s < 1.5
    assert "sleeping" in r.stdout and "woke" not in r.stdout
    assert r.exit_code == limmod.KILL_EXIT_CODE


@windows_only
def test_cancel_callback(ram_floor):
    t0 = time.monotonic()
    r = default_limiter().run([PY, "-c", SLEEP_CHILD], ProcessLimits(wall_timeout_s=20),
                              cancel=lambda: time.monotonic() - t0 > 0.5)
    _report("cancel after 0.5 s", r)
    assert r.killed_by == "cancel" and r.wall_s < 2.0


@windows_only
def test_kill_method_and_context_manager(ram_floor):
    with spawn_limited([PY, "-c", SLEEP_CHILD], ProcessLimits(wall_timeout_s=20)) as lp:
        lq = LineQueue(lp.popen.stdout)
        assert lq.get(15) == "sleeping"
        assert lp.poll() is None
        lp.kill()
        lp.kill("wall_timeout")  # first reason wins
        assert lp.wait(10) == limmod.KILL_EXIT_CODE
        assert lp.result().killed_by == "cancel"
        st = lp.stats()
        assert st["alive"] is False and st["killed_by"] == "cancel"
    assert not _winapi.process_alive(lp.pid)


@windows_only
def test_grandchild_inherits_job_and_dies_with_tree(ram_floor):
    lp = spawn_limited([PY, "-c", GRANDCHILD_PARENT], ProcessLimits(wall_timeout_s=30))
    try:
        lq = LineQueue(lp.popen.stdout)
        line = lq.get(20)
        assert line and line.isdigit(), line
        gpid = int(line)
        assert lp.contains(gpid)
        assert _winapi.is_process_in_job(gpid, lp._backend.job.handle)
        assert set(lp.pids()) >= {lp.pid, gpid}
        assert _winapi.process_alive(gpid)
        lp.kill("cancel")
        lp.wait(10)
    finally:
        lp.close()
    deadline = time.monotonic() + 5
    while _winapi.process_alive(gpid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _winapi.process_alive(gpid), "grandchild survived the tree kill"


@windows_only
def test_stragglers_killed_when_main_child_exits(ram_floor):
    code = ("import subprocess,sys\n"
            "g=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'], stdout=subprocess.DEVNULL)\n"
            "print(g.pid, flush=True)\n")
    r_lp = spawn_limited([PY, "-c", code], ProcessLimits(wall_timeout_s=20))
    with r_lp as lp:
        gpid = int(LineQueue(lp.popen.stdout).get(20))
        assert lp.wait(15) == 0
        assert lp.result().killed_by is None
    deadline = time.monotonic() + 5
    while _winapi.process_alive(gpid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _winapi.process_alive(gpid)


@windows_only
def test_suspended_start_child_cannot_run_before_assignment(ram_floor, tmp_path):
    """The child is in the job, with zero CPU time and no side effects, until we resume it."""
    marker = tmp_path / "ran.txt"
    code = "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('x'); print('ran', flush=True)"
    seen = {}

    def before_resume(popen, job):
        time.sleep(0.4)  # a running child would have written the marker by now
        seen["marker_before"] = marker.exists()
        seen["in_job"] = _winapi.is_process_in_job(("handle", popen._handle), job.handle)
        t = _winapi.process_times(popen._handle)
        seen["cpu_before"] = t["user_s"] + t["kernel_s"]
        seen["job_cpu_before"] = job.accounting()["cpu_s"]

    lp = limmod.spawn_limited([PY, "-c", code, str(marker)], ProcessLimits(wall_timeout_s=20),
                              _before_resume=before_resume)
    with lp:
        assert lp.wait(20) == 0
    assert seen == {"marker_before": False, "in_job": True, "cpu_before": 0.0, "job_cpu_before": 0.0}
    assert marker.read_text() == "x"


@windows_only
def test_active_process_limit_blocks_grandchild(ram_floor):
    code = ("import subprocess,sys\n"
            "try:\n"
            "    subprocess.Popen([sys.executable,'-c','pass']).wait(10); print('spawned')\n"
            "except OSError as e:\n"
            "    print('spawn-failed', e.winerror)\n")
    r = default_limiter().run([PY, "-c", code], ProcessLimits(max_processes=1, wall_timeout_s=20))
    assert "spawn-failed" in r.stdout, r.stdout + r.stderr
    assert r.limits_applied["max_processes"] == 1


@windows_only
def test_cpu_rate_hard_cap(ram_floor):
    code = "import time\nend=time.perf_counter()+1.5\nwhile time.perf_counter()<end: pass\n"
    r = default_limiter().run([PY, "-c", code], ProcessLimits(cpu_rate_cores=0.25, wall_timeout_s=15))
    _report("cpu_rate 0.25 cores over 1.5 s spin", r)
    assert r.limits_applied["cpu_rate_cores"] == 0.25
    assert r.cpu_s is not None and r.cpu_s / r.wall_s < 0.5


@windows_only
def test_run_output_no_deadlock(ram_floor):
    code = ("import sys\nd=sys.stdin.read()\nsys.stdout.write(d*4)\nsys.stderr.write('e'*500000)\n"
            "print('end', flush=True)\n")
    data = "0123456789" * 50000   # 500 kB in, 2 MB out, 500 kB err: far beyond pipe buffers
    r = default_limiter().run([PY, "-c", code], ProcessLimits(wall_timeout_s=30), stdin=data)
    assert isinstance(r, LimitedRunResult)
    assert r.exit_code == 0 and r.killed_by is None
    assert r.stdout.startswith(data) and r.stdout.rstrip().endswith("end")
    assert len(r.stdout) >= 4 * len(data) and len(r.stderr) == 500000


@windows_only
def test_run_env_cwd_and_exit_code(ram_floor, tmp_path):
    env = dict(os.environ, FORGE_TEST_VAR="hello")
    code = "import os,sys; print(os.environ.get('FORGE_TEST_VAR'), os.getcwd()); sys.exit(7)"
    r = default_limiter().run([PY, "-c", code], ProcessLimits(wall_timeout_s=20), cwd=str(tmp_path), env=env)
    assert r.exit_code == 7 and r.killed_by is None
    assert "hello" in r.stdout and os.path.basename(str(tmp_path)) in r.stdout


@windows_only
def test_missing_executable_raises_and_leaks_nothing():
    with pytest.raises(OSError):
        spawn_limited([os.path.join(os.getcwd(), "definitely-not-here.exe")], ProcessLimits())


@windows_only
def test_wait_timeout_raises(ram_floor):
    with spawn_limited([PY, "-c", SLEEP_CHILD], ProcessLimits(wall_timeout_s=20)) as lp:
        with pytest.raises(subprocess.TimeoutExpired):
            lp.wait(0.2)
    assert not _winapi.process_alive(lp.pid)


@pytest.mark.parametrize("cpu_s,wall_s,exceeded", [(3.0, 3.04, 0.987), (0.94, 3.4, None), (0.2, 0.2, None), (None, 3.0, None)])
def test_a_cpu_rate_cap_without_effect_is_reported(cpu_s, wall_s, exceeded):
    """Measured on a Dell Latitude 5490 (first row) and an Acer TravelMate (second): same cap of 0.25 cores, no error from Windows on either."""
    from types import SimpleNamespace
    run = limmod.LimitedProcess.__new__(limmod.LimitedProcess)
    run._backend = SimpleNamespace(applied={"cpu_rate_cores": 0.25}, kill_tree=lambda: None)
    run._cpu_s, run._started, run._ended, run._closed = cpu_s, 100.0, 100.0 + wall_s, True
    run._check_cpu_rate()
    assert run._backend.applied.get("cpu_rate_exceeded") == exceeded
