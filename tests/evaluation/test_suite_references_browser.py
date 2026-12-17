"""Browser validation of the built-in suites (dataset is solvable and discriminative).

Runs each hand-written reference solution in ONE headless Chromium (module-scoped, closed
afterwards) on a test double of the harness page, evaluates every check, screenshots the
canvas and scores it with DefaultEvaluator. A blank canvas and other tasks' references must
fail.
"""
from __future__ import annotations

import pytest

from forge.contracts.types import ArtifactRef, Candidate, CheckResult, SandboxResult
from forge.evaluation import DefaultEvaluator, list_suites, load_suite
from forge.evaluation import image as img_mod

from eval_fakes import MemArtifacts
from harness_double import CHECK_RUNNER, build_page

pytestmark = pytest.mark.browser

SUITES = list_suites()


@pytest.fixture(scope="module")
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    pw = sync_api.sync_playwright().start()
    browser = None
    try:
        try:
            browser = pw.chromium.launch(headless=True, args=["--disable-gpu"])
        except Exception as exc:  # Chromium not installed
            pytest.skip("chromium unavailable: %s" % exc)
        ctx = browser.new_context(viewport={"width": 640, "height": 480}, device_scale_factor=1,
                                  java_script_enabled=True)
        ctx.route("**/*", lambda route: route.abort())
        yield ctx
        ctx.close()
    finally:
        if browser is not None:
            browser.close()
        pw.stop()


def _run(ctx, task, code, seed=0, screenshot=False):
    """Fresh page per run (top-level const/let must not leak between runs)."""
    errors = []
    page = ctx.new_page()
    page.set_default_timeout(10_000)

    def on_error(e):
        errors.append(str(e))

    page.on("pageerror", on_error)
    try:
        page.set_content(build_page(code, task.width, task.height, seed), wait_until="load")
        results = page.evaluate(CHECK_RUNNER, task.checks)
        png = page.locator("#forge-canvas").screenshot() if screenshot else None
    finally:
        page.close()
    return results, png, errors


def _evaluate(task, results, png, errors):
    arts = MemArtifacts()
    ref = arts.put_bytes(png, "screenshot", "image/png") if png else None
    sb = SandboxResult(ok=True, duration_s=0.1, page_errors=errors,
                       checks=[CheckResult(expression=e, passed=r["passed"], value=r["value"],
                                           error=r["error"]) for e, r in zip(task.checks, results)],
                       screenshot=ref)
    cand = Candidate(id="c", task_id=task.id, prompt=task.prompt, sandbox=sb)
    return DefaultEvaluator(artifacts=arts).evaluate(task, cand)


@pytest.mark.parametrize("suite_name", SUITES)
def test_reference_solutions_pass_all_checks_and_visuals(page, suite_name):
    suite = load_suite(suite_name)
    failures = []
    for task in suite.tasks:
        results, png, errors = _run(page, task, suite.references[task.id], seed=0, screenshot=True)
        failed = [(e[:90], r) for e, r in zip(task.checks, results) if not r["passed"]]
        ev = _evaluate(task, results, png, errors)
        if failed or errors or not ev.passed or ev.score < 0.999:
            failures.append((task.id, failed, errors, ev.score, ev.details.get("visual")))
    assert not failures, failures
    assert len(suite.references) == len(suite.tasks)


@pytest.mark.parametrize("seed", [1, 12345])
def test_seeded_tasks_pass_for_other_seeds(page, seed):
    suite = load_suite("canvas-basic")
    task = suite.task("seeded-stars")
    results, _, errors = _run(page, task, suite.references[task.id], seed=seed)
    assert not errors
    assert all(r["passed"] for r in results), results


@pytest.mark.parametrize("suite_name", SUITES)
def test_blank_canvas_fails(page, suite_name):
    suite = load_suite(suite_name)
    total = passed = 0
    for task in suite.tasks:
        results, png, errors = _run(page, task, "/* draws nothing */", screenshot=True)
        n_pass = sum(1 for r in results if r["passed"])
        total += len(results)
        passed += n_pass
        assert n_pass < len(results), "blank canvas passes every check of %s" % task.id
        ev = _evaluate(task, results, png, errors)
        assert not ev.passed, task.id
        assert ev.score < 0.8, (task.id, ev.score)
    # "fails most checks": background probes legitimately pass on a blank canvas
    assert passed / total < 0.5, (passed, total)


def test_references_do_not_solve_other_tasks(page):
    """Discrimination: no task's checks are all satisfied by another task's reference.

    Each reference is rendered once; the checks of every other task with the same canvas size
    are evaluated against it (different sizes cannot be compared meaningfully).
    """
    suite = load_suite("canvas-basic")
    leaks, compared = [], 0
    for other in suite.tasks:
        targets = [t for t in suite.tasks if t.id != other.id
                   and (t.width, t.height) == (other.width, other.height)]
        if not targets:
            continue
        exprs = [c for t in targets for c in t.checks]
        probe = type(other)(id="probe", prompt="-", checks=exprs, width=other.width,
                            height=other.height)
        results, _, _ = _run(page, probe, suite.references[other.id])
        i = 0
        for t in targets:
            chunk = results[i:i + len(t.checks)]
            i += len(t.checks)
            compared += 1
            if all(r["passed"] for r in chunk):
                leaks.append((t.id, other.id))
    assert compared >= 400
    assert not leaks, leaks


def test_pure_decoder_reads_real_chromium_screenshot(page, monkeypatch):
    suite = load_suite("smoke")
    task = suite.task("smoke-circle")
    _, png, _ = _run(page, task, suite.references[task.id], screenshot=True)
    via_pillow = img_mod.decode_png(png)
    monkeypatch.setattr(img_mod, "_pil", lambda: None)
    pure = img_mod.decode_png(png)
    assert (pure.width, pure.height) == (128, 128)
    assert pure.rgba == via_pillow.rgba
    assert pure.pixel(64, 64)[:3] == (0, 160, 0)
