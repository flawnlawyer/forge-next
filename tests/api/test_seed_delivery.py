"""Planned, delivered and recorded seeds compared at the wire.

``delivered`` is read here from the HTTP bodies a fake Ollama server received, which FORGE cannot influence after
sending. The server, not FORGE's own report, is what the plan and the result rows are compared with.
"""
import importlib.util
import json
import threading
from pathlib import Path

import pytest

from core_fakes import FakeArtifacts, FakeEvaluator, FakeMonitor, FakeReward, FakeSandbox, OpenAdmission, fake_config
from forge.api import Forge
from forge.contracts.registry import REGISTRY
from forge.contracts.types import JobState
from forge.evaluation import trial_seed
from forge.models import OllamaProvider

_spec = importlib.util.spec_from_file_location("fake_ollama_server", Path(__file__).parents[1] / "models" / "conftest.py")
_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_server)

WAIT_S = 20
CODE = "```js\nctx.fillRect(0,0,1,1)\n```"
STRATEGIES = {"single": 1, "best_of_n": 3, "refine": 3, "bandit": 3}


@pytest.fixture
def ollama():
    srv = _server.FakeOllama()
    srv.tokens = [CODE]
    yield srv
    srv.close()


@pytest.fixture
def forge(tmp_path, ollama):
    made = []

    def make(provider=None, home="h", **kw):
        config = fake_config(tmp_path / home)
        config.models.default_model = "qwen2.5-coder:1.5b"
        config.extra = {"optimize": {n: {"threshold": 2.0} for n in ("best_of_n", "bandit")}}
        config.extra["optimize"]["refine"] = {"threshold": 2.0, "patience": 9}
        artifacts = FakeArtifacts(tmp_path / home / "artifacts")
        f = Forge(config, provider=provider or OllamaProvider(ollama.url, timeout_s=WAIT_S), sandbox=FakeSandbox(artifacts),
                  monitor=FakeMonitor(), artifacts=artifacts, admission=OpenAdmission(), evaluator=FakeEvaluator(),
                  reward=FakeReward(), registry=REGISTRY, telemetry=False, **kw)
        made.append(f)
        return f
    yield make
    for f in made:
        f.close()


def write_suite(tmp_path, who, n=2):
    path = tmp_path / (who + ".json")
    path.write_text(json.dumps({"format": 1, "name": who, "version": "1.0.0", "description": "t", "references": {},
                                "tasks": [{"id": "%s-%d" % (who, i), "prompt": "draw <%s-%d>" % (who, i), "checks": ["1"],
                                           "category": "c"} for i in range(n)]}), encoding="utf-8")
    return str(path)


def on_the_wire(ollama, who):
    """(task id, seed) of every generation request the server received, in order."""
    bodies = [r["body"] for r in list(ollama.requests) if r["path"] == "/api/generate" and r["body"].get("stream")]
    found = [(b["prompt"].split("<", 1)[1].split(">", 1)[0], b["options"].get("seed")) for b in bodies]
    return [f for f in found if f[0].startswith(who)]


def planned(who, n, reps, budget):
    return [("%s-%d" % (who, t), trial_seed("%s-%d" % (who, t), r) + i)
            for r in range(reps) for t in range(n) for i in range(budget)]


def load(f, exp_id):
    exp = f.experiment(exp_id)
    with open(exp.summary["results_file"], encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["config"]["seed_schedule"] == json.loads(json.dumps(exp.config["seed_schedule"]))     # file and store agree
    return data


def facts(data, key):
    """One fact per candidate from the rows: planned, recorded, or the delivered seeds flattened."""
    out = []
    for r in data["rows"]:
        for c in r["metrics"]["seed_audit"]["candidates"]:
            out += [(r["task_id"], d["seed"]) for d in c["delivered"]] if key == "delivered" else [(r["task_id"], c[key])]
    return out


@pytest.mark.parametrize("strategy", sorted(STRATEGIES))
def test_two_queued_benchmarks_with_interleaved_calls(forge, ollama, tmp_path, strategy):
    meet, budget = threading.Barrier(2, timeout=WAIT_S), STRATEGIES[strategy]

    def answer(handler, body):
        if body.get("stream"):
            meet.wait()                   # neither request is answered before the other benchmark's has arrived
        ollama.route(handler, body)
    ollama.overrides["/api/generate"] = answer
    if strategy == "refine":
        ollama.tokens = ["no code"]       # it asks again only if there is something to fix
    f = forge()
    jobs = {w: f.submit_benchmark(write_suite(tmp_path, w), strategy=strategy, budget=budget, repetitions=2) for w in "ab"}
    for who, job in jobs.items():
        rec = f.wait(job.id, timeout=WAIT_S)
        assert rec.state is JobState.SUCCEEDED, rec.error
        data = load(f, rec.result["experiment_id"])
        wire = on_the_wire(ollama, who)
        assert wire == planned(who, 2, 2, budget)
        assert facts(data, "planned") == facts(data, "delivered") == facts(data, "recorded") == wire
        assert [(r["task_id"], s) for r in data["rows"] for s in r["metrics"]["candidate_seeds"]] == wire
        plan = data["config"]["seed_schedule"]
        assert plan["applied"] is True and plan["verification"]["candidates"]["verified"] == len(wire)
        assert plan["verification"]["deliveries"] == {"received": len(wire)}


def _http_500(h, body):
    h._send(500, {"error": "boom"})


def _drops_connection(h, body):
    h.close_connection = True


def _breaks_off(h, body):
    h.send_response(200)
    h.end_headers()
    h.wfile.write(b'{"response": "half", "done": false}\n')


def _error_in_stream(h, body):
    h._send(200, {"error": "out of memory"})


@pytest.mark.parametrize("fault,state", [(_http_500, "received"), (_drops_connection, "sent"),
                                         (_breaks_off, "received"), (_error_in_stream, "received")])
def test_failed_generation_still_proves_its_seed(forge, ollama, tmp_path, fault, state):
    ollama.overrides["/api/generate"] = fault
    f = forge()
    data = load(f, f.benchmark(write_suite(tmp_path, "a"), strategy="best_of_n", budget=2).id)
    assert on_the_wire(ollama, "a") == planned("a", 2, 1, 2) == facts(data, "delivered") == facts(data, "recorded")
    assert all(r["metrics"]["reward"] == 0 and r["metrics"]["error"] for r in data["rows"])
    plan = data["config"]["seed_schedule"]
    assert plan["applied"] is True and plan["verification"]["deliveries"] == {state: 4}


@pytest.mark.parametrize("after_headers", [False, True])
def test_timeout_still_proves_its_seed(forge, ollama, tmp_path, after_headers):
    release = threading.Event()

    def hang(h, body):
        if after_headers:
            h.send_response(200)
            h.end_headers()
            h.wfile.flush()
        release.wait(WAIT_S)
    ollama.overrides["/api/generate"] = hang
    f = forge(OllamaProvider(ollama.url, timeout_s=0.3))
    try:
        data = load(f, f.benchmark(write_suite(tmp_path, "a", 1), strategy="best_of_n", budget=2).id)
    finally:
        release.set()
    assert on_the_wire(ollama, "a") == planned("a", 1, 1, 2) == facts(data, "delivered")
    assert "model_timeout" in json.dumps(data["rows"][0]["metrics"]["error"])
    assert data["config"]["seed_schedule"]["verification"]["deliveries"] == {"received" if after_headers else "sent": 2}
    assert data["config"]["seed_schedule"]["applied"] is True


def test_request_that_never_reached_the_server_is_not_applied(forge, ollama, tmp_path):
    f = forge(OllamaProvider("http://127.0.0.1:9", timeout_s=5))       # nothing listens on the discard port
    data = load(f, f.benchmark(write_suite(tmp_path, "a", 1), strategy="single").id)
    plan = data["config"]["seed_schedule"]
    assert on_the_wire(ollama, "a") == [] and plan["applied"] is False
    assert plan["verification"]["deliveries"] == {"failed": 1} and plan["verification"]["candidates"]["missing"] == 1
    assert facts(data, "planned") == planned("a", 1, 1, 1)
    assert "did not reach the model" in plan["verification"]["problems"][0]["reason"]


class Retries(OllamaProvider):
    """A provider that tries twice; ``second`` changes the request for the second attempt."""
    second = staticmethod(lambda request: None)

    def generate(self, request, on_token=None):
        super().generate(request, on_token)
        self.second(request)
        return super().generate(request, on_token)


def test_retry_with_the_same_seed_is_verified(forge, ollama, tmp_path):
    f = forge(Retries(ollama.url))
    data = load(f, f.benchmark(write_suite(tmp_path, "a", 1), strategy="best_of_n", budget=2).id)
    want = [p for p in planned("a", 1, 1, 2) for _ in range(2)]
    assert on_the_wire(ollama, "a") == want == facts(data, "delivered")
    assert data["config"]["seed_schedule"]["applied"] is True


def test_retry_with_a_new_seed_is_a_mismatch_and_is_kept_as_it_was(forge, ollama, tmp_path):
    p = Retries(ollama.url)
    p.second = lambda request: request.options.update(seed=request.seed + 1000)
    f = forge(p)
    data = load(f, f.benchmark(write_suite(tmp_path, "a", 1), strategy="single").id)
    base = trial_seed("a-0", 0)
    assert on_the_wire(ollama, "a") == [("a-0", base), ("a-0", base + 1000)] == facts(data, "delivered")
    assert facts(data, "planned") == facts(data, "recorded") == [("a-0", base)]
    plan = data["config"]["seed_schedule"]
    assert plan["applied"] is False and plan["verification"]["candidates"]["mismatch"] == 1
    assert any("Seeds are not verified" in x for x in data["limitations"])


def test_seed_overridden_by_request_options_is_a_mismatch(forge, ollama, tmp_path):
    """The candidate and the pipeline both say the planned seed; only the request body shows the real one."""
    class Overrides(OllamaProvider):
        def generate(self, request, on_token=None):
            request.options["seed"] = 7
            return super().generate(request, on_token)
    f = forge(Overrides(ollama.url))
    data = load(f, f.benchmark(write_suite(tmp_path, "a", 1), strategy="single").id)
    row = data["rows"][0]["metrics"]
    assert row["seed"] == row["repetition_seed"] == row["candidate_requests"][0]["effective"]["seed"] == trial_seed("a-0", 0)
    assert on_the_wire(ollama, "a") == [("a-0", 7)] == facts(data, "delivered")
    assert row["seed_audit"]["status"] == "mismatch" and data["config"]["seed_schedule"]["applied"] is False


def test_cancelled_job_keeps_the_seed_of_the_call_in_progress(forge, ollama, tmp_path):
    arrived, release = threading.Event(), threading.Event()

    def answer(h, body):
        if body.get("stream") and len(on_the_wire(ollama, "a")) == 3:         # second trial, first candidate
            arrived.set()
            release.wait(WAIT_S)
        ollama.route(h, body)
    ollama.overrides["/api/generate"] = answer
    f = forge()
    job = f.submit_benchmark(write_suite(tmp_path, "a", 3), strategy="best_of_n", budget=2)
    assert arrived.wait(WAIT_S)
    f.cancel(job.id)
    release.set()
    assert f.wait(job.id, timeout=WAIT_S).state is JobState.CANCELLED
    data = load(f, f.experiments()[0].id)
    audits = [r["metrics"]["seed_audit"] for r in data["rows"]]
    if data["summary"].get("interrupted_trial"):
        audits.append(data["summary"]["interrupted_trial"]["seed_audit"])
    seen = [d["seed"] for a in audits for c in a["candidates"] for d in c["delivered"]]
    assert seen == [s for _, s in on_the_wire(ollama, "a")] == [s for _, s in planned("a", 3, 1, 2)[:3]]
    assert data["status"] == "cancelled" and data["config"]["seed_schedule"]["applied"] is False


@pytest.mark.parametrize("strategy", sorted(STRATEGIES))
def test_replications_of_one_suite_at_the_wire(forge, ollama, tmp_path, strategy):
    """Two queued jobs differ only in their replication; the server must receive exactly the seeds of both plans."""
    meet, budget = threading.Barrier(2, timeout=WAIT_S), STRATEGIES[strategy]

    def answer(handler, body):
        if body.get("stream"):
            meet.wait()
        ollama.route(handler, body)
    ollama.overrides["/api/generate"] = answer
    if strategy == "refine":
        ollama.tokens = ["no code"]
    f = forge()
    path = write_suite(tmp_path, "a")
    jobs = {k: f.submit_benchmark(path, strategy=strategy, budget=budget, repetitions=2, replication=k) for k in (None, "r1")}
    wire, plans = on_the_wire, {}
    for k, job in jobs.items():
        rec = f.wait(job.id, timeout=WAIT_S)
        assert rec.state is JobState.SUCCEEDED, rec.error
        data = load(f, rec.result["experiment_id"])
        plans[k] = [("a-%d" % t, trial_seed("a-%d" % t, r, k) + i) for r in range(2) for t in range(2) for i in range(budget)]
        assert facts(data, "delivered") == facts(data, "recorded") == plans[k]
        assert [x for x in wire(ollama, "a") if x in plans[k]] == plans[k]
        assert data["config"]["replication"] == k and data["config"]["seed_schedule"]["applied"] is True
    assert not set(plans[None]) & set(plans["r1"]) and len(wire(ollama, "a")) == len(plans[None]) * 2


def test_empty_identifier_is_an_error_and_not_the_default(forge, ollama, tmp_path):
    f = forge()
    rec = f.wait(f.submit_benchmark(write_suite(tmp_path, "a"), strategy="single", replication="").id, timeout=WAIT_S)
    assert rec.state is JobState.FAILED and "replication must be" in str(rec.error)
    assert on_the_wire(ollama, "a") == [] and f.experiments() == []
