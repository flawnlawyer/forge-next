"""Phase 2 regression tests for QA early findings (docs/reviews/early-findings.md).

Open defects are strict xfails (main stays green; a fix without removing the marker fails the
suite). ``FORGE_QA_STRICT_CONTRACTS=1`` runs them as plain failing tests.
"""
from __future__ import annotations

import json
import os
import time

import pytest

from forge.contracts import errors as E
from forge.contracts import types as T


def open_defect(ref: str, reason: str):
    if os.environ.get("FORGE_QA_STRICT_CONTRACTS") == "1":
        return lambda f: f
    return pytest.mark.xfail(strict=True, reason="%s: %s" % (ref, reason))


# --------------------------------------------------------------- E2 (fixed)
def test_e2_terminal_job_state_cannot_be_overwritten(tmp_path):
    storage = pytest.importorskip("forge.storage")
    store = storage.SQLiteStore(str(tmp_path / "s.db"))
    try:
        rec = T.JobRecord(id=T.new_id("job-"), spec=T.JobSpec(kind="k"), state=T.JobState.RUNNING)
        store.put_job(rec)
        store.update_job(rec.id, state=T.JobState.CANCELLED, finished_at=time.time())
        with pytest.raises(E.ValidationError):
            store.update_job(rec.id, state=T.JobState.SUCCEEDED)
        with pytest.raises(E.ValidationError):
            store.update_job(rec.id, state="bogus")
        assert store.get_job(rec.id).state is T.JobState.CANCELLED
    finally:
        store.close()


# --------------------------------------------------------------- E5 (open)
@open_defect("E5", "forge.config.redact masks only str values; ints and dicts nested under secret keys leak")
def test_e5_redact_masks_non_string_and_nested_secret_values():
    from forge.config import redact
    out = json.dumps(redact({"extra": {"token": 12345678, "password": {"value": "pw-nested-QA-1"},
                                       "api_key": ["k-QA-2"]}}))
    assert "12345678" not in out
    assert "pw-nested-QA-1" not in out
    assert "k-QA-2" not in out


# --------------------------------------------------------------- E9 (open)
@open_defect("E9", "sandbox child env uses a secret-name denylist; credential-bearing vars pass through")
def test_e9_sandbox_child_env_drops_credential_bearing_variables(monkeypatch):
    pw = pytest.importorskip("forge.sandbox._playwright")
    monkeypatch.setenv("DATABASE_URL", "postgres://qa:dbpw-QA-3@127.0.0.1/db")
    monkeypatch.setenv("GITHUB_PAT", "ghpat-QA-4")
    monkeypatch.setenv("SESSION_COOKIE", "cookie-QA-5")
    env = pw._child_env()
    joined = json.dumps(env)
    for leaked in ("dbpw-QA-3", "ghpat-QA-4", "cookie-QA-5"):
        assert leaked not in joined, leaked


# --------------------------------------------------------------- E6 (fixed by architect)
def test_e6_ollama_repr_and_health_hide_url_credentials():
    models = pytest.importorskip("forge.models")
    p = models.OllamaProvider("http://qa:urlpw-QA-6@127.0.0.1:9", timeout_s=2.0)
    assert "urlpw-QA-6" not in repr(p)
    assert "urlpw-QA-6" not in json.dumps(p.health(), default=str)
