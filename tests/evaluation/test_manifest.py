"""The experiment manifest: what ran, with which effective settings, recorded before it ran."""
import glob
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.contracts.config import ForgeConfig, SandboxConfig
from forge.contracts.errors import ModelTimeout, ValidationError
from forge.contracts.types import (Candidate, ExperimentRecord, HardwareProfile, ModelInfo, ProcessLimits, SandboxResult,
                                   StageStatus, TrialRecord)
from forge.evaluation import (CompositeEvaluator, DefaultEvaluator, GatedReward, WeightedReward, _manifest, compare_experiments,
                              render_markdown, run_suite, trial_seed)
from forge.evaluation.tasks import parse_suite
from forge.models import OllamaProvider, ScriptedProvider
from forge.models.ollama import _model_file_parameters
from forge.optimize import BestOfN, IterativeRefinement, PromptBandit, SingleShot
from forge.pipeline import GenerationPipeline
from forge.sandbox import FakeSandbox, PlaywrightSandbox
from forge.sandbox._playwright import LINUX_MIN_PROCESS_MEMORY

from eval_fakes import FakeGenerator, FakeOptimizer, MemArtifacts, MemStore

ROOT = Path(__file__).resolve().parents[2]
HW = HardwareProfile(os="Windows", cpu_model="Test CPU", cpu_physical=2, cpu_logical=2, mem_total=2**30, machine="AMD64",
                     tier="standard")
CODE = "```javascript\nctx.fillRect(0,0,1,1)\n```"
INFO = ModelInfo(name="m", provider="p", digest="d1", quantization="Q4", parameter_size="1B", family="f",
                 context_length=100, details={"parameters": {"top_k": 7, "stop": ["<end>"]}})


def suite(ids="ab", **task):
    return parse_suite({"format": 1, "name": "s", "version": "1.0.0", "description": "t", "references": {},
                        "tasks": [dict({"id": i, "prompt": "draw " + i, "checks": ["1"], "category": "c"}, **task)
                                  for i in ids]})


def pipeline(provider=None, sandbox=None, evaluator=None, reward=None, **models):
    config = ForgeConfig()
    extra = models.pop("extra", {})
    code_bytes = models.pop("max_code_bytes", None)
    for k, v in models.items():
        assert hasattr(config.models, k)
        setattr(config.models, k, v)
    config.extra = extra
    if code_bytes:
        config.sandbox.max_code_bytes = code_bytes
    artifacts = MemArtifacts()
    return GenerationPipeline(provider=provider or ScriptedProvider([CODE]), sandbox=sandbox or FakeSandbox(artifacts=artifacts),
                              evaluator=evaluator or DefaultEvaluator(artifacts=artifacts), reward=reward or WeightedReward(),
                              config=config)


def run(generator=None, s=None, *, store=None, **kw):
    kw.setdefault("model_info", INFO)
    return run_suite(generator or pipeline(), s or suite(), hardware=HW, store=store, **kw)


def manifest(*a, **kw):
    return run(*a, **kw).config["manifest"]


def at(value, path):
    for key in path.split("."):
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


# ------------------------------------------------------------------ every setting is visible
def _provider(**kw):
    """An Ollama provider's settings with a scripted reply, so no server is needed."""
    class Quiet(OllamaProvider):
        effective_config = OllamaProvider.effective_config

        def generate(self, request, on_token=None):
            return ScriptedProvider([CODE]).generate(request)

        def health(self):
            return {"ok": True, "version": "1"}
    return Quiet(**kw)


def _info(**kw):
    return ModelInfo.from_dict(dict(INFO.to_dict(), **kw))


CHANGES = {
    # name: (base kwargs, changed kwargs, path under "effective", value there after the change)
    "strategy": (dict(optimizer=SingleShot()), dict(optimizer=BestOfN()), "optimizer.name", "best_of_n"),
    "budget": (dict(optimizer=BestOfN(), budget=2), dict(optimizer=BestOfN(), budget=3), "optimizer.max_candidates", 3),
    "best_of_n threshold": (dict(optimizer=BestOfN()), dict(optimizer=BestOfN(threshold=0.5)), "optimizer.threshold", 0.5),
    "best_of_n temperatures": (dict(optimizer=BestOfN()), dict(optimizer=BestOfN(temperatures=(1.5,))),
                               "sampling.temperatures", [1.5]),
    "refine rounds": (dict(optimizer=IterativeRefinement(), budget=4), dict(optimizer=IterativeRefinement(1), budget=4),
                      "optimizer.max_candidates", 2),
    "refine patience": (dict(optimizer=IterativeRefinement()), dict(optimizer=IterativeRefinement(patience=3)),
                        "optimizer.patience", 3),
    "refine threshold": (dict(optimizer=IterativeRefinement()), dict(optimizer=IterativeRefinement(threshold=0.4)),
                         "optimizer.threshold", 0.4),
    "refine temperature": (dict(optimizer=IterativeRefinement()), dict(optimizer=IterativeRefinement(temperature=0.9)),
                           "sampling.temperatures", [0.9]),
    "refine feedback": (dict(optimizer=IterativeRefinement()), dict(optimizer=IterativeRefinement(feedback_chars=9)),
                        "optimizer.feedback_chars", 9),
    "bandit algorithm": (dict(optimizer=PromptBandit()), dict(optimizer=PromptBandit(algorithm="thompson")),
                         "optimizer.algorithm", "thompson"),
    "bandit seed": (dict(optimizer=PromptBandit()), dict(optimizer=PromptBandit(seed=9)), "optimizer.arm_choice_seed", 9),
    "bandit exploration": (dict(optimizer=PromptBandit()), dict(optimizer=PromptBandit(exploration=0.1)),
                           "optimizer.exploration", 0.1),
    "bandit threshold": (dict(optimizer=PromptBandit()), dict(optimizer=PromptBandit(threshold=0.3)), "optimizer.threshold", 0.3),
    "bandit temperature": (dict(optimizer=PromptBandit()), dict(optimizer=PromptBandit(temperature=0.7)),
                           "sampling.temperatures", [0.7]),
    "bandit variants": (dict(optimizer=PromptBandit()), dict(optimizer=PromptBandit(["concise", "default"])),
                        "optimizer.initial_state.variants", ["concise", "default"]),
    "temperature": ({}, dict(generator=lambda: pipeline(temperature=0.6)), "sampling.temperatures", [0.6]),
    "max tokens": ({}, dict(generator=lambda: pipeline(max_tokens=99)), "sampling.max_tokens", 99),
    "threads": ({}, dict(generator=lambda: pipeline(num_threads=3)), "sampling.num_threads", 3),
    "request timeout": ({}, dict(generator=lambda: pipeline(request_timeout_s=9.0)), "sampling.timeout_s", 9.0),
    "keep alive": ({}, dict(generator=lambda: pipeline(keep_alive_s=9.0)), "sampling.keep_alive_s", 9.0),
    "code limit": ({}, dict(generator=lambda: pipeline(max_code_bytes=999)), "generator.max_code_bytes", 999),
    "admission wait": ({}, dict(generator=lambda: pipeline(extra={"admission_wait_s": 1})), "generator.admission_wait_s", 1.0),
    "endpoint": (dict(generator=lambda: pipeline(_provider())),
                 dict(generator=lambda: pipeline(_provider(base_url="http://127.0.0.1:9"))), "provider.endpoint", "http://127.0.0.1:9"),
    "provider timeout": (dict(generator=lambda: pipeline(_provider())), dict(generator=lambda: pipeline(_provider(timeout_s=7))),
                         "provider.timeout_s", 7.0),
    "scripted latency": ({}, dict(generator=lambda: pipeline(ScriptedProvider([CODE], latency_s=0.001))), "provider.latency_s", 0.001),
    "model digest": ({}, dict(model_info=_info(digest="d2")), "model.digest", "d2"),
    "model name": ({}, dict(model_info=_info(name="n2")), "model.name", "n2"),
    "quantization": ({}, dict(model_info=_info(quantization="Q8")), "model.quantization", "Q8"),
    "reward weights": ({}, dict(generator=lambda: pipeline(reward=WeightedReward({"checks": 3, "visual": 1}))),
                       "reward.weights", {"checks": 0.75, "visual": 0.25}),
    "reward gate": (dict(generator=lambda: pipeline(reward=GatedReward())),
                    dict(generator=lambda: pipeline(reward=GatedReward("checks"))), "reward.gate", "checks"),
    "reward inside gate": (dict(generator=lambda: pipeline(reward=GatedReward())),
                           dict(generator=lambda: pipeline(reward=GatedReward(inner=WeightedReward({"checks": 1})))),
                           "reward.inner.weights", {"checks": 1.0}),
    "evaluator reward": ({}, dict(generator=lambda: pipeline(evaluator=DefaultEvaluator(reward=GatedReward()))),
                         "evaluator.reward.name", "gated"),
    "evaluator members": (dict(generator=lambda: pipeline(evaluator=CompositeEvaluator([DefaultEvaluator()]))),
                          dict(generator=lambda: pipeline(evaluator=CompositeEvaluator([(DefaultEvaluator(), 2.0)]))),
                          "evaluator.members.0.weight", 2.0),
    "sandbox": ({}, dict(generator=lambda: pipeline(sandbox=FakeSandbox(behaviour=lambda r: SandboxResult(ok=True)))),
                "sandbox.behaviour", {"unknown": "a custom Python callable"}),
    "repetitions": ({}, dict(repetitions=2), "execution.repetitions", [0, 1]),
    "task order": ({}, dict(s=suite("ba")), "tasks.0.id", "b"),
    "task set": ({}, dict(s=suite("abc")), "tasks.2.id", "c"),
    "task timeout": ({}, dict(s=suite(timeout_s=3.0)), "tasks.0.requested_timeout_s", 3.0),
    "task size": ({}, dict(s=suite(width=64)), "tasks.0.width", 64),
    "task weight": ({}, dict(s=suite(weight=2.0)), "tasks.1.weight", 2.0),
    "task reward weights": ({}, dict(s=suite(reward_weights={"checks": 0.0, "executed": 0.0, "safety": 0.0})),
                            "tasks.0.reward_weights.visual", 1.0),
}


def resolve(kw):
    return {k: v() if k == "generator" else v for k, v in kw.items()}


@pytest.mark.parametrize("case", sorted(CHANGES))
def test_changing_a_setting_changes_the_manifest(case):
    base, changed, path, value = CHANGES[case]
    if "budget" not in base:
        base = dict(base, budget=2)
    before, same, after = manifest(**resolve(base)), manifest(**resolve(base)), manifest(**resolve(dict(base, **changed)))
    assert _manifest.canonical(before) == _manifest.canonical(same)
    assert before["config_fingerprint"] != after["config_fingerprint"]
    assert at(after["effective"], path) == value
    assert before["environment_fingerprint"] == after["environment_fingerprint"] or case in (
        "strategy", "endpoint", "reward gate", "sandbox", "evaluator members")


@pytest.mark.parametrize("change,path,value", [
    (dict(browser_channel="msedge"), "browser.channel", "msedge"), (dict(headless=False), "headless", False),
    (dict(timeout_s=5.0), "timeout_s", 5.0),
    (dict(reuse_browser=False), "reuse_browser", False), (dict(max_code_bytes=5), "max_code_bytes", 5),
    (dict(worker_limits=ProcessLimits(wall_timeout_s=90.0)), "worker_limits.wall_timeout_s", 90.0),
    (dict(worker_limits=ProcessLimits(memory_bytes=1, cpu_time_s=2.0)), "worker_limits.job_memory_bytes", 1),
    # what the worker really gets: on Linux the cap per process has a floor (docs/modules/sandbox.md), the cap of the tree has none
    (dict(worker_limits=ProcessLimits(memory_bytes=1, cpu_time_s=2.0)), "worker_limits.memory_bytes",
     LINUX_MIN_PROCESS_MEMORY if sys.platform.startswith("linux") else 1)])
def test_browser_sandbox_settings_are_described_without_starting_a_browser(change, path, value):
    box = PlaywrightSandbox(SandboxConfig(**change), artifacts=None)
    got = _manifest.describe(box)
    assert at(got, path) == value and got != _manifest.describe(PlaywrightSandbox(SandboxConfig(), artifacts=None))
    assert box.starts == 0
    # recorded limit = limit handed to the supervisor = configured limit
    configured = box.config.worker_limits
    assert got["worker_limits"]["wall_timeout_s"] == box._worker_limits(configured).wall_timeout_s == configured.wall_timeout_s


def test_deadlines_are_recorded_and_tasks_that_cannot_fit_are_refused():
    class Box(FakeSandbox):
        def effective_config(self):
            return PlaywrightSandbox(SandboxConfig(timeout_s=48.0), artifacts=None).effective_config()
    st, p = MemStore(), pipeline(sandbox=Box(artifacts=MemArtifacts()))
    p.config.sandbox.timeout_s = 48.0
    m = manifest(p, suite(timeout_s=5.0))
    assert [t["killed_after_s"] for t in m["effective"]["tasks"]] == [7.0, 7.0]
    assert m["effective"]["sandbox"]["worker_limits"]["wall_timeout_s"] == 60.0
    n = len(p.provider.calls)
    with pytest.raises(ValidationError, match="wall_timeout_s allows: a, b"):
        run(p, suite(timeout_s=48.0), store=st)
    assert len(p.provider.calls) == n and st.experiments == {}


def test_requested_configured_and_effective_timeouts_are_recorded_apart():
    """The cap reaches the sandbox, whatever its class, and each value is in the manifest and in every row."""
    st, box = MemStore(), FakeSandbox(artifacts=MemArtifacts())
    p = pipeline(sandbox=box)
    p.config.sandbox.timeout_s = 4.0
    s = suite(timeout_s=30.0)
    s.tasks[1].timeout_s = 3.0
    exp = run(p, s, store=st)
    m = exp.config["manifest"]["effective"]
    assert m["sandbox_timeout_s"] == 4.0
    assert [(t["requested_timeout_s"], t["effective_timeout_s"]) for t in m["tasks"]] == [(30.0, 4.0), (3.0, 3.0)]
    assert [r.timeout_s for r in box.requests] == [4.0, 3.0]
    assert [t.metrics["sandbox_timeouts"] for t in st.trials] == [
        {"requested_s": 30.0, "configured_s": 4.0, "effective_s": 4.0}, {"requested_s": 3.0, "configured_s": 4.0, "effective_s": 3.0}]
    assert any("were capped: a." in x for x in exp.limitations)
    assert manifest(pipeline(), s)["config_fingerprint"] != exp.config["manifest"]["config_fingerprint"]


def test_built_in_tasks_keep_their_ten_seconds():
    from forge.evaluation import load_suite
    for name in ("smoke", "canvas-basic"):
        s = load_suite(name)
        exp = run(s=s)
        assert {(t["requested_timeout_s"], t["effective_timeout_s"]) for t in exp.config["manifest"]["effective"]["tasks"]} == {(10.0, 10.0)}
        assert not any("were capped" in x for x in exp.limitations)


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf"), True])
def test_invalid_task_timeout_is_refused_before_any_work(bad):
    s, p, st = suite(), pipeline(), MemStore()
    s.tasks[1].timeout_s = bad
    with pytest.raises(ValidationError, match="task 'b': timeout_s"):
        run(p, s, store=st)
    assert p.provider.calls == [] and st.experiments == {}


def test_no_strategy_setting_can_be_left_out():
    """Every constructor argument is in settings(); fresh() is built from the same dictionary."""
    for cls in (SingleShot, BestOfN, IterativeRefinement, PromptBandit):
        assert set(cls().settings()) == set(inspect.signature(cls).parameters) - {"cancel"}
        assert manifest(optimizer=cls())["requested"]["optimizer"].keys() == cls().settings().keys()


# ------------------------------------------------------------------ requested, effective, unknown
def test_omitted_settings_are_recorded_with_their_effective_values():
    m = manifest(optimizer=PromptBandit(), budget=2)
    assert m["requested"]["optimizer"]["temperature"] is None
    eff = m["effective"]
    assert eff["sampling"]["temperatures"] == [0.2] and eff["sampling"]["sources"]["temperatures"] == ["configuration"]
    assert eff["sampling"]["max_tokens"] == 1024 and eff["sampling"]["timeout_s"] == 300.0
    assert eff["optimizer"]["algorithm"] == "ucb1" and eff["optimizer"]["threshold"] == 0.99
    assert eff["reward"]["weights"] == {"checks": 0.45, "efficiency": 0.0, "executed": 0.25, "safety": 0.1, "visual": 0.2}
    assert eff["generator"]["sandbox_request"]["settle_ms"] == 500 and eff["generator"]["prompt"]["default_variant"] == "default"
    assert eff["tasks"][0]["requested_timeout_s"] == eff["tasks"][0]["effective_timeout_s"] == 10.0 and "bootstrap" not in eff["seeds"]


def test_requested_and_effective_differ_where_the_run_differs():
    m = manifest(optimizer=SingleShot(seed=5), budget=6)
    assert m["requested"]["budget"] == 6 and m["effective"]["optimizer"]["max_candidates"] == 1
    assert m["requested"]["optimizer"] == {"seed": 5}                     # overridden by the per-trial seeds
    assert m["effective"]["seeds"]["optimizer_attribute"] == "seed"
    assert m["config_fingerprint"] == manifest(optimizer=SingleShot(), budget=6)["config_fingerprint"]
    assert manifest(optimizer=None, budget=6)["effective"]["optimizer"] == {"name": "none", "max_candidates": 1}


def test_governor_choice_of_threads_is_recorded_and_used():
    class Governor:
        def recommended_threads(self):
            return 5

        def admit(self, request):
            from forge.contracts.types import AdmissionDecision
            return AdmissionDecision(admitted=True, ticket="t")

        def release(self, ticket):
            pass
    p = pipeline()
    p.admission = Governor()
    s = manifest(p)["effective"]["sampling"]
    assert s["num_threads"] == 5 and s["sources"]["num_threads"] == "resource governor"
    assert {r.num_threads for r in p.provider.calls} == {5}


def test_parameters_left_to_the_server_come_from_the_model_file_or_are_unknown():
    m = manifest(pipeline(_provider()))
    s = m["effective"]["sampling"]
    assert s["top_k"] == 7 and s["stop"] == ["<end>"] and s["sources"]["top_k"] == "model file"
    for key in ("top_p", "num_ctx", "num_threads", "repeat_penalty"):
        assert _manifest.is_unknown(s[key]) and s["sources"][key] == "server"
        assert "effective.sampling." + key in m["unknown"]
    fixed = manifest(pipeline(_provider(), num_threads=2))["effective"]["sampling"]
    assert fixed["num_threads"] == 2 and fixed["sources"]["num_threads"] == "configuration"


def test_model_file_parameters_are_parsed():
    assert _model_file_parameters('stop    "<|im_start|>"\nstop    "<|im_end|>"\ntemperature    0.7\nnum_ctx 4096\n\nx  a b') == {
        "stop": ["<|im_start|>", "<|im_end|>"], "temperature": 0.7, "num_ctx": 4096, "x": "a b"}


def test_what_cannot_be_determined_is_marked_and_listed():
    exp = run(FakeGenerator(lambda t, s: (0.5, False)), model_info=None, optimizer=FakeOptimizer())
    m = exp.config["manifest"]
    for path in ("model.digest", "model.name", "sampling", "sandbox", "evaluator", "reward", "optimizer.settings",
                 "optimizer.max_candidates"):
        assert "unknown" in at(m["effective"], path), path
        assert "effective." + path in m["unknown"]
    assert any("could not be determined" in x for x in exp.limitations)
    assert m["effective"]["suite"]["sha256"]


def test_undescribed_optimizers_are_told_apart_without_exposing_their_state():
    class Mine(FakeOptimizer):
        def __init__(self, secret="hunter2"):
            super().__init__()
            self.secret = secret

        def fresh(self):
            return Mine(self.secret)

    class Tuned(BestOfN):
        def __init__(self, extra=1):
            super().__init__()
            self.extra = extra

        def fresh(self):
            return Tuned(self.extra)
    a, b, same = manifest(optimizer=Mine("x1")), manifest(optimizer=Mine("hunter2")), manifest(optimizer=Mine("x1"))
    assert a["config_fingerprint"] == same["config_fingerprint"] != b["config_fingerprint"]
    assert "hunter2" not in json.dumps(b)
    c, d = manifest(optimizer=Tuned(1)), manifest(optimizer=Tuned(2))
    assert c["config_fingerprint"] != d["config_fingerprint"]
    assert "effective.optimizer.additional_settings" in c["unknown"]            # inherits BestOfN.effective_config


def test_broken_or_secret_component_settings():
    class Remote(ScriptedProvider):
        def effective_config(self):
            return {"name": "r", "url": "http://user:pw123@host/x", "api_key": "sk-1", "max_tokens": 5}

    class Broken(ScriptedProvider):
        def effective_config(self):
            raise RuntimeError("sk-2")
    m = manifest(pipeline(Remote([CODE])))
    assert not any(s in json.dumps(m) for s in ("pw123", "sk-1")) and m["effective"]["provider"]["max_tokens"] == 5
    m = manifest(pipeline(Broken([CODE])))
    assert m["unknown"]["effective.provider.settings"] == "effective_config() failed with RuntimeError"
    assert "sk-2" not in json.dumps(m)


# ------------------------------------------------------------------ recorded before, unchanged after
def test_manifest_is_stored_and_written_before_the_first_model_call(tmp_path):
    seen, store = [], MemStore()

    def reply(request):
        if not seen:
            exp = next(iter(store.experiments.values()))
            with open(glob.glob(str(tmp_path / "*.json"))[0], encoding="utf-8") as fh:
                seen.append((exp.status, exp.config["manifest"], json.load(fh)))
            p.config.models.temperature = 1.9                                    # changed while running
        return CODE
    p = pipeline(ScriptedProvider(reply))
    exp = run(p, store=store, results_dir=str(tmp_path), repetitions=2)
    status, stored, on_disk = seen[0]
    assert status == on_disk["status"] == "running" and on_disk["rows"] == []
    assert stored == on_disk["config"]["manifest"] == exp.config["manifest"]
    assert stored["effective"]["sampling"]["temperatures"] == [0.2]
    sent = [r["effective"]["temperature"] for t in store.trials for r in t.metrics["candidate_requests"]]
    assert sent == [r.temperature for r in p.provider.calls] == [0.2, 1.9, 1.9, 1.9]     # each row says what it used
    with open(exp.summary["results_file"], encoding="utf-8") as fh:
        final = json.load(fh)
    assert final["status"] == "completed" and len(final["rows"]) == 4 and final["config"]["manifest"] == stored
    assert len(glob.glob(str(tmp_path / "*.json"))) == 1


def test_manifest_is_identical_in_another_process():
    script = ("import sys; sys.path[:0] = %r\nimport test_manifest as t\nfrom forge.optimize import PromptBandit\n"
              "print(t._manifest.canonical(t.manifest(optimizer=PromptBandit(), budget=2, repetitions=2)))"
              % [str(Path(_manifest.__file__).parents[2]), str(Path(__file__).parent)])
    out = [subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                          env=dict(os.environ, PYTHONHASHSEED=seed)) for seed in ("1", "2")]
    assert out[0].returncode == 0, out[0].stderr
    assert out[0].stdout == out[1].stdout
    assert out[0].stdout.strip() == _manifest.canonical(manifest(optimizer=PromptBandit(), budget=2, repetitions=2))


# ------------------------------------------------------------------ crashes
def test_optimizer_crash_keeps_the_seeds_it_already_used():
    class Dies(BestOfN):
        def fresh(self):
            return Dies()

        def optimize(self, task, generator, **kw):
            generator.generate_candidate(task, seed=self.base_seed, temperature=0.4)
            generator.generate_candidate(task, seed=self.base_seed + 1)
            raise RuntimeError("late")
    st = MemStore()
    exp = run(optimizer=Dies(), budget=3, store=st)
    for t in st.trials:
        base, m = trial_seed(t.task_id, 0), t.metrics
        assert m["error"] and m["candidates"] == 0 and m["repetition_seed"] == base
        assert [r["seed"] for r in m["candidate_requests"]] == [base, base + 1]
        assert [(r["temperature"], r["effective"]["temperature"]) for r in m["candidate_requests"]] == [(0.4, 0.4), (None, 0.2)]
    assert exp.config["manifest"]["effective"]["tasks"][1]["base_seeds"] == [trial_seed("b", 0)]


def test_model_timeout_keeps_what_was_sent():
    def slow(request):
        raise ModelTimeout("too slow")
    st = MemStore()
    run(pipeline(ScriptedProvider(slow)), optimizer=BestOfN(), budget=2, store=st)
    for t in st.trials:
        base = trial_seed(t.task_id, 0)
        sent = [r["effective"] for r in t.metrics["candidate_requests"]]
        assert [(s["seed"], s["temperature"], s["max_tokens"]) for s in sent] == [(base, 0.2, 1024), (base + 1, 0.6, 1024)]
        stage = st.runs[t.run_id].candidates[0].stages[1]
        assert stage.status is StageStatus.FAILED and stage.output["request"]["seed"] == base


def test_interrupted_run_keeps_configuration_and_the_trial_in_progress(tmp_path):
    def reply(request):
        if len(p.provider.calls) == 4:
            raise KeyboardInterrupt
        return CODE
    p = pipeline(ScriptedProvider(reply))
    st = MemStore()
    with pytest.raises(KeyboardInterrupt):
        run(p, optimizer=BestOfN(threshold=2.0), budget=3, store=st, results_dir=str(tmp_path))
    exp = next(iter(st.experiments.values()))
    with open(glob.glob(str(tmp_path / "*.json"))[0], encoding="utf-8") as fh:
        saved = json.load(fh)
    assert exp.status == saved["status"] == "failed" and len(saved["rows"]) == 1
    assert saved["config"]["manifest"] == exp.config["manifest"]
    trial = saved["summary"]["interrupted_trial"]
    assert (trial["task_id"], trial["repetition"], trial["repetition_seed"]) == ("b", 0, trial_seed("b", 0))
    assert [(r["seed"], r["outcome"]) for r in trial["candidate_requests"]] == [(trial_seed("b", 0), "raised KeyboardInterrupt")]


def test_killed_process_leaves_configuration_and_planned_seeds(tmp_path):
    script = ("import os, sys; sys.path[:0] = %r\nimport test_manifest as t\n"
              "t.run(t.pipeline(t.ScriptedProvider(lambda r: os._exit(9))), repetitions=2, results_dir=%r)"
              % ([str(Path(_manifest.__file__).parents[2]), str(Path(__file__).parent)], str(tmp_path)))
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert r.returncode == 9, r.stderr
    with open(glob.glob(str(tmp_path / "*.json"))[0], encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["status"] == "running"
    assert [t["base_seeds"] for t in saved["config"]["manifest"]["effective"]["tasks"]] == [
        [trial_seed(i, 0), trial_seed(i, 1)] for i in "ab"]


# ------------------------------------------------------------------ rows and bandit
def test_rows_say_how_many_candidates_ran_out_of_the_budget():
    st = MemStore()
    exp = run(optimizer=BestOfN(threshold=0.1), budget=4, store=st, repetitions=2)
    assert exp.config["manifest"]["requested"]["budget"] == exp.config["manifest"]["effective"]["optimizer"]["max_candidates"] == 4
    assert [t.metrics["trial_index"] for t in st.trials] == [0, 1, 2, 3]
    for t in st.trials:
        assert t.metrics["candidates"] == len(t.metrics["candidate_requests"]) == 1      # stopped at the threshold


@pytest.mark.parametrize("algorithm", ["ucb1", "thompson"])
def test_bandit_learning_can_be_replayed_from_the_record(algorithm):
    st = MemStore()
    gen = FakeGenerator(lambda task, seed: ((seed % 7) / 10, False))
    exp = run(gen, suite("abcde"), optimizer=PromptBandit(algorithm=algorithm, seed=3), budget=3, store=st)
    rec = exp.config["manifest"]["effective"]["optimizer"]
    bandit = PromptBandit(rec["initial_state"]["variants"], rec["algorithm"], rec["arm_choice_seed"])
    assert bandit.effective_config()["initial_state"] == rec["initial_state"]
    for t in st.trials:
        for r in t.metrics["candidate_requests"]:
            assert bandit.select_arm() == r["prompt_variant"]
            bandit.update(r["prompt_variant"], r["reward"])
        assert bandit.stats() == t.metrics["arm_stats_after"]
    assert any("depend on task order" in x for x in exp.limitations)


def test_pretrained_bandit_is_recorded_as_such():
    def trained():
        b = PromptBandit(algorithm="thompson")
        b.select_arm()
        b.update("concise", 1.0)
        return b
    a = run(optimizer=PromptBandit(algorithm="thompson")).config["manifest"]
    b = run(optimizer_factory=trained).config["manifest"]
    assert a["requested"]["optimizer"] == b["requested"]["optimizer"]
    assert a["config_fingerprint"] != b["config_fingerprint"]
    state = b["effective"]["optimizer"]["initial_state"]
    assert state["arms"]["concise"]["pulls"] == state["total_pulls"] == 1
    assert len(state["rng"][1]) == 625                           # moved on from its seed, so kept in full


# ------------------------------------------------------------------ software, limits of the record, old files
def test_software_identity():
    m = manifest()["environment"]
    src = m["forge_source"]
    assert len(src["package_sha256"]) == 64 and set(src) == {"package_sha256", "commit", "uncommitted_changes"}
    assert m["components"]["reward"]["class"].endswith("WeightedReward") and len(m["components"]["reward"]["file_sha256"]) == 64
    assert m["hardware"]["cpu_model"] == "Test CPU"


def test_commit_is_unknown_when_git_does_not_track_the_package(monkeypatch):
    calls = []

    def git(root, *args):
        calls.append(args[0])
        return None if args[0] == "ls-files" else "someone else's commit"
    monkeypatch.setattr(_manifest, "_git", git)
    src = json.loads(_manifest._source_json.__wrapped__())
    assert _manifest.is_unknown(src["commit"]) and _manifest.is_unknown(src["uncommitted_changes"]) and calls == ["ls-files"]


def test_scripted_list_records_where_it_starts_and_warns():
    p = pipeline(ScriptedProvider([CODE, CODE, CODE]))
    first, second = run(p), run(p)
    get = lambda e: e.config["manifest"]["effective"]["provider"]["next_response"]
    assert (get(first), get(second)) == (0, 2)
    assert any("in call order" in x for x in first.limitations)
    assert any("Only the optimizer is private" in x for x in first.limitations)
    assert any("does not guarantee the same model output" in x for x in first.limitations)


@pytest.mark.parametrize("path", sorted(glob.glob(str(ROOT / "benchmarks" / "results" / "*.json"))), ids=os.path.basename)
def test_published_results_stay_readable(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert "manifest" not in data["config"]
    exp = ExperimentRecord(id=data["experiment_id"], name=data["name"], config=data["config"], software=data["software"],
                           hardware=HardwareProfile.from_dict(data["hardware"]), dataset=data["dataset"]["name"],
                           dataset_version=data["dataset"]["version"], repetitions=data["repetitions"], status=data["status"],
                           summary=data["summary"], limitations=data["limitations"], procedure=data["procedure"])
    rows = [TrialRecord.from_dict(r) for r in data["rows"]]
    text = render_markdown(exp, rows)
    assert "| Configuration fingerprint | not recorded |" in text
    with open(path[:-5] + ".md", encoding="utf-8") as fh:
        published = fh.read()
    assert text.replace("| Configuration fingerprint | not recorded |\n", "") == published      # same numbers as published
    c = compare_experiments(exp, exp, rows, rows)
    assert c["n_pairs"] == data["summary"]["n_tasks"] and c["diff"] == 0


def test_candidate_contract_is_unchanged():
    """The caller's temperature stays as given on the candidate; the effective one is in the stage record."""
    c = pipeline().generate_candidate(suite().tasks[0], seed=3)
    assert isinstance(c, Candidate) and c.temperature is None and c.stages[1].output["request"]["temperature"] == 0.2
