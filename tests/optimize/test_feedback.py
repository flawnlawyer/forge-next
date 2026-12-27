import json

import pytest

from forge.contracts.types import (CheckResult, EvalResult, GenerativeTask, SandboxResult,
                                   StageRecord, StageStatus)
from forge.optimize import FeedbackLog, build_feedback
from optimize_fakes import make_candidate


def cand(reward=0.3, **kw):
    return make_candidate("t1", reward, cid="c0", **kw)


def test_perfect_candidate_has_no_feedback():
    c = cand(1.0, components={"executed": 1.0, "checks": 1.0, "visual": 1.0})
    assert build_feedback(c) == ""


def test_extraction_error():
    c = cand(0.0, stages=[StageRecord(name="extract", status=StageStatus.FAILED,
                                      error={"code": "code_extraction_error",
                                             "message": "no code block found"})])
    fb = build_feedback(c)
    assert fb.startswith("The previous attempt scored 0.00")
    assert "No runnable JavaScript could be extracted (no code block found)" in fb
    assert "```javascript" in fb


def test_generation_error():
    c = cand(0.0, stages=[StageRecord(name="generate", status=StageStatus.FAILED,
                                      error={"code": "model_timeout", "message": "300s"})])
    assert "model_timeout: 300s" in build_feedback(c)


def test_sandbox_timeout_mentions_infinite_loops():
    c = cand(0.0, sandbox=SandboxResult(ok=False, timed_out=True))
    fb = build_feedback(c)
    assert "avoid infinite loops" in fb
    assert "Visual check" not in fb  # visual failure is a consequence, not a separate issue


def test_timeout_via_stage_error_code():
    c = cand(0.0, sandbox=None, stages=[StageRecord(name="sandbox", status=StageStatus.FAILED,
                                                    error={"code": "sandbox_timeout", "message": "10s"})])
    c.sandbox = None
    assert "avoid infinite loops" in build_feedback(c)


def test_sandbox_violation():
    c = cand(0.0, stages=[StageRecord(name="sandbox", status=StageStatus.FAILED,
                                      error={"code": "sandbox_violation", "message": "navigation"})])
    assert "blocked capability (navigation)" in build_feedback(c)


def test_page_errors_first_few_truncated():
    errs = ["ReferenceError: foo is not defined", "TypeError: " + "x" * 500, "E3", "E4", "E5"]
    fb = build_feedback(cand(sandbox=SandboxResult(ok=False, page_errors=errs)))
    assert "ReferenceError: foo is not defined" in fb
    assert "E3" in fb and "E4" not in fb and "(+2 more)" in fb
    assert "x" * 200 not in fb and "..." in fb


def test_failed_checks_with_observed_values():
    checks = [CheckResult(expression="document.querySelector('canvas') !== null", passed=True, value=True),
              CheckResult(expression="__forge.colorFraction('#ff0000') > 0.05", passed=False, value=0.01),
              CheckResult(expression="window.done === true", passed=False, error="ReferenceError: done")]
    fb = build_feedback(cand(sandbox=SandboxResult(ok=True, checks=checks)))
    assert "Check failed: `__forge.colorFraction('#ff0000') > 0.05` (observed 0.01)" in fb
    assert "Check failed: `window.done === true` (error: ReferenceError: done)" in fb
    assert "querySelector" not in fb


def test_many_failed_checks_summarised():
    checks = [CheckResult(expression="c%d" % i, passed=False, value=False) for i in range(8)]
    fb = build_feedback(cand(sandbox=SandboxResult(ok=True, checks=checks)))
    assert "`c4`" in fb and "`c5`" not in fb and "(3 more checks failed.)" in fb


def test_blocked_network():
    sb = SandboxResult(ok=True, blocked_requests=["https://cdn.example.com/lib.js",
                                                  "https://fonts.example/x.woff", "https://third"])
    fb = build_feedback(cand(sandbox=sb))
    assert "no network access" in fb and "cdn.example.com" in fb and "third" not in fb


def test_visual_failure_with_details():
    c = cand(0.4, components={"executed": 1.0, "visual": 0.25})
    c.evaluation.details = {"visual": {"failures": ["canvas is blank", "missing #ff0000"]}}
    fb = build_feedback(c)
    assert "Visual check scored 0.25/1.00: canvas is blank; missing #ff0000." in fb


def test_visual_failure_generic():
    fb = build_feedback(cand(0.4, components={"executed": 1.0, "visual": 0.0}))
    assert "Visual check scored 0.00/1.00 (e.g. blank canvas" in fb


def test_weak_components_fallback():
    fb = build_feedback(cand(0.6, components={"executed": 1.0, "checks": 1.0, "efficiency": 0.2,
                                               "safety": 0.9}))
    assert "Weakest scores: efficiency 0.20, safety 0.90" in fb


def test_control_chars_stripped():
    errs = ["Error:\x1b[31m red\x00\x07 bell\r\nnewline‮ rtl"]
    fb = build_feedback(cand(sandbox=SandboxResult(ok=False, page_errors=errs)))
    assert not any(ord(ch) < 32 and ch != "\n" for ch in fb)
    assert "\x1b" not in fb and "‮" not in fb
    assert "Error: red bell newline rtl" in fb


@pytest.mark.parametrize("limit", [0, 1, 10, 50, 200, 1200])
def test_max_chars_bound(limit):
    sb = SandboxResult(ok=False, timed_out=False, page_errors=["E" * 400] * 5,
                       checks=[CheckResult(expression="x" * 300, passed=False, value="v" * 300)] * 9,
                       blocked_requests=["http://" + "u" * 300] * 3)
    fb = build_feedback(cand(sandbox=sb), max_chars=limit)
    assert len(fb) <= limit
    if limit >= 50:
        assert fb.endswith("...")


def test_deterministic():
    sb = SandboxResult(ok=False, page_errors=["a", "b"], checks=[CheckResult("x", False, 1)])
    assert build_feedback(cand(sandbox=sb)) == build_feedback(cand(sandbox=sb))


def test_candidate_without_evaluation():
    c = cand()
    c.evaluation = None
    c.sandbox = SandboxResult(ok=False, page_errors=["boom"])
    assert "boom" in build_feedback(c)


def test_feedback_log(tmp_path):
    stream = tmp_path / "live.jsonl"
    log = FeedbackLog(str(stream))
    t = GenerativeTask(id="t1", prompt="p")
    log.append(t, cand(0.3, sandbox=SandboxResult(ok=False, page_errors=["oops"])))
    log.append(t, cand(1.0, components={"executed": 1.0}), reward=0.9, components={"x": 0.5})
    assert len(log) == 2
    out = tmp_path / "sub" / "log.jsonl"
    assert log.export_jsonl(str(out)) == 2
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["task_id"] == "t1" and rows[0]["reward"] == 0.3 and "oops" in rows[0]["feedback"]
    assert rows[1]["reward"] == 0.9 and rows[1]["components"] == {"x": 0.5}
    assert len(stream.read_text(encoding="utf-8").splitlines()) == 2


def test_page_check_is_explained_not_reported_as_failure():
    checks = [CheckResult(expression="page:window.done", passed=p, value=p) for p in (True, False)]
    fb = build_feedback(cand(0.5, sandbox=SandboxResult(ok=True, checks=checks)))
    assert fb.count("Check not counted: `page:window.done`") == 2 and "Check failed" not in fb
