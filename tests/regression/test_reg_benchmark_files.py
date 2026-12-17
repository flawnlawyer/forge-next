"""Every committed benchmark results file carries the §11 evidence fields (CLAUDE.md rule 1).

Runs on the files only: it never runs a benchmark. Field spellings follow
tests/integration/test_int_benchmark.py.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted((ROOT / "benchmarks" / "results").glob("*.json"))
REQUIRED = {
    "id": ("id", "experiment_id"), "name": ("name",), "status": ("status",),
    "created": ("created_at", "created_at_utc"), "finished": ("finished_at", "finished_at_utc"),
    "config": ("config",), "hardware": ("hardware",), "software": ("software",),
    "dataset": ("dataset",), "dataset_version": ("dataset_version", "dataset.version"),
    "procedure": ("procedure",), "repetitions": ("repetitions",), "is_simulated": ("is_simulated",),
    "limitations": ("limitations",), "summary": ("summary",),
}
HW = ("os", "os_version", "machine", "cpu_model", "cpu_logical", "mem_total", "python")


def _get(d, dotted):
    for part in dotted.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


@pytest.mark.skipif(not FILES, reason="no committed benchmark results yet")
@pytest.mark.parametrize("path", FILES, ids=[p.name for p in FILES])
def test_results_file_has_evidence_fields(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    json.dumps(data, allow_nan=False)
    missing = [k for k, alts in REQUIRED.items() if all(_get(data, a) is None for a in alts)]
    assert not missing, missing
    assert all(k in data["hardware"] for k in HW), data["hardware"]
    rows = next((v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)
                 and "task_id" in v[0]), None)
    assert rows, "no raw per-trial rows"
    assert isinstance(data["is_simulated"], bool)
    model = data.get("model") or {}
    if not data["is_simulated"]:
        for k in ("name", "provider", "quantization", "digest"):
            assert model.get(k), "real-model result without model.%s" % k
    md = path.with_suffix(".md")
    if md.exists():
        text = md.read_text(encoding="utf-8").lower()
        assert ("simulated" in text) == data["is_simulated"] or not data["is_simulated"]
