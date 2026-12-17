import threading

import pytest

from forge.contracts.errors import ValidationError
from forge.contracts.protocols import AdmissionController
from forge.contracts.types import HardwareProfile, ResourceBudget, ResourceRequest, ResourceSnapshot
from forge.resources import Governor, classify_tier, derive_budget

GiB = 1024 ** 3
MiB = 1024 ** 2


def hw(mem_gib, logical, physical):
    h = HardwareProfile(mem_total=int(mem_gib * GiB), cpu_logical=logical, cpu_physical=physical)
    h.tier = classify_tier(h)
    return h


# -------------------------------------------------------------------- budget
def test_budget_this_class_of_laptop():
    b = derive_budget(hw(16, 12, 6))
    assert b.max_concurrency == 2
    assert b.min_free_memory_bytes == int(16 * GiB) // 10
    assert b.max_memory_bytes == int(16 * GiB * 0.6)
    assert b.max_cpu_cores == 5.0
    assert b.max_browser_instances == 1 and b.max_loaded_models == 1
    assert b.pause_on_battery is False


def test_budget_low_spec_4gb_2cores():
    b = derive_budget(hw(4, 2, 2))
    assert b.max_concurrency == 1
    assert b.max_cpu_cores == 1.0
    assert b.min_free_memory_bytes == GiB
    assert b.max_memory_bytes == min(int(4 * GiB * 0.6), 3 * GiB)
    assert b.max_browser_instances == 1


def test_budget_unknown_physical_and_ram():
    b = derive_budget(HardwareProfile(mem_total=0, cpu_logical=8, cpu_physical=None))
    assert b.max_memory_bytes is None
    assert b.min_free_memory_bytes == GiB
    assert b.max_cpu_cores == 3.0  # physical assumed logical//2 = 4
    assert b.max_concurrency == 1  # unknown RAM -> minimal tier


def test_budget_big_box_clamped():
    b = derive_budget(hw(64, 32, 16))
    assert b.max_concurrency == 4  # clamp(16//3=5, 1, 4)
    assert b.max_browser_instances == 2
    assert b.max_cpu_cores == 15.0


def test_budget_explicit_base_values_win():
    base = ResourceBudget(max_memory_bytes=None, max_cpu_cores=None, max_concurrency=3,
                          min_free_memory_bytes=512 * MiB)
    b = derive_budget(hw(4, 2, 2), base)
    assert b.max_concurrency == 3 and b.min_free_memory_bytes == 512 * MiB  # kept
    assert b.max_cpu_cores == 1.0 and b.max_memory_bytes is not None       # derived
    base2 = ResourceBudget(max_memory_bytes=123, max_cpu_cores=0.5)
    b2 = derive_budget(hw(16, 12, 6), base2)
    assert b2.max_memory_bytes == 123 and b2.max_cpu_cores == 0.5


def test_budget_explicit_field_list():
    base = ResourceBudget(max_concurrency=2, max_memory_bytes=1 * GiB)
    b = derive_budget(hw(4, 2, 2), base, explicit=["max_memory_bytes"])
    assert b.max_memory_bytes == GiB
    assert b.max_concurrency == 1  # not explicit -> derived for the low-spec box
    with pytest.raises(ValidationError):
        derive_budget(hw(4, 2, 2), base, explicit=["nope"])


# ------------------------------------------------------------------ governor
class FakeMonitor:
    def __init__(self, total=16 * GiB, available=10 * GiB, load=None, on_battery=False, physical=6):
        self.total, self.available, self.load, self.on_battery, self.physical = total, available, load, on_battery, physical
        self.fail = False

    def snapshot(self):
        if self.fail:
            raise OSError("monitor down")
        load = self.load if self.load is not None else (1 - self.available / self.total) * 100
        return ResourceSnapshot(mem_total=self.total, mem_available=self.available, mem_load_pct=load,
                                on_battery=self.on_battery)

    def hardware(self):
        return HardwareProfile(cpu_logical=self.physical * 2, cpu_physical=self.physical, mem_total=self.total)


def budget(**kw):
    base = dict(max_memory_bytes=8 * GiB, min_free_memory_bytes=1 * GiB, max_cpu_cores=5.0,
                max_concurrency=2, max_browser_instances=1, max_loaded_models=1)
    base.update(kw)
    return ResourceBudget(**base)


def req(mem_mib=256, cpu=1.0, tag="", exclusive=False):
    return ResourceRequest(memory_bytes=mem_mib * MiB, cpu_cores=cpu, tag=tag, exclusive=exclusive)


def test_governor_protocol_and_basic_admit_release():
    g = Governor(FakeMonitor(), budget())
    assert isinstance(g, AdmissionController)
    d = g.admit(req())
    assert d.admitted and d.ticket and not d.degraded
    assert g.outstanding()["count"] == 1
    g.release(d.ticket)
    g.release(d.ticket)       # idempotent
    g.release("unknown")      # ignored
    assert g.outstanding()["count"] == 0


def test_concurrency_denial():
    g = Governor(FakeMonitor(), budget(max_concurrency=2))
    a, b = g.admit(req()), g.admit(req())
    c = g.admit(req())
    assert a.admitted and b.admitted and not c.admitted
    assert "concurrency" in c.reason and c.retry_after_s
    g.release(a.ticket)
    assert g.admit(req()).admitted


def test_browser_and_model_tag_limits():
    g = Governor(FakeMonitor(), budget(max_concurrency=4))
    b1 = g.admit(req(tag="browser"))
    assert b1.admitted
    b2 = g.admit(req(tag="browser"))
    assert not b2.admitted and "browser" in b2.reason
    m1 = g.admit(req(tag="model"))
    m2 = g.admit(req(tag="model"))
    assert m1.admitted and not m2.admitted and "model" in m2.reason
    assert g.admit(req(tag="eval")).admitted
    assert g.outstanding()["tags"] == {"browser": 1, "model": 1, "eval": 1}


def test_cpu_budget_denial_and_oversize_alone():
    g = Governor(FakeMonitor(), budget(max_cpu_cores=2.0, max_concurrency=4))
    a = g.admit(req(cpu=1.5))
    assert a.admitted
    b = g.admit(req(cpu=1.0))
    assert not b.admitted and "cpu" in b.reason
    g.release(a.ticket)
    big = g.admit(req(cpu=8.0))  # alone: admitted, clamped
    assert big.admitted and big.degraded and big.adjustments["num_threads"] == g.recommended_threads()


def test_memory_denials():
    mon = FakeMonitor(available=3 * GiB)
    g = Governor(mon, budget(max_memory_bytes=8 * GiB, min_free_memory_bytes=1 * GiB, max_concurrency=4))
    # 3 GiB available - 0 reserved - 2.5 GiB < 1 GiB min free
    d = g.admit(req(mem_mib=2560))
    assert not d.admitted and "free memory" in d.reason
    a = g.admit(req(mem_mib=1024))
    assert a.admitted
    d2 = g.admit(req(mem_mib=1500))  # 3 - 1 - 1.46 < 1
    assert not d2.admitted
    # over max_memory on its own: not retryable
    mon.available = 14 * GiB
    d3 = g.admit(req(mem_mib=9 * 1024))
    assert not d3.admitted and d3.retry_after_s is None
    # reserved + request > max_memory
    g2 = Governor(FakeMonitor(available=14 * GiB), budget(max_memory_bytes=2 * GiB, max_concurrency=4))
    assert g2.admit(req(mem_mib=1536)).admitted
    d4 = g2.admit(req(mem_mib=1024))
    assert not d4.admitted and "memory budget" in d4.reason


def test_exclusive_runs_alone():
    g = Governor(FakeMonitor(), budget(max_concurrency=4))
    a = g.admit(req())
    x = g.admit(req(exclusive=True))
    assert not x.admitted and "exclusive" in x.reason
    g.release(a.ticket)
    x = g.admit(req(exclusive=True))
    assert x.admitted
    y = g.admit(req())
    assert not y.admitted and "exclusive" in y.reason
    g.release(x.ticket)
    assert g.admit(req()).admitted


def test_pressure_levels_degrade_and_deny():
    mon = FakeMonitor(total=16 * GiB, available=10 * GiB)
    g = Governor(mon, budget(min_free_memory_bytes=1 * GiB, max_memory_bytes=None))
    assert g.pressure() == "normal"
    mon.available = int(1.5 * GiB)     # < 2 x min_free
    assert g.pressure() == "elevated"
    threads = g.recommended_threads()
    d = g.admit(req(mem_mib=128))
    assert d.admitted and d.degraded
    assert "num_threads" not in d.adjustments and d.adjustments["max_parallel"] == 1
    assert g.recommended_threads() == threads   # stable under pressure
    d2 = g.admit(req(mem_mib=128))                # deferred while another job runs
    assert not d2.admitted and "elevated" in d2.reason and d2.retry_after_s
    g.release(d.ticket)
    mon.available = int(0.5 * GiB)     # < min_free
    assert g.pressure() == "critical"
    d = g.admit(req(mem_mib=1))
    assert not d.admitted and d.retry_after_s and "critical" in d.reason
    mon.available, mon.load = 8 * GiB, 96.0
    assert g.pressure() == "critical"
    mon.load = 90.0
    assert g.pressure() == "elevated"


def test_pause_on_battery():
    mon = FakeMonitor(on_battery=True)
    assert Governor(mon, budget()).admit(req()).admitted
    g = Governor(mon, budget(pause_on_battery=True))
    d = g.admit(req())
    assert not d.admitted and "battery" in d.reason and d.retry_after_s == 30.0
    mon.on_battery = False
    assert g.admit(req()).admitted


def test_recommended_threads():
    assert Governor(FakeMonitor(physical=6), budget(max_cpu_cores=None)).recommended_threads() == 5
    assert Governor(FakeMonitor(physical=6), budget(max_cpu_cores=3.0)).recommended_threads() == 3
    assert Governor(FakeMonitor(physical=1), budget()).recommended_threads() == 1
    assert Governor(FakeMonitor(physical=6), budget(), reserved_cores=2).recommended_threads() == 4


def test_monitor_failure_still_uses_reservations():
    mon = FakeMonitor()
    mon.fail = True
    g = Governor(mon, budget(max_concurrency=1))
    assert g.pressure() == "normal"
    a = g.admit(req())
    assert a.admitted
    assert not g.admit(req()).admitted


def test_invalid_request():
    g = Governor(FakeMonitor(), budget())
    with pytest.raises(ValidationError):
        g.admit(ResourceRequest(memory_bytes=-1))


def test_thread_safety_concurrent_admits():
    g = Governor(FakeMonitor(available=100 * GiB, total=128 * GiB),
                 budget(max_concurrency=3, max_memory_bytes=None, max_cpu_cores=None, max_browser_instances=1))
    lock = threading.Lock()
    state = {"now": 0, "max": 0, "browser_now": 0, "browser_max": 0, "admitted": 0}
    start = threading.Barrier(16)

    def worker(i):
        start.wait(5)
        for k in range(200):
            tag = "browser" if (i + k) % 4 == 0 else ""
            d = g.admit(req(mem_mib=1, cpu=0.1, tag=tag))
            if not d.admitted:
                continue
            with lock:
                state["now"] += 1
                state["admitted"] += 1
                state["max"] = max(state["max"], state["now"])
                if tag:
                    state["browser_now"] += 1
                    state["browser_max"] = max(state["browser_max"], state["browser_now"])
            with lock:
                state["now"] -= 1
                if tag:
                    state["browser_now"] -= 1
            g.release(d.ticket)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not any(t.is_alive() for t in ts)
    assert state["admitted"] > 0
    assert state["max"] <= 3 and state["browser_max"] <= 1
    assert g.outstanding()["count"] == 0
    assert g.stats["admitted"] == g.stats["released"] == state["admitted"]


def test_recommended_threads_independent_of_load():
    mon = FakeMonitor(physical=6)
    g = Governor(mon, budget(max_cpu_cores=None))
    values = set()
    for avail, load in ((12 * GiB, 20.0), (int(1.5 * GiB), 90.0), (int(0.5 * GiB), 97.0)):
        mon.available, mon.load = avail, load
        values.add(g.recommended_threads())
    assert values == {5}
