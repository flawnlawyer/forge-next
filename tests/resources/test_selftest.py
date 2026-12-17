import json
import sys

from forge.resources import limits_selftest
from forge.resources import selftest as stmod


def test_selftest_quick_real():
    r = limits_selftest(quick=True)
    json.dumps(r)  # JSON-safe for `forge doctor --json`
    assert r["status"] in ("ok", "failed", "skipped", "error")
    assert r["duration_s"] < 10.0
    print("\n[selftest]", json.dumps(r["checks"], default=str))
    if r["status"] == "skipped":
        assert "2 GiB" in r["note"]
        return
    if sys.platform == "win32":
        assert r["ok"], r
        assert r["checks"]["memory"]["killed_by"] == "memory"
        assert r["checks"]["cpu_time"]["killed_by"] == "cpu_time"


def test_selftest_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("spawn broke")
    monkeypatch.setattr(stmod, "spawn_limited", boom)
    monkeypatch.setattr(stmod, "MIN_AVAILABLE", 0)
    r = limits_selftest()
    assert r["status"] == "error" and "spawn broke" in r["error"] and r["ok"] is False


def test_selftest_skips_below_ram_floor(monkeypatch):
    monkeypatch.setattr(stmod, "MIN_AVAILABLE", 1 << 62)
    r = limits_selftest()
    assert r["status"] == "skipped" and r["checks"] == {}
