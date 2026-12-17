"""Contract edge cases (A7 QA review of src/forge/contracts). See docs/reviews/contracts-review.md.

Tests marked ``known_bug`` reproduce real defects found in contract v1. They are strict xfails so
main stays green while the defect exists and the suite turns red the moment a fix lands without
the marker being removed (XPASS(strict) = FAIL). Set ``FORGE_QA_STRICT_CONTRACTS=1`` to run them
as plain failing tests.
"""
from __future__ import annotations

import importlib.metadata
import json
import os
import threading

import pytest

from forge.contracts import config as C
from forge.contracts import errors as E
from forge.contracts import types as T
from forge.contracts.registry import Registry


def known_bug(ref: str, reason: str):
    if os.environ.get("FORGE_QA_STRICT_CONTRACTS") == "1":
        return lambda f: f
    return pytest.mark.xfail(strict=True, reason="%s: %s" % (ref, reason))


# ------------------------------------------------------------- properties that hold
def test_every_contract_type_roundtrips_defaults_through_json():
    required = {"JobSpec": {"kind": "k"}, "JobRecord": {"id": "j", "spec": T.JobSpec(kind="k")},
                "ModelInfo": {"name": "m", "provider": "p"},
                "GenerationRequest": {"model": "m", "prompt": "p"},
                "GenerationResult": {"text": "t", "model": "m", "provider": "p"},
                "ArtifactRef": {"id": "a", "kind": "k"}, "SandboxRequest": {"code": "1"},
                "CheckResult": {"expression": "1", "passed": True}, "SandboxResult": {"ok": True},
                "GenerativeTask": {"id": "t", "prompt": "p"}, "EvalResult": {"score": 0.5, "passed": True},
                "StageRecord": {"name": "s"}, "Candidate": {"id": "c", "task_id": "t", "prompt": "p"},
                "PipelineRun": {"id": "r", "task": T.GenerativeTask(id="t", prompt="p")},
                "ExperimentRecord": {"id": "e", "name": "n"}, "TrialRecord": {"experiment_id": "e", "task_id": "t"},
                "AdmissionDecision": {"admitted": True}, "LimitedRunResult": {"exit_code": 0, "wall_s": 1.0},
                "Event": {"kind": "k"}}
    import dataclasses
    for name in T.__all__:
        cls = getattr(T, name)
        if not (isinstance(cls, type) and dataclasses.is_dataclass(cls)):
            continue
        obj = cls(**required.get(name, {}))
        back = cls.from_dict(json.loads(json.dumps(obj.to_dict(), allow_nan=False)))
        assert back == obj, name


def test_error_codes_unique_and_json_safe():
    seen = {}
    for name, cls in vars(E).items():
        if isinstance(cls, type) and issubclass(cls, E.ForgeError):
            assert cls.code not in seen, (name, seen.get(cls.code))
            seen[cls.code] = name
            json.dumps(cls("m", details={"k": 1}).to_dict(), allow_nan=False)


def test_job_state_value_comparisons():
    assert T.JobState("running") is T.JobState.RUNNING
    assert json.dumps(T.JobState.RUNNING) == '"running"'
    assert {s for s in T.JobState if s.terminal} == {T.JobState.SUCCEEDED, T.JobState.FAILED, T.JobState.CANCELLED}


def test_dashboard_default_is_loopback_and_sandbox_limits_set():
    cfg = C.ForgeConfig()
    assert cfg.dashboard.host == "127.0.0.1"
    wl = cfg.sandbox.worker_limits
    assert wl.memory_bytes and wl.cpu_time_s and wl.wall_timeout_s and wl.kill_on_close


def test_new_id_monotonic_prefix_ordering_within_process():
    a = T.new_id("job-")
    import time
    time.sleep(0.002)
    b = T.new_id("job-")
    assert a[:15] <= b[:15]


def test_default_mutables_not_shared():
    a, b = T.GenerativeTask(id="a", prompt="p"), T.GenerativeTask(id="b", prompt="p")
    a.checks.append("x")
    assert b.checks == []
    c1, c2 = C.ForgeConfig(), C.ForgeConfig()
    c1.sandbox.worker_limits.memory_bytes = 1
    assert c2.sandbox.worker_limits.memory_bytes != 1


# ------------------------------------------------------------------ real defects
@known_bug("CR-01", "enum dict keys serialise as 'JobState.RUNNING' (str() of a str-mixin Enum)")
def test_enum_dict_keys_serialise_to_values():
    out = T._to_jsonable({T.JobState.RUNNING: 1})
    assert out == {"running": 1}


@known_bug("CR-02", "from_dict on malformed input raises TypeError/ValueError, not a ForgeError")
def test_from_dict_missing_required_field_raises_validation_error():
    with pytest.raises(E.ValidationError):
        T.JobSpec.from_dict({})


@known_bug("CR-02", "from_dict with an invalid enum value raises ValueError, not a ForgeError")
def test_from_dict_bad_enum_raises_validation_error():
    with pytest.raises(E.ValidationError):
        T.JobRecord.from_dict({"id": "j", "spec": {"kind": "k"}, "state": "bogus"})


@known_bug("CR-03", "a str where List[str] is expected is split into characters")
def test_from_dict_string_for_list_is_not_split_into_chars():
    task = T.GenerativeTask.from_dict({"id": "t", "prompt": "p", "checks": "window.ok === true"})
    assert task.checks != list("window.ok === true"), "each character became a check expression"


@known_bug("CR-03", "a str where List[str] is expected is split into characters (config.plugins)")
def test_config_plugins_string_not_split():
    try:
        cfg = C.ForgeConfig.from_dict({"plugins": "mypkg"})
    except E.ForgeError:
        return
    assert cfg.plugins == ["mypkg"], cfg.plugins


@known_bug("CR-04", "scalar types are not validated: 'false' is accepted for a bool and stays truthy")
def test_from_dict_rejects_or_coerces_wrong_scalar_types():
    try:
        cfg = C.ForgeConfig.from_dict({"runtime": {"recover_on_start": "false"}})
    except E.ForgeError:
        return
    assert cfg.runtime.recover_on_start is False


@known_bug("CR-04", "scalar types are not validated: width='huge' accepted")
def test_from_dict_rejects_non_numeric_dimensions():
    with pytest.raises(E.ForgeError):
        T.GenerativeTask.from_dict({"id": "t", "prompt": "p", "width": "huge"})


@known_bug("CR-04", "None accepted for a required non-Optional nested dataclass")
def test_from_dict_rejects_none_for_required_spec():
    with pytest.raises(E.ForgeError):
        T.JobRecord.from_dict({"id": "j", "spec": None})


@known_bug("CR-05", "to_dict emits NaN/Infinity, which is not valid JSON for the dashboard/JS")
def test_to_dict_is_strict_json():
    json.dumps(T.EvalResult(score=float("nan"), passed=False).to_dict(), allow_nan=False)


@known_bug("CR-06", "Registry entry-point loading race: a concurrent get() sees NotFound while "
                    "another thread is still loading plugins")
def test_registry_get_waits_for_concurrent_entry_point_loading(monkeypatch):
    started, release = threading.Event(), threading.Event()

    class SlowEP:
        name = "slow"

        def load(self):
            def register(reg):
                started.set()
                release.wait(5)
                reg.register("provider", "slowplug", lambda: "ok")
            return register

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group=None, **k: [SlowEP()])
    r = Registry()
    th = threading.Thread(target=r.load_entry_points, daemon=True)
    th.start()
    assert started.wait(5)
    outcome = {}

    def getter():
        try:
            outcome["v"] = r.create("provider", "slowplug")
        except Exception as exc:  # noqa: BLE001
            outcome["e"] = exc

    g = threading.Thread(target=getter, daemon=True)
    g.start()
    g.join(0.5)
    release.set()
    th.join(5)
    g.join(5)
    assert outcome.get("v") == "ok", outcome


@known_bug("CR-07", "entry-point load errors are discarded by Registry.get and unrecoverable later")
def test_registry_entry_point_errors_are_observable(monkeypatch):
    class BadEP:
        name = "bad"

        def load(self):
            raise ImportError("boom")

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group=None, **k: [BadEP()])
    r = Registry()
    with pytest.raises(E.NotFound):
        r.get("provider", "anything")
    errs = getattr(r, "errors", None) or getattr(r, "entry_point_errors", None) or r.load_entry_points()
    assert errs and "bad" in str(errs)
