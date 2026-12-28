"""Whether a benchmark ran on the CPU is recorded from the model server, not assumed (audit finding F6)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from forge.contracts.config import ForgeConfig
from forge.contracts.registry import REGISTRY
from forge.evaluation import check_results, compare_experiments, load_results, render_markdown, run_suite
from forge.models import OllamaProvider, ScriptedProvider

from eval_fakes import FakeGenerator, MemStore
from test_manifest import CODE, HW, INFO, pipeline
from test_optimizer_isolation import suite

GIB = 2 ** 30


class Server:
    """Fake Ollama. ``ps``: rows of /api/ps, or an HTTP status."""

    def __init__(self, ps):
        self.ps, self.payloads = ps, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else {}
                status, reply = 200, {"version": "0"}
                if self.path == "/api/ps":
                    status, reply = (fake.ps, {"error": "x"}) if isinstance(fake.ps, int) else (200, {"models": fake.ps})
                elif self.path == "/api/generate":
                    fake.payloads.append(body)
                    reply = {"response": CODE, "done": True, "model": body["model"]}
                data = json.dumps(reply).encode() + b"\n"
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = _answer
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.http.server_port
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def serve():
    servers = []

    def start(ps):
        servers.append(Server(ps))
        return servers[-1]
    yield start
    for s in servers:
        s.close()


def loaded(vram, name="m", **kw):
    return [dict({"name": "other", "size": 5, "size_vram": 5}), dict({"name": name, "size": GIB, "size_vram": vram}, **kw)]


def bench(server, *, n=2, **kw):
    st = MemStore()
    provider = OllamaProvider(server.url, timeout_s=10, **kw)
    exp = run_suite(pipeline(provider, default_model="m"), suite("t", n), hardware=HW, model_info=INFO, store=st)
    return exp, st.trials


def about_gpu(exp):
    return [x for x in exp.limitations if "GPU" in x]


def test_nonzero_gpu_memory_is_recorded_and_flagged(serve):
    exp, trials = bench(serve(loaded(GIB // 2)))
    assert [t.metrics["model_memory"] for t in trials] == [{"gpu_bytes": GIB // 2, "total_bytes": GIB}] * 2
    assert exp.summary["model_memory"]["status"] == "nonzero" and exp.summary["model_memory"]["max_gpu_bytes"] == GIB // 2
    flag, = about_gpu(exp)
    assert "not a CPU-only run" in flag and "2 of 2" in flag and flag in render_markdown(exp, trials)


def test_zero_is_shown_and_needs_no_limitation(serve, tmp_path):
    exp, trials = bench(serve(loaded(0, name="m:latest")))
    assert exp.summary["model_memory"] == {"status": "zero", "max_gpu_bytes": 0, "trials_measured": 2, "trials_unknown": 0,
                                           "when": "asked once after each trial"}
    assert about_gpu(exp) == [] and "| GPU memory of the model | zero (" in render_markdown(exp, trials)
    assert check_results(exp, trials) == []


@pytest.mark.parametrize("ps,why", [([], "not listed as loaded"), (500, "/api/ps failed: model_error"),
                                    (loaded(None), "did not report size_vram"), (loaded(True), "did not report size_vram"), ("broken", "not listed")])
def test_unknown_is_never_zero(serve, ps, why):
    exp, trials = bench(serve(ps))
    assert exp.status == "completed" and exp.summary["model_memory"]["status"] == "unknown"
    assert trials[0].metrics["model_memory"]["gpu_bytes"] is None
    flag, = about_gpu(exp)
    assert why in flag and "CPU-only use is not shown" in flag


def test_provider_that_cannot_say_is_unknown_and_scripted_is_not_applicable():
    real = run_suite(FakeGenerator(lambda t, s: (1.0, True), provider="ollama"), suite("t", 1), hardware=HW)
    assert real.summary["model_memory"]["status"] == "unknown" and len(about_gpu(real)) == 1
    scripted = run_suite(pipeline(ScriptedProvider()), suite("t", 1), hardware=HW, model_info=INFO)
    assert scripted.summary["model_memory"]["status"] == "not_applicable" and about_gpu(scripted) == []


def test_different_gpu_use_is_a_caution_in_a_comparison(serve):
    a, b = bench(serve(loaded(0))), bench(serve(loaded(5)))
    assert "gpu_use_differs" in {r["code"] for r in compare_experiments(a[0], b[0], a[1], b[1])["reasons"]}


# ------------------------------------------------------------------ asking for zero GPU layers
def test_zero_gpu_layers_only_on_request(serve):
    server = serve(loaded(0))
    off, _ = bench(server)
    assert all("num_gpu" not in p["options"] for p in server.payloads)
    effective = off.config["manifest"]["effective"]
    assert "unknown" in effective["sampling"]["num_gpu"] and "fixed_options" not in effective["provider"]
    server.payloads.clear()
    on, _ = bench(server, cpu_only=True)
    assert [p["options"]["num_gpu"] for p in server.payloads] == [0, 0]
    effective = on.config["manifest"]["effective"]
    assert effective["sampling"]["num_gpu"] == 0 and effective["sampling"]["sources"]["num_gpu"] == "configuration"
    assert on.config["manifest"]["config_fingerprint"] != off.config["manifest"]["config_fingerprint"]


def test_setting_reaches_the_provider(serve):
    server, config = serve([]), ForgeConfig()
    assert config.models.cpu_only is False
    config.models.ollama_url = server.url
    REGISTRY.create("provider", "ollama", config).load("m")
    config.models.cpu_only = True
    REGISTRY.create("provider", "ollama", config).load("m")
    assert [p.get("options") for p in server.payloads] == [None, {"num_gpu": 0}]


def test_results_file_keeps_the_values(serve, tmp_path):
    server = serve(loaded(7))
    exp = run_suite(pipeline(OllamaProvider(server.url, timeout_s=10), default_model="m"), suite("t", 1), hardware=HW, model_info=INFO,
                    results_dir=str(tmp_path))
    saved, rows = load_results(exp.summary["results_file"])
    assert rows[0]["metrics"]["model_memory"]["gpu_bytes"] == 7 and saved.summary["model_memory"]["status"] == "nonzero"
