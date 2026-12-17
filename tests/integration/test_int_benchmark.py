"""Benchmark 'smoke' suite through ``Forge.benchmark`` with the scripted provider.

Checks the evidence record required for every benchmark (CLAUDE.md rule 1, forge-dev skill §5):
hardware, OS, software versions, model config, dataset + version, procedure, repetitions,
raw rows, limitations and ``is_simulated``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from qa_int_support import ROOT, make_config, open_forge_or_skip

pytest.importorskip("forge.api")
pytest.importorskip("forge.evaluation")

from forge.contracts import types as T  # noqa: E402

# §11 benchmark record fields. INTERFACES.md does not pin the results-file key names
# (contracts-review #11), so each field accepts its known spellings (dotted = nested path).
REQUIRED_TOP = {
    "id": ("id", "experiment_id"),
    "name": ("name",),
    "status": ("status",),
    "created": ("created_at", "created_at_utc"),
    "finished": ("finished_at", "finished_at_utc"),
    "config": ("config",),
    "hardware": ("hardware",),
    "software": ("software",),
    "dataset": ("dataset", "dataset.name"),
    "dataset_version": ("dataset_version", "dataset.version", "config.suite_version"),
    "procedure": ("procedure",),
    "repetitions": ("repetitions",),
    "is_simulated": ("is_simulated",),
    "limitations": ("limitations",),
    "summary": ("summary",),
}
MODEL_FIELDS = ("name", "provider", "quantization", "digest")


def _get(data, dotted):
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _missing(data):
    return [k for k, alts in REQUIRED_TOP.items() if all(_get(data, a) is None for a in alts)]


REQUIRED_HW = ("os", "os_version", "machine", "cpu_model", "cpu_logical", "mem_total", "python")


def _find_raw_rows(data: dict):
    for k, v in data.items():
        if isinstance(v, list) and v and isinstance(v[0], dict) and "task_id" in v[0]:
            return k, v
    return None, None


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # any relative results dir lands in tmp, never in the repo
    before = set((ROOT / "benchmarks" / "results").glob("*.json")) if (ROOT / "benchmarks" / "results").is_dir() else set()
    f = open_forge_or_skip(make_config(tmp_path))
    try:
        exp = f.benchmark("smoke", budget=1, repetitions=1)
        yield f, exp, tmp_path
    finally:
        f.close()
    after = set((ROOT / "benchmarks" / "results").glob("*.json")) if (ROOT / "benchmarks" / "results").is_dir() else set()
    assert after == before, "test benchmark wrote into the repository's benchmarks/results: %s" % (after - before)


def test_benchmark_record(bench):
    f, exp, _ = bench
    assert isinstance(exp, T.ExperimentRecord)
    assert exp.status == "completed", exp.status
    assert exp.is_simulated is True, "scripted provider results must be labelled simulated"
    assert exp.dataset == "smoke" and exp.dataset_version
    assert exp.procedure and exp.repetitions == 1
    assert exp.hardware is not None and exp.hardware.cpu_logical >= 1
    assert exp.software and any("python" in k.lower() for k in exp.software), exp.software
    assert exp.summary, "empty summary"
    assert exp.finished_at and exp.finished_at >= exp.created_at
    assert exp.id in [e.id for e in f.experiments()]


def test_benchmark_results_json_has_all_fields(bench):
    _, exp, tmp = bench
    hits = []
    for p in Path(tmp).rglob("*.json"):
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        if exp.id in text:
            hits.append(p)
    assert hits, "no results JSON mentioning experiment %s under the forge home/cwd" % exp.id
    data = json.loads(hits[0].read_text(encoding="utf-8"))
    missing = _missing(data)
    assert not missing, missing
    assert data["is_simulated"] is True
    assert all(k in data["hardware"] for k in REQUIRED_HW), data["hardware"]
    key, rows = _find_raw_rows(data)
    assert rows, "results JSON has no raw per-trial rows"
    assert all("metrics" in r or "reward" in r for r in rows)
    model = data.get("model") or _get(data, "config.model_config") or {}
    if isinstance(model, dict) and model:
        assert all(k in model for k in MODEL_FIELDS), model
    assert "scripted" in json.dumps(data).lower(), "model/provider config not recorded"
    json.dumps(data, allow_nan=False)


def test_unknown_suite_is_not_found(forge_fake):
    from forge.contracts import errors as E
    with pytest.raises((E.NotFound, E.ValidationError)):
        forge_fake.benchmark("no-such-suite-qa")
