import json

import pytest

from forge.contracts import config as c
from forge.contracts import errors as e
from forge.contracts import types as t
from forge.contracts.registry import Registry


def _candidate():
    return t.Candidate(
        id="c1", task_id="t", prompt="p",
        sandbox=t.SandboxResult(ok=True, checks=[t.CheckResult("1", True)],
                                screenshot=t.ArtifactRef(id="a", kind="screenshot"),
                                resource_usage=t.LimitedRunResult(0, 1.0)),
        evaluation=t.EvalResult(0.5, True, components={"checks": 1.0}),
        stages=[t.StageRecord("x", status=t.StageStatus.FAILED)])


def test_pipeline_run_roundtrip_through_json():
    run = t.PipelineRun(id="r", task=t.GenerativeTask(id="t", prompt="p", visual=t.VisualExpectation()),
                        candidates=[_candidate()], best_id="c1")
    data = json.loads(json.dumps(run.to_dict()))
    back = t.PipelineRun.from_dict(data)
    assert back == run
    assert isinstance(back.candidates[0].sandbox.checks[0], t.CheckResult)
    assert back.candidates[0].stages[0].status is t.StageStatus.FAILED
    assert back.best.reward == 0.5


def test_job_record_roundtrip_and_terminal_states():
    j = t.JobRecord(id="j", spec=t.JobSpec(kind="k", depends_on=["a"]), state=t.JobState.RUNNING)
    assert t.JobRecord.from_dict(json.loads(json.dumps(j.to_dict()))) == j
    assert t.JobState.SUCCEEDED.terminal and not t.JobState.INTERRUPTED.terminal


def test_config_roundtrip_and_safe_defaults():
    cfg = c.ForgeConfig()
    assert c.ForgeConfig.from_dict(json.loads(json.dumps(cfg.to_dict()))) == cfg
    assert cfg.dashboard.host == "127.0.0.1"
    assert cfg.resources.budget.max_browser_instances == 1


def test_from_dict_ignores_unknown_keys():
    assert t.ModelInfo.from_dict({"name": "m", "provider": "p", "future_field": 1}).name == "m"


def test_bytes_are_rejected_by_serialisation():
    with pytest.raises(TypeError):
        t.ArtifactRef(id="a", kind="k", meta={"raw": b"x"}).to_dict()


def test_new_id_unique_and_prefixed():
    ids = {t.new_id("job-") for _ in range(1000)}
    assert len(ids) == 1000 and all(i.startswith("job-") for i in ids)


def test_errors_have_codes_and_dicts():
    err = e.AdmissionDenied("busy", retry_after_s=2.0, details={"free": 1})
    assert isinstance(err, e.ResourceError) and err.retryable
    assert err.to_dict()["code"] == "admission_denied"
    codes = [cls.code for cls in vars(e).values() if isinstance(cls, type) and issubclass(cls, e.ForgeError)]
    assert len(codes) == len(set(codes)), "error codes must be unique"


def test_registry_register_get_and_conflicts():
    r = Registry()
    r._entry_points_loaded = True
    f = lambda: 1  # noqa: E731
    r.register("provider", "x", f)
    r.register("provider", "x", f)  # idempotent for the same factory
    assert r.create("provider", "x") == 1
    with pytest.raises(e.PluginError):
        r.register("provider", "x", lambda: 2)
    with pytest.raises(e.PluginError):
        r.register("nonsense", "x", f)
    with pytest.raises(e.NotFound):
        r.get("provider", "missing")
    assert r.names("provider") == ["x"]
